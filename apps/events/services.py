"""Services de escrita do app de events (SPEC 012, M10).

Orquestra a **sincronização de um evento sob demanda**: promove as lutas agendadas com o desfecho
da fonte oficial (autoridade, ADR 0008), cai na Cito onde a autoridade não tem o dado, e devolve
um relatório que declara **qual fonte foi usada e quanto custou de quota** (RF-03). Expõe também
a varredura de catálogo que resolve ``events.ufc_event_id``.

A camada existe porque o router é fino: ele valida, traduz exceção em status e monta o schema. O
precedente é ``apps.predictions.services``, que já encapsula o primeiro endpoint de escrita da
API v1.

Conhecimento de fonte não sobe para cá
--------------------------------------
Os dois carregadores chegam por injeção (``EventSyncSources``). Este módulo sabe a **ordem de
precedência** e o **gate de estado**; não sabe que a Cito tem free tier de 500 req/mês, nem qual
o nome do arquivo de cache de cada fonte. Isso vive em ``ingestion.cito.outcome_fallback`` e
``ingestion.ufc_official.promotion``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.orm import Session

from apps.events.models import Event
from ingestion.cito.client import CitoError, QuotaExceededError
from ingestion.cito.outcome_fallback import (
    CITO_CALLS_PER_EVENT,
    CitoEventOutcomes,
    CitoFallbackReport,
    promote_event_bouts_from_cito,
)
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.client import UfcOfficialClient
from ingestion.ufc_official.discovery import (
    discover_official_catalog,
    map_official_event_ids,
    select_window_events,
)
from ingestion.ufc_official.dto import UfcOfficialEvent
from ingestion.ufc_official.promotion import promote_event_bouts

logger = logging.getLogger(__name__)

# Relatório de "a reserva não foi acionada": evento sem ``cito_slug`` (DP-09). Constante porque
# o valor é o mesmo em todo callsite e um literal repetido divergiria.
_SEM_FALLBACK = CitoFallbackReport(
    promoted=(), without_outcome=(), unmatched=(), cito_consulted=False, quota_calls_spent=0
)

SourceUsed = Literal["ufc_official", "cito", "none"]
"""Qual fonte o clique de fato consultou.

