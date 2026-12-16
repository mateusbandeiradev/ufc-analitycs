"""Router fino de events: a leitura do acervo e a **sincronização sob demanda** (SPEC 012).

Valida a entrada, delega a leitura ao selector e a escrita ao service, e devolve o response
schema; não executa query no router. ``list`` responde o envelope ``Page[EventOut]`` (recentes
primeiro, opcionalmente particionado por ``when``) e ``detail`` levanta 404 quando o event não
existe, compondo o card de bouts, a contagem por método e os destaques a partir dos selectors.

``POST /{event_id}/sync`` é o **primeiro endpoint de escrita de events** (a API era 100% de
leitura até o M10): promove as lutas agendadas com o desfecho da fonte oficial. Responde **409
``missing_official_id``** quando o evento não tem ``ufc_event_id``, sem gastar chamada nenhuma --
e é esse código que a interface usa como protocolo para chamar ``POST /catalog/discover`` antes.
O ``sync`` **não** chama o ``discover`` por dentro (D-03): cada endpoint tem um propósito só, e
esconder dezenas de requisições sequenciais dentro de "sincronizar um evento" tornaria o custo
invisível.

**A ordem de declaração das rotas é load-bearing**: ``/latest`` precede
``/{event_id}``, senão o FastAPI casa ``event_id="latest"`` e devolve 422 -- um erro
silenciosamente plausível ("id inválido") numa rota que deveria responder 200. O ``POST
/{event_id}/sync`` não entra nesse conflito: o método é outro e o caminho tem um segmento a mais.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from apps.bouts.models import Bout
from apps.events.auto_sync import run_catalog_sync, sync_status
from apps.events.models import Event
from apps.events.schemas import (
    BoutCardFighterOut,
    BoutCardOut,
    BoutHighlightOut,
    CatalogDiscoverReportOut,
    CatalogSyncStatusOut,
    EventDetailOut,
    EventHighlightsOut,
    EventOut,
    EventSummaryOut,
    EventSyncReportOut,
    FinishHighlightOut,
    UpsetHighlightOut,
)
from apps.events.selectors import (
    EventHighlights,
    EventWhen,
    collect_event_highlights,
    get_event_by_id,
    get_latest_completed_event,
    list_event_bouts,
    list_events,
    summarize_event_bouts,
)
from apps.events.services import (
    CatalogSyncReport,
    EventSyncSources,
    MissingOfficialEventIdError,
    database_today,
    sync_event_outcomes,
    sync_official_catalog,
)
from apps.fighters.models import Fighter
from apps.predictions.schemas import MatchupFighterOut
from ingestion.cito.cache import EventStatsCache
from ingestion.cito.client import CallBudget, CitoClient
from ingestion.cito.outcome_fallback import (
    CITO_CALLS_PER_EVENT,
    CitoOutcomeError,
    load_cito_outcomes,
)
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.client import UfcOfficialClient
from ingestion.ufc_official.dto import UfcOfficialContractError, UfcOfficialError
from ingestion.ufc_official.outcome import UfcOfficialOutcomeError
from ingestion.ufc_official.promotion import load_official_event
from mma_analytics.db import SessionLocal, get_session
from mma_analytics.pagination import Page, PageParams, page_params
from mma_analytics.settings import settings

router = APIRouter(prefix="/events", tags=["events"])

# Diretórios de cache em disco, declarados aqui como os **nove** entrypoints de CLI já fazem
# (quatro em ``ingestion/ufc_official/*``, cinco em ``ingestion/cito/*``). Extrair uma constante
# única agora seria refatoração de dez módulos -- chore próprio, não contrabando desta sprint.
# Os valores **têm** de bater com os das CLIs: um endpoint lendo um cache diferente do que a CLI
# escreve seria defeito silencioso, com o sintoma "o sync está lento e gasta quota", sem erro.
_OFFICIAL_CACHE_DIR = Path(".cache") / "ufc_official"
_CITO_CACHE_DIR = Path(".cache") / "cito"

# Quem autorizou o gasto de quota, para a terceira porta do gate (RF-10). Sem autenticação no
# MVP, "quem" é a **porta** -- a interface e a rota --, não uma identidade de usuário.
_AUTORIZADO_POR = "clique humano na interface (POST /api/v1/events/{event_id}/sync)"

# Contratos de erro do ``sync``, declarados para entrarem no OpenAPI. Só ``description``: o
# precedente é ``_MATCHUP_ERROR_RESPONSES`` em ``apps.predictions.api``, e a interface decide
# pelo **status** (o 409 é único nesta API), nunca por parse da prosa (D-08 da SPEC 011).
_SYNC_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    404: {"description": "Event não encontrado"},
    409: {
        "description": (
            "Event sem ufc_event_id (missing_official_id): chame POST /api/v1/catalog/discover "
            "antes. Nenhuma chamada a fonte alguma foi gasta."
        )
    },
    500: {
        "description": (
            "A fonte oficial publicou desfecho que não se traduz (unmapped_outcome_label) ou "
            "mudou de contrato (source_contract_changed), ou a Cito publicou conteúdo que o "
            "fallback recusa traduzir (cito_outcome_rejected): repetir não conserta nenhum dos "
            "três -- e no último ainda custaria quota de novo. As promoções que a fonte oficial "
            "já havia feito ficam gravadas."
        )
    },
    502: {"description": "Fonte oficial indisponível (official_source_unavailable)"},
}


def get_event_sync_sources() -> EventSyncSources:
    """Dependência: de onde o desfecho vem. Sobreposta nos testes por um espião que conta.

    A fonte oficial custa zero quota e não tem gate (D-05); a Cito custa até
    ``CITO_CALLS_PER_EVENT`` e tem o gate humano aplicado **dentro** do carregador, onde a
    primeira unidade de quota poderia ser gasta. O ``CallBudget`` nasce por request: o teto é
    por **evento**, e um orçamento de processo faria o segundo clique do dia estourar.

    O ``CitoClient`` é construído aqui em vez de por ``build_cito_client`` porque aquele exige um
    ``fixture_dir`` que só uma CLI tem (``--fixture-dir``); um endpoint não tem modo fixture.
    """
    official = OfficialEventCache(_OFFICIAL_CACHE_DIR)
    cito_cache = EventStatsCache(_CITO_CACHE_DIR)
    cito_client = CitoClient(
        token=settings.cito_api_token,
        base_url=settings.cito_base_url,
        budget=CallBudget(limit=CITO_CALLS_PER_EVENT),
    )
    return EventSyncSources(
        load_official=lambda ufc_event_id: load_official_event(
            ufc_event_id, cache=official, client=UfcOfficialClient()
        ),
        load_cito=lambda cito_slug: load_cito_outcomes(
            cito_slug,
            cache=cito_cache,
            client=cito_client,
            authorized_by=_AUTORIZADO_POR,
        ),
    )


def _detalhe(code: str, mensagem: str) -> dict[str, str]:
    """Corpo de erro com código legível por máquina ao lado da prosa (DP-03).

    A interface decide pelo **status**; o ``code`` serve ao log e à mensagem ao operador, e vem
    no mesmo corpo para que ninguém precise parsear a prosa.
    """
    return {"code": code, "message": mensagem}


def _to_bout_card_out(bout: Bout) -> BoutCardOut:
    """Monta o card de uma luta com a dupla de participantes (id, nome e canto).

    Os participantes vêm de ``bout.bout_fighters`` (eager-loaded no selector), com
    o nome via ``BoutFighter.fighter`` -- por isso a construção é explícita.
    """
    return BoutCardOut(
        id=bout.id,
        winner_id=bout.winner_id,
        method=bout.method,
        round=bout.round,
        ending_time_seconds=bout.ending_time_seconds,
        weight_class=bout.weight_class,
        source=bout.source,
        status=bout.status,
        card_section=bout.card_section,
        bout_order=bout.bout_order,
        fighters=[
            BoutCardFighterOut(
                fighter_id=bf.fighter_id,
                name=bf.fighter.name,
                corner=bf.corner,
                headshot_url=bf.fighter.headshot_url,
            )
            for bf in bout.bout_fighters
        ],
    )


def _to_fighter_out(fighter: Fighter) -> MatchupFighterOut:
    """Resolve o lutador de um destaque em id + nome.

    ``MatchupFighterOut`` é **reusado** de ``apps.predictions.schemas``: id + nome é
    exatamente o que o destaque precisa, e um segundo schema idêntico seria duplicação no
    contrato e em ``web/src/api/types.ts``.
    """
    return MatchupFighterOut(id=fighter.id, name=fighter.name)


def _to_highlights_out(destaques: EventHighlights) -> EventHighlightsOut:
    """Converte os destaques calculados do selector no schema servido.

    Cada destaque permanece nulo quando não há base (RF-13) -- nunca é substituído por
    zero. Um ``value: 0`` que chega preenchido é medição, e passa adiante como tal.
    """
    finalizacao = destaques.fastest_finish
    sig_strikes = destaques.most_sig_strikes
    quedas = destaques.most_takedowns
    zebra = destaques.biggest_upset
    return EventHighlightsOut(
        fastest_finish=(
            None
            if finalizacao is None
            else FinishHighlightOut(
                bout_id=finalizacao.bout_id,
                fighter=_to_fighter_out(finalizacao.fighter),
                method=finalizacao.method,
                round=finalizacao.round,
                ending_time_seconds=finalizacao.ending_time_seconds,
            )
        ),
        most_sig_strikes=(
            None
            if sig_strikes is None
            else BoutHighlightOut(
                bout_id=sig_strikes.bout_id,
                fighter=_to_fighter_out(sig_strikes.fighter),
                value=sig_strikes.value,
            )
        ),
        most_takedowns=(
            None
            if quedas is None
            else BoutHighlightOut(
                bout_id=quedas.bout_id,
                fighter=_to_fighter_out(quedas.fighter),
                value=quedas.value,
            )
        ),
        biggest_upset=(
            None
            if zebra is None
            else UpsetHighlightOut(
                bout_id=zebra.bout_id,
                winner=_to_fighter_out(zebra.winner),
                prob_of_winner=zebra.prob_of_winner,
                n_bouts_with_prediction=zebra.n_bouts_with_prediction,
                n_bouts=zebra.n_bouts,
            )
        ),
    )


def _to_event_detail_out(session: Session, event: Event) -> EventDetailOut:
    """Compõe o detalhe de um event: card, contagem por método e destaques.

    Dois callsites concretos -- ``/events/latest`` e ``/events/{event_id}`` servem a mesma
    forma (DEC-4), e um ``EventLatestOut`` sem campo novo seria elemento sem conteúdo,
    duplicando o schema no OpenAPI e em ``web/src/api/types.ts`` sem benefício para nenhum
    leitor.

    ``highlights`` só é calculado quando há resumo: os dois declaram ausência pelo **mesmo**
    critério (nenhuma luta realizada classificável), e ``n_bouts`` vem do resumo para que a
    zebra e a contagem por método falem do mesmo denominador.
    """
    bouts = list_event_bouts(session, event.id)
    resumo = summarize_event_bouts(bouts)
    destaques = (
        None
        if resumo is None
        else collect_event_highlights(session, bouts=bouts, n_bouts=resumo.n_bouts)
    )
    return EventDetailOut(
        **EventOut.model_validate(event).model_dump(),
        bouts=[_to_bout_card_out(bout) for bout in bouts],
        summary=None if resumo is None else EventSummaryOut.model_validate(resumo),
        highlights=None if destaques is None else _to_highlights_out(destaques),
    )


@router.get("", response_model=Page[EventOut])
def list_events_endpoint(
    session: Annotated[Session, Depends(get_session)],
    params: Annotated[PageParams, Depends(page_params)],
    when: Annotated[EventWhen | None, Query()] = None,
) -> Page[EventOut]:
    """Lista events paginados; sem ``when``, mais recentes primeiro.

    ``when=past|upcoming`` particiona o acervo (a partição deriva do ``status`` da luta,
    nunca da data sozinha) e o ``total`` passa a refletir o conjunto filtrado. O tipo é
    ``Literal``, não ``str``: sem ele o FastAPI **ignoraria** um valor inválido como
    ``when=futuro`` e devolveria o acervo inteiro com 200 -- um defeito que se parece com
    sucesso. Com o ``Literal``, a resposta é 422.
    """
    rows, total = list_events(session, when=when, limit=params.limit, offset=params.offset)
    return Page[EventOut](
        items=[EventOut.model_validate(row) for row in rows],
        total=total,
        limit=params.limit,
        offset=params.offset,
    )


@router.get("/latest", response_model=EventDetailOut)
def get_latest_event_endpoint(
    session: Annotated[Session, Depends(get_session)],
) -> EventDetailOut:
    """Detalha o último event **realizado**; 404 quando o acervo não tem nenhum.

    Declarada **antes** de ``/{event_id}`` de propósito: na ordem inversa o FastAPI casaria
    ``event_id="latest"`` e devolveria 422.

    404 (e não 200 com corpo nulo) porque um corpo nulo tornaria o tipo anulável em todo
    consumidor do contrato por causa de um estado de acervo vazio.
    """
    event = get_latest_completed_event(session)
    if event is None:
        raise HTTPException(status_code=404, detail="Nenhum event realizado no acervo")
    return _to_event_detail_out(session, event)


@router.get("/{event_id}", response_model=EventDetailOut)
def get_event_endpoint(
    event_id: int,
    session: Annotated[Session, Depends(get_session)],
) -> EventDetailOut:
    """Detalha um event pelo id com o card, a contagem por método e os destaques; 404 se não."""
    event = get_event_by_id(session, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="Event não encontrado")
    return _to_event_detail_out(session, event)


@router.post("/{event_id}/sync", response_model=EventSyncReportOut, responses=_SYNC_ERROR_RESPONSES)
def sync_event_endpoint(
    event_id: int,
    session: Annotated[Session, Depends(get_session)],
    sources: Annotated[EventSyncSources, Depends(get_event_sync_sources)],
) -> EventSyncReportOut:
    """Promove as lutas ``scheduled`` do event com o desfecho da fonte, e declara o custo.

    Idempotente **por estado, não por flag** (RF-04): evento sem luta agendada responde 200 com
    zero promovidas, sem escrever e sem consultar fonte nenhuma -- segundo clique custa zero,
    inclusive zero quota.

    404 quando o event não existe; **409 ``missing_official_id``** quando ele existe mas não tem
    ``ufc_event_id``, sem gastar chamada nenhuma (RF-02).
    """
    event = get_event_by_id(session, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="Event não encontrado")
    try:
        relatorio = sync_event_outcomes(session, event, sources)
    except MissingOfficialEventIdError as exc:
        raise HTTPException(
            status_code=409, detail=_detalhe("missing_official_id", str(exc))
        ) from exc
    except UfcOfficialOutcomeError as exc:
        # ANTES do pai, e **500**, não 502: 502 se lê como transitório, e repetir nunca conserta
        # um rótulo que o nosso mapa não tem -- o operador reencaminharia e concluiria, errado,
        # que a fonte está instável. A mensagem da exceção já nomeia a luta da fonte e os
        # rótulos; o prefixo liga isso ao evento que o humano clicou.
        raise HTTPException(
            status_code=500,
            detail=_detalhe("unmapped_outcome_label", f"Evento {event_id}: {exc}"),
        ) from exc
    except UfcOfficialContractError as exc:
        # Também ANTES do pai, e também 500: contrato mudado é lacuna no **nosso** código, que
        # só sai com mudança de código. A ordem é load-bearing -- o Python casa o primeiro
        # ``except`` compatível, então o pai na frente capturaria os três.
        raise HTTPException(
            status_code=500,
            detail=_detalhe("source_contract_changed", f"Evento {event_id}: {exc}"),
        ) from exc
    except UfcOfficialError as exc:  # inalcançável / fora do ar -- aqui 502 é verdade
        raise HTTPException(
            status_code=502,
            detail=_detalhe("official_source_unavailable", f"Evento {event_id}: {exc}"),
        ) from exc
    except CitoOutcomeError as exc:
        # FORA da escada acima, e a posição é livre: ``CitoOutcomeError`` desce direto de
        # ``Exception`` -- não de ``CitoError``, de propósito --, então nenhum dos quatro ramos
        # anteriores é compatível com ela. Fica por último para não embaralhar a leitura
        # subtipo-antes-do-pai, que ali **é** load-bearing.
        #
        # 500 pela razão do ``unmapped_outcome_label``: repetir não traduz conteúdo que
        # recusamos, e aqui ainda cobraria quota de novo. **Um** código para os três conteúdos
        # recusados (token fora do mapa, par de nomes duplicado no card, vencedor fora dos
        # cantos) porque a ação humana é a mesma nos três, e a mensagem já nomeia qual foi.
        # A resposta sai 500 **tendo escrito**: o service commitou a parte da autoridade antes
        # de deixar o erro subir (ver ``sync_event_outcomes``).
        raise HTTPException(
            status_code=500,
            detail=_detalhe("cito_outcome_rejected", f"Evento {event_id}: {exc}"),
        ) from exc
    return EventSyncReportOut(
        promoted=relatorio.promoted,
        without_outcome=relatorio.without_outcome,
        source_used=relatorio.source_used,
        quota_calls_spent=relatorio.quota_calls_spent,
    )


catalog_router = APIRouter(prefix="/catalog", tags=["catalog"])

# Contratos de erro do ``discover``. **Sem 409 e sem gate de quota** (D-05): a fonte oficial é
# gratuita, e aqui não há identificador faltando a resolver -- é este endpoint que o resolve.
_CATALOG_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    500: {"description": "A fonte oficial mudou de contrato (source_contract_changed)"},
    502: {"description": "Fonte oficial indisponível (official_source_unavailable)"},
}


def get_official_cache() -> OfficialEventCache:
    """Dependência: o cache em disco da varredura. Sobreposta nos testes por um ``tmp_path``."""
    return OfficialEventCache(_OFFICIAL_CACHE_DIR)


def get_official_client() -> UfcOfficialClient | None:
    """Dependência: o cliente da fonte oficial; ``None`` é o modo offline (só o cache).

    Anulável porque ``discover_official_catalog`` já trata ``None`` como "não busque nada" -- o
    mesmo modo que a CLI oferece por ``--fixture-dir``, e o que os testes usam para varrer um
    diretório de fixtures sem tocar a rede.
    """
    return UfcOfficialClient()


@catalog_router.post(
    "/discover", response_model=CatalogDiscoverReportOut, responses=_CATALOG_ERROR_RESPONSES
)
def discover_catalog_endpoint(
    session: Annotated[Session, Depends(get_session)],
    cache: Annotated[OfficialEventCache, Depends(get_official_cache)],
    client: Annotated[UfcOfficialClient | None, Depends(get_official_client)],
) -> CatalogDiscoverReportOut:
    """Varre o catálogo oficial e grava ``events.ufc_event_id`` nos eventos que a fonte corrobora.

    Operação de manutenção de **catálogo**, não de um evento: uma execução mapeia **todos** os
    pendentes da janela, não só o evento que o humano clicou. Custa dezenas de requisições
    sequenciais, sem paralelismo (decisão do M7, para não parecer abuso da origem), e **zero
    quota** -- a fonte oficial é gratuita e o gate da Cito não se aplica a ela (RF-09, D-05).

    É este endpoint que desbloqueia os eventos agendados sem identificador, para os quais o
    ``POST /events/{id}/sync`` responde 409 ``missing_official_id``.

    Desde 2026-12-10 é o **passo completo** da sincronização automática
    (``services.sync_official_catalog``): além de carimbar, cria os eventos que faltam, completa
    os cards e promove os resultados -- só com a fonte oficial, nunca a Cito. O mesmo passo roda
    sozinho ao subir a API e a cada 6 horas; este endpoint é o que a SPA chama para forçá-lo, e
    as execuções nunca se sobrepõem (``auto_sync.run_catalog_sync``).
    """
    hoje = database_today(session)
    try:
        relatorio = run_catalog_sync(
            lambda: sync_official_catalog(session, client=client, cache=cache, today=hoje)
        )
    except UfcOfficialContractError as exc:
        raise HTTPException(
            status_code=500, detail=_detalhe("source_contract_changed", str(exc))
        ) from exc
    except UfcOfficialError as exc:  # inalcançável / fora do ar -- aqui 502 é verdade
        raise HTTPException(
            status_code=502, detail=_detalhe("official_source_unavailable", str(exc))
        ) from exc
    return CatalogDiscoverReportOut(
        mapped=relatorio.mapped,
        still_unmapped=relatorio.still_unmapped,
        requests_spent=relatorio.requests_spent,
        events_created=relatorio.events_created,
        bouts_inserted=relatorio.bouts_inserted,
        bouts_promoted=relatorio.bouts_promoted,
        bouts_cancelled=relatorio.bouts_cancelled,
        events_failed=relatorio.events_failed,
        bouts_stats_filled=relatorio.bouts_stats_filled,
    )


@catalog_router.get("/sync-status", response_model=CatalogSyncStatusOut)
def catalog_sync_status_endpoint() -> CatalogSyncStatusOut:
    """Estado da sincronização automática: a SPA dispara o ``discover`` quando ela é antiga."""
    estado = sync_status()
    return CatalogSyncStatusOut(
        running=estado.running,
        last_started_at=estado.last_started_at,
        last_finished_at=estado.last_finished_at,
        last_error=estado.last_error,
        interval_hours=settings.auto_sync_interval_hours,
    )


def scheduled_catalog_sync() -> CatalogSyncReport:
    """Uma execução do agendador: sessão própria, cliente real, o mesmo cache do endpoint.

    A data corrente é a do **Postgres**, o mesmo relógio de ``_event_already_happened``.
    """
    with SessionLocal() as session:
        hoje = database_today(session)
        return sync_official_catalog(
            session,
            client=UfcOfficialClient(),
            cache=OfficialEventCache(_OFFICIAL_CACHE_DIR),
            today=hoje,
        )
