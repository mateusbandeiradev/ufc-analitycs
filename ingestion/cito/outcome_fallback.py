"""Desfecho da Cito como substituta de menor precedência da fonte oficial (SPEC 012, Sprint 02).

A ADR 0008 declarou a fonte oficial da UFC a **autoridade do desfecho** (método, vencedor, round
e tempo). A Cito deixou de ser "reserva por custo" e passou a ser **substituta**: entra só onde a
autoridade não tem o dado -- e com teto de **uma** chamada por evento (RF-08).

Por que o conhecimento da Cito mora aqui, e não em ``apps/``
------------------------------------------------------------
DTO, cache, ``CallBudget`` e gate humano são detalhes desta fonte. O service de ``apps.events``
orquestra as duas fontes e declara o custo na resposta; ele não precisa saber que a Cito tem free
tier de 500 req/mês nem qual o nome do arquivo de cache.

O custo viaja junto com o dado
------------------------------
``CitoEventOutcomes`` carrega ``quota_calls_spent`` porque é o relatório HTTP que tem de
declará-lo (RF-03): gasto invisível é exatamente o que o gate existe para impedir, e o service
não teria como derivar o custo depois do fato (um cache hit e um fetch devolvem o mesmo dado).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.orm import Session

from apps.bouts.enums import BoutMethod, BoutStatus
from apps.bouts.models import Bout
from ingestion.cito.cache import EventStatsCache
from ingestion.cito.client import CitoClient
from ingestion.cito.dto import CitoBout, CitoEvent
from ingestion.cito.gap_sync import map_stats_to_event
from ingestion.cito.gate import enforce_human_gate
from ingestion.incremental import is_known_method_token, map_bout_core
from ingestion.normalize import normalize_name
from ingestion.ufc_official.promotion import ScheduledBout, scheduled_bouts_by_name

logger = logging.getLogger(__name__)

# Teto da RF-08: **uma** chamada de stats por evento, nunca por luta. O caminho luta-a-luta
# (``/bouts/{id}/stats``) custaria ~12 chamadas pelo mesmo dado e está proibido desde a ADR 0005.
# Definido aqui, ao lado do carregador que o aplica, e importado por quem precisa reportá-lo --
# o número redigitado em dois lugares divergiria em silêncio.
CITO_CALLS_PER_EVENT = 1


@dataclass(frozen=True)
class CitoEventOutcomes:
    """O card da Cito desembrulhado, com o que buscá-lo custou de quota.

    O custo viaja com o dado porque é o relatório HTTP que tem de declará-lo, e o service não
    teria como derivá-lo depois do fato: um cache hit e um fetch devolvem o mesmo ``event``.
    """

    event: CitoEvent
    quota_calls_spent: int


def load_cito_outcomes(
    event_slug: str, *, cache: EventStatsCache, client: CitoClient, authorized_by: str
) -> CitoEventOutcomes:
    """Uma chamada de stats por evento, no máximo -- e o gate humano ANTES dela.

    O gate é aplicado **aqui**, não no router, porque é aqui que a primeira unidade de quota
    poderia ser gasta; e o carregador é invocado de forma lazy pelo service, só quando sobrou
    luta agendada depois da fonte oficial. Cache hit custa **zero**.

    ``authorized_by`` é a identificação de quem autorizou o gasto, repassada à terceira porta do
    gate (RF-10). Identificação em branco levanta ``HumanGateNotConfirmedError`` antes de
    qualquer fetch.
    """
    enforce_human_gate(fixture=False, confirmed=False, confirmado_pela_interface=authorized_by)
    stats, cache_hit = cache.get_or_fetch(event_slug, client.fetch_event_stats)
    custo = 0 if cache_hit else CITO_CALLS_PER_EVENT
    logger.info(
        "Desfecho da Cito carregado para o evento %r (%d chamada(s) de quota).",
        event_slug,
        custo,
    )
    return CitoEventOutcomes(event=map_stats_to_event(stats), quota_calls_spent=custo)


class CitoOutcomeError(Exception):
    """A Cito publicou um desfecho que não se traduz, ou um vencedor que não está no card.

    **NÃO** descende de ``CitoError`` de propósito: o service captura ``CitoError`` para
    **degradar** a resposta a 200 (falha da substituta não joga fora o trabalho correto da
    autoridade), e um token de método desconhecido degradando viraria "sem desfecho" em silêncio
    -- a família de defeito com quatorze ocorrências no M9. Aqui a falha é no **conteúdo** que a
    Cito afirmou, não na disponibilidade dela, e ela tem de ser ruidosa.
    """


@dataclass(frozen=True)
class CitoFallbackReport:
    """O que o fallback fez -- com os diagnósticos separados, como o relatório da oficial.

    ``without_outcome`` é luta casada cujo desfecho a Cito não publicou **inteiro** -- ``method``
    ausente, ou ``method`` presente com round/tempo nulo (o "desfecho pela metade"); ``unmatched``
    é luta agendada que não existe no card da Cito (ou cujo canto chegou sem nome de exibição).
    Causas diferentes de "não promovi", nunca num balde só -- e as duas formas de ausência de
    dado moram no mesmo balde de propósito, com o log nomeando qual das duas aconteceu.

    ``cito_consulted`` distingue "não havia o que promover" de "a Cito não tinha o desfecho", e é
    dele que o service deriva ``source_used``.
    """

    promoted: tuple[int, ...]
    without_outcome: tuple[int, ...]
    unmatched: tuple[int, ...]
    cito_consulted: bool
    quota_calls_spent: int


@dataclass(frozen=True)
class _TranslatedCitoBout:
    """Uma luta já casada e traduzida, pronta para a escrita -- nada ainda foi atribuído.

    Espelha ``promotion._TranslatedBout``: existe para que a fase 1 resolva **tudo** (inclusive o
    ``fighters.id`` do vencedor, que é lookup, não escrita) antes de a fase 2 tocar a primeira
    linha. É o que torna "nenhuma promoção parcial" estrutural.

    ``round`` e ``ending_time_seconds`` são **obrigatórios** aqui, embora o ``BoutCore`` da Cito
    os declare opcionais: é o tipo que torna "nenhum ``completed`` com campo nulo" estrutural em
    vez de comentário, como o ``OfficialOutcome`` da fonte oficial já fazia. Quem não tem os dois
    não chega a ser traduzido -- sai em ``without_outcome``.
    """

    bout_id: int
    method: BoutMethod
    round: int
    ending_time_seconds: int
    winner_id: int | None


def promote_event_bouts_from_cito(
    session: Session, event_id: int, load_cito: Callable[[], CitoEventOutcomes]
) -> CitoFallbackReport:
    """Promove as lutas que SOBRARAM ``scheduled`` no evento, com o desfecho da Cito.

    Chamada **depois** de ``promote_event_bouts``: as lutas que a fonte oficial resolveu já não
    são ``scheduled``, e o ``SELECT`` de ``scheduled_bouts_by_name`` dispara autoflush, então a
    consulta vê o estado pós-promoção dentro da mesma transação. Sem luta agendada sobrando,
    ``load_cito`` **não é chamado** -- zero quota (RF-04 aplicada à segunda fonte).

    O ``corner`` da Cito **não é lido** em nenhum ponto (ADR 0007: na Cito o canto é o desfecho
    renomeado, com 99,7% de vitórias do vermelho). O vencedor sai do ``winner_slug``, resolvido
    no canto e daí no ``fighters.id`` persistido pelo **nome de exibição** normalizado.

    Duas fases: recusar o que não se traduz e resolver tudo, **depois** escrever. Commit é do
    chamador. ``bouts.source`` não muda e ``bout_fighters`` não é tocada.
    """
    agendadas = scheduled_bouts_by_name(session, event_id)
    if not agendadas:
        logger.info(
            "Evento %d não tem luta agendada sobrando; a Cito não foi consultada (RF-04).",
            event_id,
        )
        return CitoFallbackReport(
            promoted=(),
            without_outcome=(),
            unmatched=(),
            cito_consulted=False,
            quota_calls_spent=0,
        )

    desfechos = load_cito()
    por_chave = _bouts_by_name_key(desfechos.event)

    # FASE 1 -- casar, recusar e traduzir TUDO. Nenhuma atribuição acontece neste laço.
    traduzidas: list[_TranslatedCitoBout] = []
    sem_desfecho: list[int] = []
    pela_metade: list[int] = []
    nao_casadas: list[int] = []
    for persistida in agendadas:
        da_fonte = por_chave.get(frozenset(persistida.fighters_by_name))
        if da_fonte is None:
            nao_casadas.append(persistida.bout_id)
            continue
        # A ordem das quatro guardas é load-bearing.
        if da_fonte.method is None:
            # Sem desfecho publicado. JAMAIS ``NO_CONTEST`` por default: ``_map_cito_method``
            # degrada método nulo com um log que ninguém lê, e isso gravaria no rótulo que o
            # modelo treina um desfecho que a Cito não afirmou.
            sem_desfecho.append(persistida.bout_id)
            continue
        if not is_known_method_token(da_fonte.method):
            # Precedente: ``gap_sync._reject_unknown_methods``. Quem **cria** o desfecho recusa
            # o token desconhecido em vez de deixá-lo degradar.
            raise CitoOutcomeError(
                f"Método desconhecido na luta {da_fonte.bout_id!r} do card da Cito "
                f"(evento {event_id}): {da_fonte.method!r}. Nenhum token fora do mapa é "
                "traduzido: mapeá-lo por default gravaria um desfecho que a Cito não afirmou."
            )
        # Seguro: token conhecido e não-nulo tornam os ramos de degradação de
        # ``_map_cito_method`` inalcançáveis. De ``core`` usam-se method/round/tempo --
        # ``winner_corner`` NÃO (vem do par de slugs) e ``weight_class`` tampouco (peso tem
        # backfill próprio, que filtra ``source="kaggle"``).
        core = map_bout_core(da_fonte)
        round_, tempo = core["round"], core["ending_time_seconds"]
        if round_ is None or tempo is None:
            # Desfecho pela metade: a Cito afirmou o método mas não publicou o resto. A fonte
            # oficial **levanta** nesse caso (``UfcOfficialOutcomeError``); aqui a luta é pulada
            # com aviso, porque isto é **ausência de dado** -- a mesma família de ``method is
            # None`` -- e levantar abortaria a transação, descartando as promoções que a
            # autoridade já fez nela. Medido: 2 de 1.929 lutas com ``method`` no cache local.
            pela_metade.append(persistida.bout_id)
            continue
        traduzidas.append(
            _TranslatedCitoBout(
                bout_id=persistida.bout_id,
                method=core["method"],
                round=round_,
                ending_time_seconds=tempo,
                winner_id=_persisted_winner_id(persistida, da_fonte, event_id=event_id),
            )
        )

    # FASE 2 -- escrever. Só se chega aqui quando toda tradução passou.
    promovidas: list[int] = []
    for traduzida in traduzidas:
        luta = session.get(Bout, traduzida.bout_id)
        if luta is None:  # pragma: no cover - a consulta da fase 1 acabou de devolvê-la
            continue
        luta.method = traduzida.method
        luta.round = traduzida.round
        luta.ending_time_seconds = traduzida.ending_time_seconds
        luta.winner_id = traduzida.winner_id
        luta.status = BoutStatus.COMPLETED
        promovidas.append(traduzida.bout_id)

    if nao_casadas:
        logger.warning(
            "Evento %d: %d luta(s) agendada(s) não existem no card da Cito (%s); grafia "
            "divergente, canto sem nome de exibição ou card remontado -- nunca casadas no "
            "escuro.",
            event_id,
            len(nao_casadas),
            nao_casadas,
        )
    if sem_desfecho:
        logger.info(
            "Evento %d: %d luta(s) casada(s) sem desfecho publicado pela Cito (%s).",
            event_id,
            len(sem_desfecho),
            sem_desfecho,
        )
    if pela_metade:
        logger.warning(
            "Evento %d: %d luta(s) com desfecho pela metade na Cito (%s) -- método publicado "
            "com round ou tempo nulo. Seguem agendadas e contam em without_outcome; promovê-las "
            "gravaria completed com campo nulo, que é o que a fonte oficial recusa.",
            event_id,
            len(pela_metade),
            pela_metade,
        )
    logger.info(
        "Evento %d: %d luta(s) promovida(s) a completed com o desfecho da Cito.",
        event_id,
        len(promovidas),
    )

    return CitoFallbackReport(
        promoted=tuple(promovidas),
        without_outcome=tuple(sem_desfecho + pela_metade),
        unmatched=tuple(nao_casadas),
        cito_consulted=True,
        quota_calls_spent=desfechos.quota_calls_spent,
    )


def _bouts_by_name_key(event: CitoEvent) -> dict[frozenset[str], CitoBout]:
    """Indexa o card da Cito pelo par **não-ordenado** de nomes de exibição normalizados.

    É o par que resolve o homônimo: o nome sozinho não distingue os dois ``Bruno Silva``, mas
    (nome, adversário, evento) distingue.

    O insumo é o **nome de exibição** (``CitoCorner.name``), nunca o slug (DP-06): os dois
    normalizadores do projeto divergem na pontuação -- ``normalize_name`` a **preserva**
    (``"T.J. Dillashaw"`` -> ``"t.j. dillashaw"``) e o slug com hífen virando espaço daria
    ``"t j dillashaw"``, que é outra chave. Como o ``fighters.name_normalized`` dos eventos
    defasados nasceu do nome de exibição da Cito (via ``corner_profile_to_fighter``), é ele que
    faz round-trip exato; o slug é suposição. Quando o nome de exibição falta,
    ``map_bout_blocks`` cai no slug e a luta sai como **não casada** -- nunca casada errado.

    Chave repetida **levanta**: com duas lutas respondendo pela mesma chave, qualquer escolha
    gravaria o desfecho de uma luta na outra, e o erro seria invisível porque as duas "casaram"
    (ADR 0005, nunca casar no escuro).
    """
    por_chave: dict[frozenset[str], CitoBout] = {}
    for bout in event.bouts:
        chave = frozenset(normalize_name(canto.name) for canto in bout.corners)
        if chave in por_chave:
            raise CitoOutcomeError(
                f"O card do evento {event.event_id!r} da Cito tem duas lutas com o mesmo par de "
                f"nomes ({sorted(chave)}): {por_chave[chave].bout_id!r} e {bout.bout_id!r}. "
                "Casar no escuro gravaria o desfecho de uma luta na outra."
            )
        por_chave[chave] = bout
    return por_chave


def _persisted_winner_id(
    persistida: ScheduledBout, da_fonte: CitoBout, *, event_id: int
) -> int | None:
    """Traduz o ``winner_slug`` da Cito no ``fighters.id`` persistido, pelo nome de exibição.

    ``None`` quando não houve vencedor (empate, no contest) -- e nesse caso é o ``method`` que
    carrega a informação, porque ``BoutMethod`` não tem ``DRAW``.

    Vencedor que a Cito aponta mas que não é nenhum dos dois cantos **levanta**: a luta casou
    pelo par de nomes, então o vencedor tem de ser um deles. Gravar ``None`` ali fabricaria um
    empate em silêncio.
    """
    if da_fonte.winner_slug is None:
        return None
    vencedor = next(
        (
            persistida.fighters_by_name[nome]
            for canto in da_fonte.corners
            if canto.slug == da_fonte.winner_slug
            and (nome := normalize_name(canto.name)) in persistida.fighters_by_name
        ),
        None,
    )
    if vencedor is None:
        raise CitoOutcomeError(
            f"O vencedor {da_fonte.winner_slug!r} da Cito não está entre os cantos persistidos "
            f"da luta {persistida.bout_id} do evento {event_id} "
            f"({sorted(persistida.fighters_by_name)}); gravar vencedor nulo aqui fabricaria um "
            "empate."
        )
    return vencedor