Definido **aqui** e importado pelo schema: um ``Literal`` redigitado nos dois lugares divergiria
em silêncio (mesmo motivo de ``EventWhen`` viver em ``selectors``).
"""


@dataclass(frozen=True)
class EventSyncSources:
    """De onde o desfecho vem. Dependência **única** do endpoint de sincronização.

    Os dois carregadores são por-identificador, não lazy: é o service que fecha a closure lazy,
    porque é ele que conhece o gate de estado e a ordem de precedência. Nos testes a dependência
    é sobreposta por um espião que **conta** consultas -- e o espião tem de viver aqui, no nível
    do carregador, porque o caminho da oficial lê um cache em disco e um espião de HTTP não
    distinguiria "cache hit" de "nem tentou resolver a fonte".
    """

    load_official: Callable[[int], UfcOfficialEvent]
    load_cito: Callable[[str], CitoEventOutcomes]


class MissingOfficialEventIdError(Exception):
    """Evento sem ``ufc_event_id``: o router traduz em **409** ``missing_official_id`` (RF-02).

    Levantada **antes** de qualquer carregador ser resolvido -- é isso que torna "zero chamadas a
    qualquer fonte" (CA-07) uma propriedade do código, não uma promessa. O ``sync`` **não** chama
    o ``discover`` por dentro (D-03): o 409 é o protocolo que diz à interface para chamá-lo.
    """


@dataclass(frozen=True)
class EventSyncReport:
    """O que o clique fez -- e o que custou.

    ``without_outcome`` **soma** os dois diagnósticos que a promoção mantém separados ("a fonte
    não tinha o desfecho" e "a luta não casou no card"): o contrato HTTP pede um número só, e o
    log continua nomeando cada causa.
    """

    promoted: int
    without_outcome: int
    source_used: SourceUsed
    quota_calls_spent: int


def sync_event_outcomes(
    session: Session, event: Event, sources: EventSyncSources
) -> EventSyncReport:
    """Promove as lutas agendadas do evento e devolve o relatório; **commita**.

    Ordem load-bearing: o gate do identificador (RF-02) vem **antes** de qualquer closure de
    carregador ser montada, e o gate de estado (RF-04) vive dentro de ``promote_event_bouts`` --
    evento sem luta ``scheduled`` não consulta fonte nenhuma e sai com ``source_used="none"``.

    O ``commit`` é explícito porque ``mma_analytics.db.get_session`` nunca commita (a API v1
    nasceu somente-leitura). Sem ele, o endpoint responderia 200 com a sessão do request
    descartada no teardown e nada gravado. Nos testes a dependência de sessão é sobreposta pela
    sessão transacional da fixture, e este ``commit`` não encerra a transação externa do teste.
    """
    if event.ufc_event_id is None:
        raise MissingOfficialEventIdError(
            f"O evento {event.id} ({event.name!r}) não tem ufc_event_id; chame "
            "POST /api/v1/catalog/discover antes. Nenhuma fonte foi consultada."
        )
    ufc_event_id = int(event.ufc_event_id)

    oficial = promote_event_bouts(session, event.id, lambda: sources.load_official(ufc_event_id))
    # As lutas que a autoridade não resolveu são exatamente as que a substituta tentaria. É
    # delas que a degradação (DP-07) presta contas quando a Cito falha.
    remanescentes = oficial.without_outcome + oficial.unmatched
    reserva = _promote_from_cito(session, event, sources, remanescentes=remanescentes)

    # ``without_outcome`` é a soma do ÚLTIMO relatório (DP-05): quando a Cito foi consultada, as
    # lutas que a autoridade resolveu já saíram de ``scheduled``, então é o relatório dela que
    # descreve o que sobrou.
    ultimo_sem_desfecho, ultimo_nao_casadas = (
        (reserva.without_outcome, reserva.unmatched)
        if reserva.cito_consulted
        else (oficial.without_outcome, oficial.unmatched)
    )

    session.commit()
    return EventSyncReport(
        promoted=len(oficial.promoted) + len(reserva.promoted),
        without_outcome=len(ultimo_sem_desfecho) + len(ultimo_nao_casadas),
        source_used=_source_used(
            official_consulted=oficial.official_consulted,
            cito_consulted=reserva.cito_consulted,
        ),
        quota_calls_spent=reserva.quota_calls_spent,
    )


def _promote_from_cito(
    session: Session,
    event: Event,
    sources: EventSyncSources,
    *,
    remanescentes: tuple[int, ...],
) -> CitoFallbackReport:
    """Tenta a substituta de menor precedência nas lutas que a autoridade não resolveu.

    **Degrada, não derruba** (DP-07): ``CitoError`` (inclusive ``CitoRateLimitError``) e
    ``QuotaExceededError`` são capturados, a resposta segue 200 e as promoções da autoridade
    permanecem. Três razões: a autoridade é a autoridade e o trabalho correto dela não se joga
    fora por um soluço da substituta; derrubar faria o retry gastar quota de novo, que é o que o
    gate existe para evitar; e as lutas restantes já são contadas em ``without_outcome``.

    ``CitoOutcomeError`` **não** é capturado de propósito: token de método desconhecido é falha
    no **conteúdo** que a Cito afirmou, não na disponibilidade dela, e degradá-lo viraria "sem
    desfecho" em silêncio.

    Na degradação, ``quota_calls_spent`` reporta o **teto**, nunca zero: ``CallBudget.charge``
    cobra ANTES do fetch, então se o cliente foi alcançado a chamada já estava paga. Subdeclarar
    custo é o defeito oposto, e é por isso que ``GapAmbiguityError`` carrega a quota já gasta.

    E, pela mesma razão, a degradação devolve as lutas ``remanescentes`` em ``without_outcome``:
    elas seguem agendadas, e reportar zero subdeclararia o **problema** do mesmo jeito que
    reportar zero quota subdeclararia o **custo**.

    Evento sem ``cito_slug`` não tem fallback, e isso **não** é 409 (DP-09): o 409 é
    exclusivamente sobre ``ufc_event_id``. Aqui a reserva é pulada com aviso, e nenhuma chamada
    é disparada no escuro.
    """
    cito_slug = event.cito_slug
    if cito_slug is None:
        logger.warning(
            "Evento %d (%r) não tem cito_slug; o fallback para a Cito foi pulado e as lutas sem "
            "desfecho na fonte oficial seguem agendadas. Sem o identificador não há como pedir "
            "as stats -- e pedir no escuro gastaria quota por um palpite.",
            event.id,
            event.name,
        )
        return _SEM_FALLBACK
    try:
        return promote_event_bouts_from_cito(
            session, event.id, lambda: sources.load_cito(cito_slug)
        )
    except (CitoError, QuotaExceededError) as exc:
        logger.warning(
            "Evento %d: a Cito falhou no fallback (%s). As promoções da fonte oficial foram "
            "mantidas e as lutas restantes seguem agendadas; o custo é reportado como o teto de "
            "%d chamada(s), porque a cobrança acontece antes do fetch.",
            event.id,
            exc,
            CITO_CALLS_PER_EVENT,
        )
        return CitoFallbackReport(
            promoted=(),
            without_outcome=remanescentes,
            unmatched=(),
            cito_consulted=True,
            quota_calls_spent=CITO_CALLS_PER_EVENT,
        )


def _source_used(*, official_consulted: bool, cito_consulted: bool) -> SourceUsed:
    """A fonte de **MENOR** precedência consultada (DP-04).

    O ``Literal`` da SPEC tem um valor só e as duas fontes podem escrever no mesmo evento;
    ``"cito"`` passa a significar "este evento precisou de dado de menor precedência" -- o fato
    que importa para a ADR 0008. Nada de custo fica escondido, porque ``quota_calls_spent``
    declara o gasto ao lado.
    """
    if cito_consulted:
        return "cito"
    return "ufc_official" if official_consulted else "none"


@dataclass(frozen=True)
class CatalogDiscoverReport:
    """O que a varredura de catálogo MUDOU DE ESTADO -- e o que custou em requisições."""

    mapped: int
    still_unmapped: int
    requests_spent: int


def discover_official_event_ids(
    session: Session, *, client: UfcOfficialClient | None, cache: OfficialEventCache
) -> CatalogDiscoverReport:
    """Varre o catálogo oficial, mapeia ``events.ufc_event_id`` e reporta; **commita**.

    ``mapped`` é a diferença entre os pendentes de **antes** e os de **depois** da varredura, não
    o ``DiscoveryReport.matched``: aquele conta "corroborado pela fonte" e num rerun devolveria o
    total inteiro de novo, fazendo a interface ler "mapeei 638" quando nada mudou. Medir o estado
    em vez da narração é a lição do cache ``bout_features`` -- a narração dizia uma coisa, o
    estado dizia outra, e ninguém leu o log.

    A varredura é chamada em **duas partes** (``discover_official_catalog`` ->
    ``map_official_event_ids``) e não por ``run_discovery`` porque é o ``CatalogScan`` que
    carrega ``misses`` -- e ``misses`` são requisições (fronteira e buracos). O
    ``DiscoveryReport`` não os expõe.

    **Sem gate de quota** (D-05): a fonte é gratuita, sem autenticação e sem teto documentado. O
    ``client=None`` é o modo offline, em que nada é requisitado.
    """
    pendentes_antes = _unmapped_window_event_ids(session)
    scan = discover_official_catalog(client, cache)
    map_official_event_ids(session, scan)
    pendentes_depois = _unmapped_window_event_ids(session)
    session.commit()

    relatorio = CatalogDiscoverReport(
        mapped=len(pendentes_antes - pendentes_depois),
        still_unmapped=len(pendentes_depois),
        # Sem cliente nada foi requisitado: os "misses" são ids ausentes do disco, não
        # requisições. Com cliente, cada miss **foi** uma requisição, e contar só ``fetched``
        # subdeclararia o custo.
        requests_spent=(scan.fetched + scan.misses) if client is not None else 0,
    )
    logger.info(
        "Varredura de catálogo pelo endpoint: %d evento(s) ganharam ufc_event_id, %d seguem sem "
        "identificador, %d requisição(ões) à fonte oficial (zero quota).",
        relatorio.mapped,
        relatorio.still_unmapped,
        relatorio.requests_spent,
    )
    return relatorio


def _unmapped_window_event_ids(session: Session) -> set[int]:
    """Ids dos eventos da janela que seguem sem ``ufc_event_id``.

    Reusa ``select_window_events`` -- **guarda única** da janela da RF-03. Repetir aqui o
    predicado ``Event.date >= OFFICIAL_WINDOW_START`` criaria uma segunda guarda para a mesma
    regra, e o docstring daquela função registra por que duas guardas escondem qual delas de fato
    protege.
    """
    return {event.id for event in select_window_events(session) if event.ufc_event_id is None}
