"""Promoção de luta agendada a realizada com o desfecho da fonte oficial (SPEC 012, Sprint 01).

Único módulo desta slice que toca ``Session``. Consome o DTO oficial
(``ingestion.ufc_official.dto``) e a tradução (``ingestion.ufc_official.outcome``) e escreve
**exclusivamente** em ``bouts``, como ``fighter_ids.py`` e ``anthropometry.py`` já fazem.

Idempotência é por ESTADO, não por flag (RF-04)
-----------------------------------------------
Não existe coluna "já sincronizado". O gate é a própria ausência de luta ``scheduled`` no
evento: sem nenhuma, o relatório sai vazio e o carregador **não é chamado** -- zero escrita e
zero busca, inclusive zero quota no fallback da Sprint 02. É o mesmo princípio do descarte de
``select_gap_events``, aplicado onde ele funciona em vez de onde ele bloqueia (foi o descarte
antes do fetch que tornou o rerun gratuito no M6, e é ele que deixou seis eventos defasados sem
caminho de volta).

Duas fases: traduzir tudo, depois escrever (D-P7)
-------------------------------------------------
A tradução de **todas** as lutas casadas acontece antes de a primeira atribuição ser feita.
É isso que torna "nenhuma luta promovida com método errado" (CA-02) uma propriedade
**estrutural**, em vez de depender de o chamador não comitar depois de capturar a exceção --
mesma separação ``coletar -> consolidar -> escrever`` de ``fighter_ids.py``, cujo docstring
registra por quê: é ela que torna "estruturalmente impossível gravar um conflito".

O serviço **não abre transação nem comita**: commit é do chamador (padrão de
``run_fighter_id_backfill``).

O que NÃO é tocado (D-P8)
-------------------------
- ``bouts.source`` **não muda**: ``source`` é a origem da LINHA, não do campo (convenção do
  CLAUDE.md). Nada de valor composto (``"cito+ufc"``).
- ``bout_fighters`` não é tocada: nem canto, nem estatística, nem ``source``. O granular
  round-a-round é domínio da ADR 0007 e está fora desta slice.
- Luta já ``completed`` é **no-op**: esta SPEC só escreve onde não há nada ("corrigir resultado
  já persistido" está no "Fora do escopo"). O filtro por ``status == SCHEDULED`` garante isso.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutStatus
from apps.bouts.models import Bout, BoutFighter
from apps.fighters.models import Fighter
from ingestion.normalize import normalize_name
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.client import UfcOfficialClient
from ingestion.ufc_official.dto import (
    UfcOfficialError,
    UfcOfficialEvent,
    UfcOfficialFight,
    UfcOfficialFighter,
    is_absent_event_payload,
    is_durable_event_payload,
    parse_event,
)
from ingestion.ufc_official.outcome import (
    OfficialOutcome,
    UfcOfficialOutcomeError,
    translate_outcome,
)

logger = logging.getLogger(__name__)


def load_official_event(
    ufc_event_id: int, *, cache: OfficialEventCache, client: UfcOfficialClient
) -> UfcOfficialEvent:
    """Payload do cache quando houver, da rede quando não; **zero** quota sempre.

    A fonte oficial é gratuita, sem autenticação e sem teto documentado -- não há gate aqui, e a
    ausência dele é deliberada (D-05).

    **Não** reusa ``discovery._fetch_payload``: aquele ENGOLE ``UfcOfficialError`` de propósito,
    para a varredura de mais de mil ids não morrer no primeiro soluço da origem. Aqui há **um**
    id só, e engolir transformaria "a fonte está fora do ar" em "o evento não existe" -- o 502
    do endpoint viraria um 200 mentindo.

    A checagem de envelope vazio, essa sim, é obrigatória: a fonte responde **200** com
    ``{"LiveEventDetail": {}}`` para id inexistente, e deixar esse corpo chegar ao cache
    congelaria o id para sempre (ele passaria a ser "conhecido" e nunca mais seria re-sondado).
    Com um id só, ausência não é buraco a pular: é resposta, e tem de ser ruidosa.
    """
    payload, _ = cache.get_or_fetch(
        ufc_event_id,
        lambda alvo: _payload_presente(client, alvo),
        is_durable=is_durable_event_payload,
    )
    if payload is None:
        raise UfcOfficialError(
            f"A fonte oficial não tem o evento {ufc_event_id} (envelope vazio): o identificador "
            "persistido não corresponde a nenhum evento publicado. Nada foi gravado no cache -- "
            "gravar a ausência congelaria o id."
        )
    return parse_event(payload, event_id=ufc_event_id)


def _payload_presente(client: UfcOfficialClient, ufc_event_id: int) -> object | None:
    """O payload cru, ou ``None`` quando a fonte diz que o id não existe (envelope vazio).

    ``None`` é o contrato do ``OfficialEventCache`` para "não grave isto". Falha de transporte
    **não** passa por aqui: ``UfcOfficialError`` propaga.
    """
    payload = client.fetch_event_payload(ufc_event_id)
    return None if is_absent_event_payload(payload) else payload


@dataclass(frozen=True)
class EventPromotionReport:
    """O que a promoção fez -- com os diagnósticos separados, nunca num balde só.

    ``without_outcome`` e ``unmatched`` são causas **diferentes** de "não promovi": a primeira é
    luta casada cujo ``Result`` a fonte ainda não publicou, a segunda é luta agendada que não
    existe no card da fonte (grafia divergente ou card remontado). Colapsá-las esconderia qual
    dos dois problemas o evento tem; a Sprint 02 as soma em
    ``EventSyncReportOut.without_outcome`` e o log nomeia cada uma.

    ``official_consulted`` é o que distingue "nada a promover" de "a fonte não tinha nada", e é
    dele que a Sprint 02 deriva ``source_used``.
    """

    promoted: tuple[int, ...]
    without_outcome: tuple[int, ...]
    unmatched: tuple[int, ...]
    official_consulted: bool


@dataclass(frozen=True)
class ScheduledBout:
    """Uma luta agendada persistida, reduzida ao que o casamento precisa.

    ``fighters_by_name`` é ``{nome normalizado -> fighters.id}``: é a chave que as **duas**
    fontes usam para casar a luta persistida com a luta publicada.
    """

    bout_id: int
    fighters_by_name: dict[str, int]
    fighters_by_ufc_id: dict[str, int] = field(default_factory=dict)
    """``{ufc_fighter_id -> fighters.id}`` dos cantos que têm o identificador da fonte."""


@dataclass(frozen=True)
class _TranslatedBout:
    """Uma luta já casada e traduzida, pronta para a escrita -- nada ainda foi atribuído.

    Existe para que a fase 1 possa resolver **tudo** (inclusive o ``fighters.id`` do vencedor,
    que é lookup, não escrita) antes de a fase 2 tocar a primeira linha. É o que torna "nenhuma
    promoção parcial" estrutural (D-P7).
    """

    bout_id: int
    outcome: OfficialOutcome
    winner_id: int | None


def promote_event_bouts(
    session: Session,
    event_id: int,
    load_official: Callable[[], UfcOfficialEvent],
) -> EventPromotionReport:
    """Promove a ``completed`` as lutas AGENDADAS do evento que a fonte oficial já resolveu.

    Grava ``method``, ``round``, ``ending_time_seconds``, ``winner_id`` e ``status``.

    Idempotência é **por estado, não por flag** (RF-04): evento sem luta ``scheduled`` devolve o
    relatório vazio com ``official_consulted=False`` e ``load_official`` **não é chamado** --
    zero escrita e zero busca.

    ``load_official`` é chamado **no máximo uma vez**, e só depois do gate de estado. Ele é
    ``Callable`` lazy de propósito: carregamento eager poria a busca antes do gate e o CA-06
    deixaria de ser observável.

    Commit é do chamador; a tradução de **todas** as lutas acontece antes da primeira
    atribuição, então um rótulo desconhecido no meio do card não deixa promoção parcial.
    """
    agendadas = scheduled_bouts_by_name(session, event_id)
    if not agendadas:
        logger.info(
            "Evento %d não tem luta agendada; nada a promover, e a promoção não buscou a fonte "
            "(RF-04). A autoridade pode já ter sido lida neste mesmo clique, de graça, por quem "
            "compara o card persistido com o dela.",
            event_id,
        )
        return EventPromotionReport(
            promoted=(), without_outcome=(), unmatched=(), official_consulted=False
        )

    official = load_official()
    por_chave = fights_by_name_key(official)
    ids_no_acervo = ufc_ids_in_acervo(session, official)

    # FASE 1 -- casar e traduzir TUDO. Nenhuma atribuição acontece neste laço (D-P7).
    traduzidas: list[_TranslatedBout] = []
    sem_desfecho: list[int] = []
    nao_casadas: list[int] = []
    usadas: set[int] = set()
    for persistida in agendadas:
        da_fonte = match_persisted_fight(persistida, official, por_chave, ids_no_acervo)
        if da_fonte is None or da_fonte.fight_id in usadas:
            nao_casadas.append(persistida.bout_id)
            continue
        usadas.add(da_fonte.fight_id)
        desfecho = translate_outcome(da_fonte)
        if desfecho is None:
            sem_desfecho.append(persistida.bout_id)
            continue
        traduzidas.append(
            _TranslatedBout(
                bout_id=persistida.bout_id,
                outcome=desfecho,
                winner_id=_persisted_winner_id(persistida, da_fonte, desfecho),
            )
        )

    # FASE 2 -- escrever. Só se chega aqui quando toda tradução passou.
    promovidas: list[int] = []
    for traduzida in traduzidas:
        luta = session.get(Bout, traduzida.bout_id)
        if luta is None:  # pragma: no cover - a consulta da fase 1 acabou de devolvê-la
            continue
        luta.method = traduzida.outcome.method
        luta.round = traduzida.outcome.round
        luta.ending_time_seconds = traduzida.outcome.ending_time_seconds
        luta.winner_id = traduzida.winner_id
        luta.status = BoutStatus.COMPLETED
        promovidas.append(traduzida.bout_id)

    if nao_casadas:
        logger.warning(
            "Evento %d: %d luta(s) agendada(s) não existem no card da fonte oficial (%s); "
            "grafia divergente ou card remontado -- nunca casadas no escuro.",
            event_id,
            len(nao_casadas),
            nao_casadas,
        )
    if sem_desfecho:
        logger.info(
            "Evento %d: %d luta(s) casada(s) sem desfecho publicado pela fonte (%s).",
            event_id,
            len(sem_desfecho),
            sem_desfecho,
        )
    logger.info("Evento %d: %d luta(s) promovida(s) a completed.", event_id, len(promovidas))

    return EventPromotionReport(
        promoted=tuple(promovidas),
        without_outcome=tuple(sem_desfecho),
        unmatched=tuple(nao_casadas),
        official_consulted=True,
    )


def scheduled_bouts_by_name(session: Session, event_id: int) -> list[ScheduledBout]:
    """As lutas ``scheduled`` do evento, com o nome normalizado de cada canto.

    **Pública desde a Sprint 02 da SPEC 012** (DP-13), quando nasceu o segundo callsite: o
    fallback da Cito (``ingestion.cito.outcome_fallback``) precisa exatamente das lutas que
    sobraram ``scheduled`` depois da fonte oficial, com o nome normalizado de cada canto.
    Promovida **como está**, sem generalização -- o mesmo movimento que o projeto já fez com
    ``enforce_human_gate`` (M6, Slice 03), ``load_existing_fighters`` (M6, Slice 06) e
    ``EVENT_DATE_TOLERANCE`` (M9, Slice 04). Duas cópias desta consulta em módulos diferentes é
    a duplicação que mais machucaria aqui.

    **Não reusa** ``fighter_ids._persisted_bouts_by_event`` (varre a janela inteira, sem filtro
    de ``status``) nem ``sync_scheduled.persisted_bout_corners`` (chaveia por par de
    ``fighter_id``, sem nome e sem ``status``): são consultas parecidas com escopos diferentes,
    segunda ocorrência da forma, e extrair um lugar comum agora violaria a rule of three -- a
    mesma justificativa que ``fighter_ids._fetch_payload`` já registra no próprio docstring.
    """
    statement = (
        select(Bout.id, Fighter.id, Fighter.name_normalized, Fighter.ufc_fighter_id)
        .join(BoutFighter, BoutFighter.bout_id == Bout.id)
        .join(Fighter, Fighter.id == BoutFighter.fighter_id)
        .where(Bout.event_id == event_id, Bout.status == BoutStatus.SCHEDULED)
        .order_by(Bout.id, Fighter.id)
    )
    por_luta: dict[int, ScheduledBout] = {}
    for bout_id, fighter_id, name_normalized, ufc_fighter_id in session.execute(statement):
        luta = por_luta.get(bout_id)
        if luta is None:
            luta = ScheduledBout(bout_id=bout_id, fighters_by_name={})
            por_luta[bout_id] = luta
        luta.fighters_by_name[name_normalized] = fighter_id
        if ufc_fighter_id is not None:
            luta.fighters_by_ufc_id[ufc_fighter_id] = fighter_id
    return list(por_luta.values())


def ufc_ids_in_acervo(session: Session, official: UfcOfficialEvent) -> frozenset[str]:
    """Os ``ufc_fighter_id`` do card da fonte que já pertencem a algum lutador do acervo."""
    ids = {str(canto.fighter_id) for fight in official.fight_card for canto in fight.fighters}
    if not ids:
        return frozenset()
    statement = select(Fighter.ufc_fighter_id).where(Fighter.ufc_fighter_id.in_(ids))
    return frozenset(valor for valor in session.scalars(statement) if valor is not None)


def _sobrenome(nome_normalizado: str) -> str:
    partes = nome_normalizado.split()
    return partes[-1] if partes else ""


def match_persisted_fight(
    persistida: ScheduledBout,
    official: UfcOfficialEvent,
    por_chave: dict[frozenset[str], UfcOfficialFight],
    ids_no_acervo: frozenset[str],
) -> UfcOfficialFight | None:
    """A luta da fonte que é esta luta persistida, do sinal mais forte para o mais fraco.

    1. **Par de nomes normalizados** (D-P6) -- o caminho comum.
    2. **Par de ``ufc_fighter_id``** -- o nome divergiu, mas os dois identificadores são os da
       fonte (caso real: ``Matthieu Duclos`` x ``Matthieu Letho-Duclos``, evento 830).
    3. **Âncora por id + sobrenome** -- um canto casa por id; o outro não tem id, tem o mesmo
       sobrenome do adversário da fonte, e o id desse adversário não pertence a ninguém do
       acervo (caso real: ``Joseph Kropschot`` x ``Joe Kropschot``, evento 810). Sem sobrenome
       igual pode ser troca de adversário, e aí não casa.

    Fora disso, ``None``: nunca casar no escuro (ADR 0005).
    """
    por_nome = por_chave.get(frozenset(persistida.fighters_by_name))
    if por_nome is not None:
        return por_nome
    if len(persistida.fighters_by_name) != 2:
        return None

    ids = persistida.fighters_by_ufc_id
    for fight in official.fight_card:
        da_fonte = {str(canto.fighter_id): canto for canto in fight.fighters}
        if len(ids) == 2 and set(ids) == set(da_fonte):
            return fight
        if len(ids) != 1:
            continue
        (ancora,) = ids
        if ancora not in da_fonte or len(da_fonte) != 2:
            continue
        (adversario,) = (canto for id_, canto in da_fonte.items() if id_ != ancora)
        if str(adversario.fighter_id) in ids_no_acervo:
            return None
        sem_id = [nome for nome, fid in persistida.fighters_by_name.items() if fid != ids[ancora]]
        if len(sem_id) == 1 and _sobrenome(sem_id[0]) == _sobrenome(
            normalized_source_name(adversario)
        ):
            return fight
        return None
    return None


def fights_by_name_key(official: UfcOfficialEvent) -> dict[frozenset[str], UfcOfficialFight]:
    """Indexa o card da fonte pelo par **não-ordenado** de nomes normalizados (D-P6).

    É o par que resolve o homônimo: o nome sozinho não distingue os dois ``Bruno Silva``, mas
    (nome, adversário, evento) distingue. ``ufc_fighter_id`` **não** serve de chave aqui -- os
    eventos defasados são justamente os que não têm ``ufc_event_id``, então o backfill de
    identificadores nunca passou por eles.

    Chave repetida **levanta**: com duas lutas respondendo pela mesma chave, qualquer escolha
    gravaria o desfecho de uma luta na outra, e o erro seria invisível porque as duas "casaram"
    (ADR 0005, nunca casar no escuro).
    """
    por_chave: dict[frozenset[str], UfcOfficialFight] = {}
    for fight in official.fight_card:
        chave = frozenset(normalized_source_name(canto) for canto in fight.fighters)
        if chave in por_chave:
            raise UfcOfficialOutcomeError(
                f"O card do evento {official.event_id} da fonte oficial tem duas lutas com o "
                f"mesmo par de nomes ({sorted(chave)}): {por_chave[chave].fight_id} e "
                f"{fight.fight_id}. Casar no escuro gravaria o desfecho de uma luta na outra."
            )
        por_chave[chave] = fight
    return por_chave


def normalized_source_name(fighter: UfcOfficialFighter) -> str:
    """O nome normalizado de um canto da fonte -- a mesma chave que ``fighters`` guarda."""
    name = fighter.name
    return normalize_name(f"{name.first_name} {name.last_name}".strip())


def persisted_corners(persistida: ScheduledBout, da_fonte: UfcOfficialFight) -> dict[int, int]:
    """``{FighterId da fonte -> fighters.id persistido}`` para os cantos da luta casada.

    Pelos mesmos sinais de ``match_persisted_fight``: nome, depois ``ufc_fighter_id``, e por
    último o único canto persistido que sobrou com o único canto da fonte que sobrou (o caso da
    âncora).
    """
    mapa: dict[int, int] = {}
    restantes = dict(persistida.fighters_by_name)
    for canto in da_fonte.fighters:
        nome = normalized_source_name(canto)
        por_id = persistida.fighters_by_ufc_id.get(str(canto.fighter_id))
        if nome in restantes:
            mapa[canto.fighter_id] = restantes.pop(nome)
        elif por_id is not None and por_id in restantes.values():
            mapa[canto.fighter_id] = por_id
            restantes = {n: f for n, f in restantes.items() if f != por_id}
    faltando = [canto for canto in da_fonte.fighters if canto.fighter_id not in mapa]
    if len(faltando) == 1 and len(restantes) == 1:
        mapa[faltando[0].fighter_id] = next(iter(restantes.values()))
    return mapa


def _persisted_winner_id(
    persistida: ScheduledBout,
    da_fonte: UfcOfficialFight,
    desfecho: OfficialOutcome,
) -> int | None:
    """Traduz o vencedor da fonte no ``fighters.id`` persistido, pelo nome normalizado.

    ``None`` quando não houve vencedor (empate, no contest, luta anulada) -- e nesse caso é o
    ``method`` que carrega a informação, porque ``BoutMethod`` não tem ``DRAW``.

    Vencedor que a fonte aponta mas que não está entre os cantos persistidos **levanta**: a luta
    casou pelo par de nomes, então o vencedor tem de ser um dos dois. Gravar ``None`` ali
    fabricaria um empate em silêncio -- exatamente a família de defeito que esta sprint evita.
    """
    if desfecho.winner_fighter_id is None:
        return None
    vencedor = persisted_corners(persistida, da_fonte).get(desfecho.winner_fighter_id)
    if vencedor is None:
        raise UfcOfficialOutcomeError(
            f"O vencedor {desfecho.winner_fighter_id} da fonte oficial não está entre os cantos "
            f"persistidos da luta {persistida.bout_id} ({sorted(persistida.fighters_by_name)}); "
            "gravar vencedor nulo aqui fabricaria um empate."
        )
    return vencedor
