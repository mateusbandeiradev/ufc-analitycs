"""Inserção das lutas que faltam no card, a partir da fonte oficial (correção da SPEC 012).

A promoção (``ingestion.ufc_official.promotion``) **só promove linhas que existem; nunca
insere**, e o acervo dos eventos recentes estava parcial -- o humano relatou o sintoma usando a
feature: "o botão só traz o card principal". Medido em 2026-10-15: o evento 806 tem 7 linhas e o
card oficial tem 14; o 807 tem 7 e o card tem 12; o UFC 335 (evento 813) está persistido **sem
nenhuma luta** e o payload oficial tem 6.

Este módulo fecha essa lacuna: dado o card oficial de um evento já persistido, insere as lutas
que a chave natural (evento + par de lutadores) não encontra, criando o lutador estreante quando
ele ainda não está no acervo.

A ordem em relação ao conserto do cache é load-bearing
------------------------------------------------------
Inserir **antes** de o cache passar a recusar payload não-durável inseriria o retrato velho: o
arquivo em cache do evento 1344 tinha **1** luta em 2026-09-01 e o card real tem 12. Ver
``ingestion.ufc_official.cache`` e ``dto.is_durable_event_payload``.

Nada de desfecho fabricado
--------------------------
A luta nasce ``scheduled``, com ``method``/``round``/``ending_time_seconds``/``winner_id``
**nulos** -- inclusive quando a fonte já publicou o desfecho. Quem o grava é
``promote_event_bouts``, que roda logo depois sobre o **mesmo** payload e na mesma transação. Um
escritor só para o desfecho é o que impede a criação de inventar o rótulo que o preditivo treina;
é a mesma invariante de ``ingestion.cito.sync_scheduled.upsert_scheduled_bout``, e a razão dela:
``map_bout_core`` degrada método nulo para ``NO_CONTEST``, conservador no enriquecimento e dado
**falso** na criação.

O canto vem da fonte, porque aqui ele é a autoridade
----------------------------------------------------
``Corner`` é campo de primeira classe do payload oficial e é com ele que
``ingestion.ufc_official.corner`` **corrige** o canto persistido (ADR 0007). Nada aqui o deriva
do desfecho -- é na Cito que ``corner`` é o desfecho renomeado, com 99,7% de vitórias do
vermelho, vazando o rótulo que o modelo prevê.

Contexto de card NÃO é escrito -- e isso é medição, não omissão
---------------------------------------------------------------
``bout_order``, ``card_section`` e ``weight_class`` ficam **nulos**.

``bout_order`` persistido é a fórmula da **Cito** (``1000 x seção + posição``). O equivalente
derivado da fonte oficial (``CardSegment`` -> índice, posição = ordem de ``FightOrder`` dentro do
segmento) coincide com o valor já persistido em apenas **992 de 1.224** lutas (81%) de 106
eventos medidos; as duas fontes discordam de fronteira de segmento e de posição. Escrever o
derivado misturaria duas escalas **dentro do mesmo evento**, onde a única semântica da coluna é
a ordem relativa ali -- e poderia duplicar um valor. ``card_section`` tem o mesmo problema pelo
vocabulário: a coluna guarda o rótulo cru da Cito (``'Main Card'``/``'Prelims'``/``'Early
Prelims'``) e a fonte oficial publica ``'Main'``/``'Prelims1'``/``'Prelims2'``.

Ausência é o estado correto, e já tem comportamento definido no único leitor:
``apps.events.selectors.list_event_bouts`` ordena por ``(bout_order nulls_last, id)``, então a
luta inserida aparece no fim do card em vez de reivindicar uma posição sobre a qual as fontes
divergem -- e, como a inserção segue ``FightOrder``, o desempate por ``id`` entrega a ordem real
do card de graça. É a mesma tese do porteiro de ``cito.backfill_rounds.fill_bout_context``, que
é também quem **tem o dono** dessas três colunas e as preenche depois, onde estão nulas.

Isso responde de uma vez o ``CardSegment: None`` (medido: 649 de 8.971 lutas, 152 eventos com ao
menos uma, 4 eventos com todas): como nada é derivado do segmento, não há ramo a escrever para a
ausência dele.

Troca de adversário: a luta antiga vira ``cancelled`` (decisão do humano, 2026-12-10)
-----------------------------------------------------------------------------------
Caso real, evento 808: o card persistido tinha ``Horth x Cerminara`` e ``Urbina x Leblanc``
agendadas; o oficial publicou ``Cerminara x Stiller`` e ``Leblanc x Galanti``. Como Cerminara e
Leblanc já estavam no card persistido, a guarda de colisão recusava a luta real
(``needs_review``), a promoção não tinha linha para promover, e a sincronização caía na Cito
por duas lutas que nunca aconteceram.

A colisão passa a distinguir **troca** de **grafia divergente** por identificador, nunca por
nome. A luta persistida é cancelada só quando, ao mesmo tempo:

1. exatamente **um** canto da luta oficial colide, e ele está em exatamente uma luta persistida;
2. essa luta está ``scheduled`` (luta realizada tem desfecho e é acervo);
3. o **outro** lutador dela tem ``ufc_fighter_id`` e esse id **não** está no card oficial.

A condição 3 é a que separa os dois casos: na grafia divergente o "outro" é a mesma pessoa da
fonte escrita de outro jeito, e os casos medidos não têm identificador nessa linha. Sem
identificador não há prova de saída, e a luta segue ``needs_review``.

A luta antiga é **mantida** com os dois cantos e o ``source`` de quem a criou: apagar levaria as
predições registradas para ela, e trocar o canto faria a predição ser avaliada contra outra luta.
Luta ``cancelled`` não entra no card persistido que este módulo compara.

O que este módulo NÃO faz
-------------------------
- **Não remove.** Luta persistida que desapareceu do card oficial é mantida como está. Fora a
  troca de adversário acima, ela nem é reportada (o módulo só enxerga o que falta). Remover
  acervo é decisão do humano.
- **Não escreve antropometria.** Altura, alcance, peso e base têm dono
  (``ingestion.ufc_official.anthropometry``), que converte a unidade e compara com tolerância.
  O lutador criado aqui carrega só identidade.
- **Não toca luta que já existe.** Nem ``source``, nem canto, nem desfecho.
- **Não desempata ambiguidade.** Homônimo sem desempate pula **a luta dele** e entra no
  relatório; escolher seria duplicar ou mesclar em silêncio.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutStatus, Corner
from apps.bouts.models import Bout, BoutFighter
from apps.fighters.models import Fighter
from ingestion.entity_resolution import (
    AmbiguousFighterMatchError,
    ExistingFighter,
    FighterCandidate,
    match_fighter_id,
)
from ingestion.incremental import load_existing_fighters
from ingestion.normalize import normalize_name
from ingestion.ufc_official.dto import UfcOfficialEvent, UfcOfficialFight, UfcOfficialFighter

logger = logging.getLogger(__name__)

# ``source`` das linhas que **este** módulo cria. Primeiro valor novo da coluna desde ``kaggle``
# e ``cito``: nenhuma escrita tinha nascido da fonte oficial até aqui (as Slices do M7 só fazem
# ``UPDATE``). ``source`` é a origem da LINHA, nunca composta -- ``"cito+ufc"`` é proibido,
# porque consumidores reais comparam por igualdade (o backfill de peso filtra ``"kaggle"``). O
# nome é o mesmo que ``apps.events.services.SourceUsed`` já usa para esta fonte.
SOURCE = "ufc_official"

# Cantos por luta na fonte. Medido em 11.823 lutas dos payloads do cache: 100% têm exatamente
# dois. Fora dessa forma não há par a persistir.
_CORNERS_PER_BOUT = 2


class CardSkipReason(StrEnum):
    """Por que uma luta do card oficial **não** foi inserida.

    Motivos separados, nunca num balde só: cada um pede uma ação diferente de quem lê o log --
    ``AMBIGUOUS_FIGHTER`` pede desempate humano no acervo, ``NEEDS_REVIEW`` pede comparar a
    grafia do card persistido com a da fonte, ``REPEATED_FIGHTER`` e ``MISSING_CORNERS`` pedem
    olhar o payload.

    **Não** reusa ``cito.sync_scheduled.ScheduledSkipReason``: aquele tem ``CANCELLED``, que a
    fonte oficial não publica no nível da luta (medido: os únicos ``Status`` de luta são
    ``Final``, ``Over`` e ``Upcoming``), e não tem ``NEEDS_REVIEW``. Dois conjuntos parecidos com
    membros diferentes -- unificá-los obrigaria cada consumidor a tratar membro que a sua fonte
    nunca emite.
    """

    MISSING_CORNERS = "missing_corners"
    REPEATED_FIGHTER = "repeated_fighter"
    AMBIGUOUS_FIGHTER = "ambiguous_fighter"
    NEEDS_REVIEW = "needs_review"


@dataclass(frozen=True)
class CardInsertionReport:
    """O que a inserção escreveu -- e o que recusou, nomeado.

    ``inserted`` são os ``bouts.id`` criados (não uma contagem): é por eles que o chamador
    inspeciona o que apareceu, e é o que permite asserir canto e ``source`` sem reconsultar o
    evento inteiro.

    ``skipped`` guarda ``(FightId da fonte, motivo)``. O identificador é o **da fonte**, não o
    nosso: a luta recusada não tem ``bouts.id``, justamente por não ter sido escrita.
    """

    inserted: tuple[int, ...]
    fighters_created: int
    skipped: tuple[tuple[int, CardSkipReason], ...]
    cancelled: tuple[int, ...] = ()
    """``bouts.id`` das lutas agendadas que viraram ``cancelled`` por troca de adversário."""


@dataclass(frozen=True)
class _PersistedCorner:
    """Um canto de uma luta persistida: o bastante para decidir colisão e troca."""

    fighter_id: int
    name_normalized: str
    ufc_fighter_id: str | None


@dataclass(frozen=True)
class _PersistedBout:
    """Uma luta persistida do card (nunca ``cancelled``), com os seus cantos."""

    bout_id: int
    status: BoutStatus
    corners: tuple[_PersistedCorner, ...]


@dataclass(frozen=True)
class _PersistedCard:
    """O card já persistido do evento, reduzido ao que a decisão de inserir precisa.

    ``name_pairs`` responde "esta luta já está aqui?" **sem** entity resolution -- é o caminho
    comum e o mais barato. ``fighter_ids`` e ``fighter_names`` respondem a pergunta que de fato
    protege o acervo: "algum destes dois cantos já está em alguma luta deste card?".
    """

    name_pairs: frozenset[frozenset[str]]
    fighter_ids: frozenset[int]
    fighter_names: frozenset[str]
    bouts: tuple[_PersistedBout, ...] = ()


@dataclass(frozen=True)
class _PlannedBout:
    """Uma luta decidida para inserção -- nada ainda foi escrito.

    Guarda os cantos **da fonte**, não ``fighter_id``: a criação do estreante é escrita e
    acontece só na fase 2. É isso que impede o lutador órfão -- resolver com criação na fase de
    decisão criaria a linha do estreante e, logo depois, descartaria a luta dele ao descobrir
    uma colisão no outro canto.
    """

    fight_id: int
    corners: dict[Corner, UfcOfficialFighter]
    cancels: int | None = None
    """A luta agendada que esta substitui (troca de adversário), cancelada antes da inserção."""


def insert_missing_bouts(
    session: Session, event_id: int, official: UfcOfficialEvent
) -> CardInsertionReport:
    """Insere as lutas do card oficial que o card persistido não tem; **não** comita.

    Clicar duas vezes não duplica: a segunda execução reencontra tudo e insere zero.
    Idempotência por **estado**, como o resto da ingestão -- não há flag "já inserido".

    Duas fases: decidir tudo, depois escrever
    -----------------------------------------
    A fase 1 não escreve **nada**, nem lutador. Sem isso, um card com colisão num canto deixaria
    o estreante do outro canto criado e órfão: a resolução com criação acontece antes de a
    colisão ser conhecida. Mesma separação de ``promote_event_bouts`` (D-P7), pela mesma razão --
    tornar "nunca um parcial" estrutural em vez de depender de o chamador não comitar.

    Como ``official`` chega já carregado
    ------------------------------------
    Nunca como ``Callable`` lazy, diferente de ``promote_event_bouts``: aqui não existe gate de
    estado local que decida não olhar a fonte -- a pergunta "o card persistido está completo?" só
    se responde comparando com o card dela. O chamador carrega uma vez e passa o mesmo payload
    aos dois passos. O commit é do chamador.
    """
    persistido = _persisted_card(session, event_id)
    index = load_existing_fighters(session)
    criados_antes = len(index)

    # FASE 1 -- decidir. Nenhuma escrita neste laço.
    # ``FightOrder`` ordena o card inteiro (1 = principal) e é 1..N contíguo e sem repetição em
    # 800 de 800 eventos do UFC medidos. Inserir nesta ordem faz o desempate por ``id`` de
    # ``list_event_bouts`` entregar a ordem real do card, sem fabricar escala em ``bout_order``.
    planejadas: list[_PlannedBout] = []
    puladas: list[tuple[int, CardSkipReason]] = []
    ids_da_fonte = frozenset(
        str(canto.fighter_id) for fight in official.fight_card for canto in fight.fighters
    )
    for fight in sorted(official.fight_card, key=lambda alvo: alvo.fight_order):
        decisao = _decide(fight, persistido, index, event_id=event_id, ids_da_fonte=ids_da_fonte)
        if isinstance(decisao, CardSkipReason):
            puladas.append((fight.fight_id, decisao))
        elif decisao is not None:
            planejadas.append(decisao)

    riscadas = _scratched_bouts(official, persistido, ids_da_fonte=ids_da_fonte)

    # FASE 2 -- escrever. Só chega aqui o que a fase 1 liberou.
    inseridas: list[int] = []
    canceladas: list[int] = []
    for bout_id in riscadas:
        _cancel_bout(session, bout_id)
        canceladas.append(bout_id)
    for planejada in planejadas:
        if planejada.cancels is not None:
            _cancel_bout(session, planejada.cancels)
            canceladas.append(planejada.cancels)
        cantos = {
            corner: _resolve_or_create_fighter(session, canto, index)
            for corner, canto in planejada.corners.items()
        }
        inseridas.append(_insert_bout(session, event_id, cantos))

    _log_report(event_id, official, inseridas, puladas, canceladas)
    return CardInsertionReport(
        inserted=tuple(inseridas),
        fighters_created=len(index) - criados_antes,
        skipped=tuple(puladas),
        cancelled=tuple(canceladas),
    )


def _persisted_card(session: Session, event_id: int) -> _PersistedCard:
    """O card já persistido do evento, em **uma** consulta.

    Inclui a luta de um canto só (``bout_fighters`` incompleto), que entra em ``fighter_ids`` e
    ``fighter_names`` como qualquer outra -- é assim que ela é reconhecida como colisão em vez de
    ganhar uma segunda linha para o mesmo par. **Não** filtra ``status``: uma luta já
    ``completed`` está no card do mesmo jeito, e ignorá-la duplicaria tudo que a Cito já ingeriu.

    Consulta local, não ``cito.sync_scheduled.persisted_bout_corners`` nem
    ``promotion.scheduled_bouts_by_name``: aquele chaveia por par de ``fighter_id`` (e não
    enxerga grafia divergente, que é o caso que de fato machuca aqui) e este filtra
    ``status == SCHEDULED``. A quarta variação da mesma forma já é duplicação a extrair, mas a
    extração toca ``incremental``, ``sync_scheduled`` e ``promotion`` de uma vez -- refatoração
    de módulo compartilhado, fora do alcance de uma correção. Fica como débito nomeado.
    """
    rows = session.execute(
        select(Bout.id, Bout.status, Fighter.id, Fighter.name_normalized, Fighter.ufc_fighter_id)
        .join(BoutFighter, BoutFighter.bout_id == Bout.id)
        .join(Fighter, Fighter.id == BoutFighter.fighter_id)
        .where(Bout.event_id == event_id, Bout.status != BoutStatus.CANCELLED)
        .order_by(Bout.id, BoutFighter.corner)
    ).all()

    status_por_luta: dict[int, BoutStatus] = {}
    cantos_por_luta: dict[int, list[_PersistedCorner]] = {}
    for bout_id, status, fighter_id, name_normalized, ufc_fighter_id in rows:
        status_por_luta[bout_id] = status
        cantos_por_luta.setdefault(bout_id, []).append(
            _PersistedCorner(fighter_id, name_normalized, ufc_fighter_id)
        )
    lutas = tuple(
        _PersistedBout(bout_id, status_por_luta[bout_id], tuple(cantos))
        for bout_id, cantos in cantos_por_luta.items()
    )
    cantos_todos = [canto for luta in lutas for canto in luta.corners]
    return _PersistedCard(
        name_pairs=frozenset(
            frozenset(canto.name_normalized for canto in luta.corners) for luta in lutas
        ),
        fighter_ids=frozenset(canto.fighter_id for canto in cantos_todos),
        fighter_names=frozenset(canto.name_normalized for canto in cantos_todos),
        bouts=lutas,
    )


def _decide(
    fight: UfcOfficialFight,
    persistido: _PersistedCard,
    index: list[ExistingFighter],
    *,
    event_id: int,
    ids_da_fonte: frozenset[str],
) -> _PlannedBout | CardSkipReason | None:
    """O plano de inserção desta luta, o motivo da recusa, ou ``None`` (já está no card).

    A ordem das guardas é load-bearing:

    1. **par de nomes já no card** -> já está persistida, nada a fazer e **sem** entity
       resolution (o caminho comum, e o mais barato);
    2. **cantos fora do par** (um ``Red`` e um ``Blue``) -> sem par não há luta a escrever;
    3. **entity resolution ambígua** -> homônimo que o nome não decide; nunca escolher;
    4. **os dois cantos no mesmo lutador** -> ``uq_bout_fighter`` é ``(bout_id, fighter_id)``,
       então a segunda linha não entraria e a luta nasceria com um canto só, em silêncio;
    5. **algum canto já está em alguma luta deste card** -> troca de adversário (a luta antiga é
       cancelada, ver ``_replaced_bout``) ou, sem prova de troca, ``NEEDS_REVIEW``.

    A guarda 5 é a que protege o acervo, e ela **é medida**. O par de nomes não basta como prova
    de ausência: a mesma luta pode estar persistida com grafia divergente, e aí inserir duplica.
    Nos eventos 793-813, comparados contra o payload oficial em 2026-10-15, quatro lutas não
    casaram pelo par de nomes -- e **três** delas estavam persistidas:

    - ``'michael page'`` x ``'nursulton ruziboev'`` (evento 802): persistido como
      ``'Michael Venom Page'``, e o acervo tem **as duas** linhas, só uma com
      ``ufc_fighter_id``;
    - ``'jean silva'`` x ``'jose delgado'`` (evento 803): persistido como
      ``'Jose Miguel Delgado'``, idem;
    - ``"lone'er kavanagh"`` x ``'ramazan temirov'`` (evento 809): persistido com apóstrofo
      curvo (``’``), que ``normalize_name`` **apaga**, enquanto o apóstrofo ASCII da fonte ele
      **preserva** -- ``'loneer kavanagh'`` nunca casa com ``"lone'er kavanagh"``.

    A quarta (``'chad anheliger'`` x ``'steven koslow'``, evento 808) estava genuinamente
    faltando (card 10, persistidas 9) e é a única que a regra manda inserir. Zero inserção falsa
    em 4 de 4.

    A premissa é "um lutador luta uma vez por card". Quando ela não vale -- reserva escalado duas
    vezes num card provisório, que ``sync_scheduled._fighters_in_multiple_bouts`` já reporta --, a
    recusa erra para o lado seguro: deixa de inserir uma luta real em vez de duplicar uma
    existente, e diz no log qual é.
    """
    nomes_da_fonte = frozenset(_normalized_name(canto) for canto in fight.fighters)
    if nomes_da_fonte in persistido.name_pairs:
        return None

    if len(fight.fighters) != _CORNERS_PER_BOUT:
        return CardSkipReason.MISSING_CORNERS
    por_canto = {canto.corner: canto for canto in fight.fighters}
    if set(por_canto) != {Corner.RED, Corner.BLUE}:
        return CardSkipReason.MISSING_CORNERS

    # Repetição **na fonte**: o mesmo lutador nos dois cantos. Checada antes da resolução porque
    # ela não depende do acervo -- e porque, com os dois cantos sendo um estreante ainda não
    # persistido, a checagem pelo lado casado não a veria (os dois casariam ``None``) e a
    # inserção estouraria em ``uq_bout_fighter``, que é ``(bout_id, fighter_id)``.
    if len({canto.fighter_id for canto in por_canto.values()}) != _CORNERS_PER_BOUT:
        return CardSkipReason.REPEATED_FIGHTER
    if len({_normalized_name(canto) for canto in por_canto.values()}) != _CORNERS_PER_BOUT:
        return CardSkipReason.REPEATED_FIGHTER

    casados: dict[Corner, int | None] = {}
    for corner, canto in por_canto.items():
        try:
            casados[corner] = _matched_fighter_id(canto, index)
        except AmbiguousFighterMatchError as exc:
            logger.warning(
                "Evento %d, luta %d da fonte oficial pulada: o canto %r (%s) é ambíguo contra o "
                "acervo e o desempate é decisão humana, nunca palpite. Preencher "
                "``ufc_fighter_id`` (gratuito, ingestion.ufc_official.fighter_ids) costuma "
                "resolver -- %s",
                event_id,
                fight.fight_id,
                _display_name(canto),
                corner.value,
                exc,
            )
            return CardSkipReason.AMBIGUOUS_FIGHTER

    # Repetição **no acervo**: dois cantos distintos da fonte que resolvem para a MESMA linha de
    # ``fighters``. É real, não hipotético -- o acervo tem duplicatas do mesmo lutador (medido:
    # ``'Michael Page'`` e ``'Michael Venom Page'`` são duas linhas), então duas identidades da
    # fonte podem convergir. Inserir aqui daria uma luta de um canto só, em silêncio.
    conhecidos = [fighter_id for fighter_id in casados.values() if fighter_id is not None]
    if len(set(conhecidos)) != len(conhecidos):
        return CardSkipReason.REPEATED_FIGHTER

    colidem = [
        canto
        for corner, canto in por_canto.items()
        if casados[corner] in persistido.fighter_ids
        or _normalized_name(canto) in persistido.fighter_names
    ]
    if colidem:
        substituida = _replaced_bout(
            colidem, por_canto, casados, persistido, ids_da_fonte=ids_da_fonte
        )
        if substituida is not None:
            logger.info(
                "Evento %d, luta %d da fonte oficial: troca de adversário. A luta agendada %d "
                "tem %s contra quem não está mais no card oficial; ela será cancelada e a luta "
                "real, inserida.",
                event_id,
                fight.fight_id,
                substituida,
                ", ".join(repr(_display_name(canto)) for canto in colidem),
            )
            return _PlannedBout(fight_id=fight.fight_id, corners=por_canto, cancels=substituida)
        logger.warning(
            "Evento %d, luta %d da fonte oficial NÃO inserida (needs_review): o par de nomes "
            "%s não está no card persistido, mas %s já está. É a mesma luta com grafia "
            "divergente ou o card tem o lutador duas vezes -- nada foi escrito, e inserir às "
            "cegas duplicaria a luta.",
            event_id,
            fight.fight_id,
            sorted(nomes_da_fonte),
            ", ".join(repr(_display_name(canto)) for canto in colidem),
        )
        return CardSkipReason.NEEDS_REVIEW
    return _PlannedBout(fight_id=fight.fight_id, corners=por_canto)


def _replaced_bout(
    colidem: list[UfcOfficialFighter],
    por_canto: dict[Corner, UfcOfficialFighter],
    casados: dict[Corner, int | None],
    persistido: _PersistedCard,
    *,
    ids_da_fonte: frozenset[str],
) -> int | None:
    """A luta agendada que a luta oficial substitui por troca de adversário, ou ``None``.

    As três condições estão no docstring do módulo. Qualquer dúvida devolve ``None`` e a luta
    segue ``needs_review``: cancelar uma luta que aconteceu é pior que deixar de inserir uma.
    """
    if len(colidem) != 1:
        return None
    fica = colidem[0]
    fica_id = next(casados[corner] for corner, canto in por_canto.items() if canto is fica)
    fica_nome = _normalized_name(fica)

    def _e_quem_fica(canto: _PersistedCorner) -> bool:
        return canto.fighter_id == fica_id or canto.name_normalized == fica_nome

    lutas = [luta for luta in persistido.bouts if any(map(_e_quem_fica, luta.corners))]
    if len(lutas) != 1:
        return None
    luta = lutas[0]
    if luta.status is not BoutStatus.SCHEDULED or len(luta.corners) != _CORNERS_PER_BOUT:
        return None
    outros = [canto for canto in luta.corners if not _e_quem_fica(canto)]
    if len(outros) != 1:
        return None
    saiu = outros[0].ufc_fighter_id
    if saiu is None or saiu in ids_da_fonte:
        return None
    return luta.bout_id


# Estados em que o evento ACABOU na fonte: o card publicado é o card que aconteceu. ``Canceled``
# fica de fora de propósito -- evento cancelado tem card vazio, e cancelar todas as lutas dele é
# decisão que nenhum caso real pediu ainda.
_ENDED_EVENT_STATUSES = frozenset({"Final", "Over"})


def _scratched_bouts(
    official: UfcOfficialEvent, persistido: _PersistedCard, *, ids_da_fonte: frozenset[str]
) -> list[int]:
    """Lutas agendadas que o evento encerrado não teve: riscadas do card ou movidas de evento.

    Casos reais (2026-12-10): ``Petroski x Bekoev`` (810) e ``Nascimento x Sadykhov`` (812)
    riscadas; ``Bonfim x Brady`` (811) movida para 2027-01-23. Cancela só com prova por
    identificador, e só depois de o evento acabar:

    - o evento está ``Final``/``Over`` -- o card de evento por vir ainda muda;
    - a luta está ``scheduled``;
    - os **dois** cantos têm ``ufc_fighter_id`` e **nenhum** está no card oficial.

    Canto sem id pode ser grafia divergente de uma luta do card (o caso do Kropschot), e aí a
    luta fica como está.
    """
    if official.status not in _ENDED_EVENT_STATUSES:
        return []
    riscadas: list[int] = []
    for luta in persistido.bouts:
        if luta.status is not BoutStatus.SCHEDULED or len(luta.corners) != _CORNERS_PER_BOUT:
            continue
        ids = [canto.ufc_fighter_id for canto in luta.corners]
        if all(i is not None and i not in ids_da_fonte for i in ids):
            riscadas.append(luta.bout_id)
    return riscadas


def _cancel_bout(session: Session, bout_id: int) -> None:
    """Marca a luta agendada como ``cancelled``; cantos, desfecho e ``source`` ficam intactos."""
    luta = session.get(Bout, bout_id)
    if luta is None or luta.status is not BoutStatus.SCHEDULED:
        raise RuntimeError(f"A luta {bout_id} deixou de estar agendada entre decidir e escrever.")
    luta.status = BoutStatus.CANCELLED
    session.flush()


def _matched_fighter_id(canto: UfcOfficialFighter, index: list[ExistingFighter]) -> int | None:
    """O ``fighters.id`` já persistido deste canto, ou ``None`` (ninguém no acervo).

    Só casa; **não** cria -- a criação é escrita e pertence à fase 2. ``ufc_fighter_id`` é a
    chave **preferencial** de ``match_fighter_id`` (RF-07 do M7) e nome + data de nascimento é o
    fallback: é o identificador externo que reconhece quem está persistido com grafia divergente
    e que resolve homônimo.
    """
    candidato = FighterCandidate(
        name=_display_name(canto),
        date_of_birth=canto.date_of_birth,
        ufc_fighter_id=str(canto.fighter_id),
    )
    return match_fighter_id(candidato, index)


def _resolve_or_create_fighter(
    session: Session, canto: UfcOfficialFighter, index: list[ExistingFighter]
) -> int:
    """Reusa o ``fighter_id`` do acervo, ou cria o estreante com ``source="ufc_official"``.

    **Não** é ``incremental.resolve_or_create_fighter``: aquele recebe um ``CitoFighter`` (slug,
    cartel, bio já em cm/kg) e a Cito não publica ``ufc_fighter_id``. A chave de reconciliação --
    o que de fato não se pode duplicar -- é reusada inteira (``match_fighter_id``); generalizar o
    de lá para aceitar as duas formas de perfil alargaria um módulo compartilhado do M1 por um
    ganho menor.

    O estreante nasce com **identidade** e nada mais: nome, apelido, data de nascimento e os dois
    identificadores externos. O cartel é ``0/0/0`` porque a fonte **não publica** cartel -- zero é
    o valor honesto para quem estreia, e o cartel é snapshot recalculável (CLAUDE.md).
    Antropometria não é escrita aqui: ela tem dono (``ufc_official.anthropometry``), que converte
    polegada/libra e compara com tolerância, e duplicar a conversão num segundo módulo é
    exatamente como a unidade da Cito passou meses errada.

    O índice em memória recebe o recém-criado, mantendo-o coerente para os cantos seguintes do
    mesmo card (mesmo padrão de ``resolve_or_create_fighter``): sem isso, um lutador escalado em
    duas lutas do mesmo evento nasceria duas vezes.
    """
    existente = _matched_fighter_id(canto, index)
    if existente is not None:
        return existente

    nome = _display_name(canto)
    model = Fighter(
        name=nome,
        name_normalized=normalize_name(nome),
        nickname=canto.name.nick_name,
        date_of_birth=canto.date_of_birth,
        ufc_fighter_id=str(canto.fighter_id),
        ufc_mma_id=None if canto.mma_id is None else str(canto.mma_id),
        wins=0,
        losses=0,
        draws=0,
        source=SOURCE,
    )
    session.add(model)
    session.flush()  # materializa ``model.id`` para a FK de ``bout_fighters``
    index.append(
        ExistingFighter(
            id=model.id,
            name_normalized=model.name_normalized,
            date_of_birth=model.date_of_birth,
            ufc_fighter_id=model.ufc_fighter_id,
        )
    )
    logger.info(
        "Lutador %r (ufc_fighter_id %s) inserido com source=%s (id=%d): estreante no acervo.",
        nome,
        model.ufc_fighter_id,
        SOURCE,
        model.id,
    )
    return model.id


def _insert_bout(session: Session, event_id: int, corners: dict[Corner, int]) -> int:
    """Insere a luta **agendada** e os seus dois cantos; devolve o ``bouts.id``.

    Desfecho nulo e ``status=SCHEDULED`` por invariante (ver o docstring do módulo). As stats de
    ``bout_fighters`` ficam todas nulas: a luta pode não ter acontecido, e quando tiver, o
    granular tem dono próprio (ADR 0007). Nunca zero no lugar de ausência.

    ``weight_class``/``card_section``/``bout_order`` ficam nulos -- medição no docstring do
    módulo.
    """
    luta = Bout(
        event_id=event_id,
        winner_id=None,
        method=None,
        round=None,
        ending_time_seconds=None,
        weight_class=None,
        card_section=None,
        bout_order=None,
        status=BoutStatus.SCHEDULED,
        source=SOURCE,
    )
    session.add(luta)
    session.flush()  # materializa ``luta.id`` para as FKs de ``bout_fighters``
    for corner, fighter_id in corners.items():
        session.add(
            BoutFighter(bout_id=luta.id, fighter_id=fighter_id, corner=corner, source=SOURCE)
        )
    session.flush()
    return luta.id


def _display_name(canto: UfcOfficialFighter) -> str:
    """O nome de exibição de um canto da fonte (``FirstName`` + ``LastName``).

    O mesmo par de campos que ``promotion.normalized_source_name`` usa para casar. ``name`` guarda a
    grafia da fonte e ``name_normalized`` guarda a chave -- a normalização acontece em quem
    compara.
    """
    return f"{canto.name.first_name} {canto.name.last_name}".strip()


def _normalized_name(canto: UfcOfficialFighter) -> str:
    """A chave de nome deste canto -- a mesma que ``fighters.name_normalized`` guarda."""
    return normalize_name(_display_name(canto))


def _log_report(
    event_id: int,
    official: UfcOfficialEvent,
    inseridas: list[int],
    puladas: list[tuple[int, CardSkipReason]],
    canceladas: list[int],
) -> None:
    """Emite o que a inserção fez -- contagem **e** motivo nomeado.

    Cada recusa já foi logada com o seu contexto em ``_decide``; aqui fica o resumo, que é o que
    responde "o card ficou completo?" sem reler o log inteiro.

    O efeito aparece no log porque o contrato HTTP do ``sync`` não tem campo para ele; o que ele
    tem é ``promoted``, que já inclui as lutas inseridas que a fonte resolveu no mesmo clique.
    Expor ``bouts_inserted`` na resposta é mudança de contrato (schema + ``openapi.json`` + tipos
    da SPA), fora do alcance de uma correção de ingestão.
    """
    if inseridas:
        logger.info(
            "Evento %d (%r): %d luta(s) inserida(s) do card oficial, que tem %d -- o card "
            "persistido estava parcial. Elas nascem agendadas; o desfecho é da promoção.",
            event_id,
            official.name,
            len(inseridas),
            len(official.fight_card),
        )
    if canceladas:
        logger.info(
            "Evento %d: %d luta(s) agendada(s) cancelada(s) -- troca de adversário, luta riscada "
            "ou movida de evento: %s. "
            "Seguem no acervo, com cantos e predições, fora do card.",
            event_id,
            len(canceladas),
            ", ".join(str(bout_id) for bout_id in canceladas),
        )
    if puladas:
        logger.warning(
            "Evento %d: %d luta(s) do card oficial não inserida(s) -- %s. Nada foi escrito para "
            "elas, e cada uma está nomeada acima.",
            event_id,
            len(puladas),
            ", ".join(f"{fight_id}: {motivo.value}" for fight_id, motivo in puladas),
        )
