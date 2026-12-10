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
from datetime import date, timedelta
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutStatus
from apps.bouts.models import Bout, BoutFighter
from apps.events.models import Event
from ingestion.cito.client import CitoError, QuotaExceededError
from ingestion.cito.outcome_fallback import (
    CITO_CALLS_PER_EVENT,
    CitoEventOutcomes,
    CitoFallbackReport,
    CitoOutcomeError,
    promote_event_bouts_from_cito,
)
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.card_sync import insert_missing_bouts
from ingestion.ufc_official.client import UfcOfficialClient
from ingestion.ufc_official.discovery import (
    CatalogScan,
    discover_official_catalog,
    map_official_event_ids,
    select_window_events,
)
from ingestion.ufc_official.dto import (
    UfcOfficialContractError,
    UfcOfficialError,
    UfcOfficialEvent,
    UfcOfficialFightGranular,
    is_durable_event_payload,
    parse_event,
)
from ingestion.ufc_official.event_sync import create_missing_events
from ingestion.ufc_official.granular_sync import sync_event_granular
from ingestion.ufc_official.promotion import load_official_event, promote_event_bouts

logger = logging.getLogger(__name__)

# Relatório de "a reserva não foi acionada": evento sem ``cito_slug`` (DP-09). Constante porque
# o valor é o mesmo em todo callsite e um literal repetido divergiria.
_SEM_FALLBACK = CitoFallbackReport(
    promoted=(), without_outcome=(), unmatched=(), cito_consulted=False, quota_calls_spent=0
)

SourceUsed = Literal["ufc_official", "cito", "none"]
"""Os três valores de ``source_used``; o significado é ``SOURCE_USED_DESCRIPTION``.

Definido **aqui** e importado pelo schema: um ``Literal`` redigitado nos dois lugares divergiria
em silêncio (mesmo motivo de ``EventWhen`` viver em ``selectors``). A **definição em prosa**
seguiu pelo mesmo caminho e pela mesma razão -- ver a constante abaixo.
"""

SOURCE_USED_DESCRIPTION = """\
A fonte de **menor precedência acionada para resolver desfecho** nesta execução.

"Acionada" significa que havia luta agendada que ela tentaria resolver -- não que ela foi lida.
A autoridade (fonte oficial) é lida em **toda** execução, de graça e sem quota, para comparar o
card persistido com o dela; essa leitura, sozinha, não aciona fonte nenhuma.

- ``"ufc_official"``: a autoridade foi acionada, e a substituta não.
- ``"cito"``: a substituta de menor precedência foi acionada, porque a autoridade não tinha o
  desfecho de alguma luta. Vale **mesmo quando ela não gravou nada**: uma falha da Cito degrada
  para 200 (DP-07) e o campo segue ``"cito"``, porque o fato que importa a jusante (ADR 0008) é
  que este evento *precisou* de dado de menor precedência -- e porque a quota já estava paga.
- ``"none"``: nenhuma fonte foi acionada, porque o evento não tinha luta agendada. **Não**
  significa "nenhuma requisição aconteceu".

Este campo é sobre **precedência**, não sobre custo: o custo é ``quota_calls_spent``, ao lado."""
"""A definição **única** de ``source_used`` -- publicada no OpenAPI, nunca parafraseada.

Vive numa constante, e não num docstring, porque docstring não se publica: o ``description`` do
campo em ``EventSyncReportOut`` **é** este objeto. A redigitação é que permitiu a deriva da
ressalva nº 1 da 2ª rodada de revisão da SPEC 012 -- o schema dizia "menor precedência
consultada", o service dizia "forneceu dado gravado", e **nenhuma das duas** descrevia o
comportamento (a primeira falha no segundo clique, a segunda falha na degradação da DP-07).
Quem precisar do significado em outro lugar aponta para cá; guarda em
``test_contrato_publica_a_definicao_unica_de_source_used``.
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


class _UmaConsultaSo:
    """Memoiza o carregador da autoridade: dois passos, **uma** consulta.

    Completar o card e promover precisam do **mesmo** payload, e consultar duas vezes dobraria
    o custo de um clique -- e, pior, abriria a porta para os dois passos verem cards diferentes
    se a fonte publicar algo no meio. O carregador segue ``Callable`` para ``promote_event_bouts``
    manter o seu gate lazy inalterado (ele é testado isoladamente por ele).
    """

    def __init__(self, carregar: Callable[[], UfcOfficialEvent]) -> None:
        self._carregar = carregar
        self._payload: UfcOfficialEvent | None = None

    def __call__(self) -> UfcOfficialEvent:
        if self._payload is None:
            self._payload = self._carregar()
        return self._payload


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

    Ordem load-bearing: o gate do identificador (RF-02) vem **antes** de qualquer carregador ser
    resolvido -- é isso que mantém "zero chamadas a qualquer fonte" (CA-07) uma propriedade do
    código.

    Completar o card vem antes de promover (correção da SPEC 012)
    -------------------------------------------------------------
    A promoção **só promove linhas que existem; nunca insere**, e o acervo dos eventos recentes
    estava parcial -- o humano relatou o sintoma usando a feature: "o botão só traz o card
    principal". ``insert_missing_bouts`` roda primeiro, escreve as lutas que faltam como
    ``scheduled``, e a promoção as resolve no **mesmo** clique, sobre o **mesmo** payload.

    Isso **ajusta o RF-04**, e o ajuste é deliberado: a autoridade passa a ser consultada em todo
    clique, porque a pergunta "o card persistido está completo?" só se responde comparando com o
    card dela -- e não dá para gatear a inserção em "existe luta agendada", já que o evento 806
    tem **zero** agendadas e sete lutas faltando. O que o RF-04 protege de fato continua intacto:
    o segundo clique não escreve nada e **não gasta quota**, porque a Cito segue gateada por
    estado dentro de ``promote_event_bouts_from_cito`` e a oficial é gratuita, sem autenticação e
    servida do cache em disco quando o payload é durável.

    O ``commit`` é explícito porque ``mma_analytics.db.get_session`` nunca commita (a API v1
    nasceu somente-leitura). Sem ele, o endpoint responderia 200 com a sessão do request
    descartada no teardown e nada gravado. Nos testes a dependência de sessão é sobreposta pela
    sessão transacional da fixture, e este ``commit`` não encerra a transação externa do teste.

    Conteúdo recusado da Cito: commita, depois levanta (R-06 da revisão da SPEC 012)
    -------------------------------------------------------------------------------
    ``CitoOutcomeError`` segue **sem** ser degradada -- a DP-07 está certa, e transformá-la em
    200 viraria "sem desfecho" em silêncio --, mas o ``commit`` da parte da autoridade acontece
    antes de ela subir. As duas metades do princípio só pareciam em conflito: *não calar o erro*
    e *não jogar fora escrita correta* são compatíveis nesta ordem.

    É seguro, e a razão está no desenho do fallback, não na simetria: os **três** pontos que
    levantam ``CitoOutcomeError`` ficam na FASE 1 de ``promote_event_bouts_from_cito`` (traduzir
    e recusar), antes da única passagem de escrita. Quando a exceção chega aqui, a transação
    contém só ``insert_missing_bouts`` + ``promote_event_bouts`` -- exatamente o que uma
    sincronização bem-sucedida da autoridade teria gravado, nada meio-escrito.

    O cliente observa, então: **500** com ``{"code": "cito_outcome_rejected", ...}``, as lutas
    que a autoridade resolveu **completed** no banco, e as que a Cito resolveria ainda
    ``scheduled``. Responder erro tendo escrito é deliberado: a escrita é da autoridade e o erro
    é sobre a *outra* fonte. O segundo clique relê a autoridade de graça, não acha nada novo a
    promover e torna a levantar -- sem escrever de novo.
    """
    if event.ufc_event_id is None:
        raise MissingOfficialEventIdError(
            f"O evento {event.id} ({event.name!r}) não tem ufc_event_id; chame "
            "POST /api/v1/catalog/discover antes. Nenhuma fonte foi consultada."
        )
    ufc_event_id = int(event.ufc_event_id)

    carregador = _UmaConsultaSo(lambda: sources.load_official(ufc_event_id))
    insert_missing_bouts(session, event.id, carregador())
    oficial = promote_event_bouts(session, event.id, carregador)
    # As lutas que a autoridade não resolveu são exatamente as que a substituta tentaria, onde
    # os gates dela deixam (sem ``cito_slug``, ou evento que ainda não aconteceu, ela nem é
    # acionada -- ver ``_promote_from_cito``). É delas que a degradação (DP-07) presta contas
    # quando a Cito falha.
    remanescentes = oficial.without_outcome + oficial.unmatched
    try:
        reserva = _promote_from_cito(session, event, sources, remanescentes=remanescentes)
    except CitoOutcomeError as exc:
        # Levanta alto **e** preserva a escrita da autoridade: ver "Conteúdo recusado da Cito"
        # na docstring. O log vem ANTES do ``commit`` para que o diagnóstico exista mesmo se o
        # ``commit`` falhar, e declara o custo que o corpo de erro não tem onde declarar.
        logger.error(
            "Evento %d: a Cito publicou conteúdo que o fallback recusa traduzir (%s). As "
            "promoções da fonte oficial foram COMMITADAS antes de o erro subir -- trabalho "
            "correto da autoridade não se descarta por conteúdo torto da substituta --, e a "
            "resposta sai 500: repetir não conserta, e ainda custaria as %d chamada(s) de quota "
            "que esta tentativa já pagou.",
            event.id,
            exc,
            CITO_CALLS_PER_EVENT,
        )
        session.commit()
        raise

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

    ``CitoOutcomeError`` **não** é capturado aqui de propósito: token de método desconhecido é
    falha no **conteúdo** que a Cito afirmou, não na disponibilidade dela, e degradá-lo viraria
    "sem desfecho" em silêncio. Quem a vê passar é ``sync_event_outcomes``, que **commita a
    parte da autoridade e a deixa subir** (R-06) -- erro alto sem descartar escrita correta.

    Na degradação, ``quota_calls_spent`` reporta o **teto**, nunca zero: ``CallBudget.charge``
    cobra ANTES do fetch, então se o cliente foi alcançado a chamada já estava paga. Subdeclarar
    custo é o defeito oposto, e é por isso que ``GapAmbiguityError`` carrega a quota já gasta.

    E, pela mesma razão, a degradação devolve as lutas ``remanescentes`` em ``without_outcome``:
    elas seguem agendadas, e reportar zero subdeclararia o **problema** do mesmo jeito que
    reportar zero quota subdeclararia o **custo**.

    Evento sem ``cito_slug`` não tem fallback, e isso **não** é 409 (DP-09): o 409 é
    exclusivamente sobre ``ufc_event_id``. Aqui a reserva é pulada com aviso, e nenhuma chamada
    é disparada no escuro.

    Dois gates, a mesma tese: não pedir no escuro
    ---------------------------------------------
    O segundo é a data. Evento que **ainda não aconteceu** não tem desfecho a buscar em fonte
    nenhuma, e sem o gate ele era o pior caso do custo: a promoção resolve zero, **todas** as
    lutas chegam aqui como remanescentes, e cada clique pagaria uma chamada de quota por um dado
    que não existe. Os seis eventos por vir do acervo têm ``cito_slug``, então nada no dado os
    protegia -- só a tela, que hoje não oferece o botão para data futura.

    O gate é **estreito de propósito**: ele não recusa a sincronização, só a substituta paga.
    Sincronizar evento por vir é proveitoso -- a autoridade é lida de graça e
    ``insert_missing_bouts`` completa o card no mesmo clique --, e é exatamente o que o UFC 335
    (persistido com zero lutas) precisa. Guardar o endpoint inteiro jogaria isso fora.
    """
    if not _event_already_happened(session, event):
        logger.warning(
            "Evento %d (%r) é de %s e ainda não aconteceu; o fallback para a Cito foi pulado e "
            "as lutas seguem agendadas. Procurar desfecho de luta que não ocorreu gastaria uma "
            "chamada de quota por clique por um dado que não existe. O card, esse sim, foi "
            "comparado com o da fonte oficial e completado -- de graça.",
            event.id,
            event.name,
            event.date,
        )
        return _SEM_FALLBACK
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


def _event_already_happened(session: Session, event: Event) -> bool:
    """``True`` quando a data do evento já passou -- medida pelo relógio do **Postgres**.

    O relógio é o do banco (``func.current_date()``), nunca ``date.today()`` em Python: dois
    relógios na mesma comparação é defeito silencioso. O precedente é
    ``apps.events.selectors._upcoming_predicate``, e o que se reusa dele é o **relógio**, não a
    regra: aquele predicado deriva do ``status`` da luta, e é verdadeiro justamente quando há
    luta agendada -- isto é, em toda sincronização. Como gate daqui, desligaria o fallback
    sempre.

    A fronteira trata o **dia do próprio evento** como "ainda não aconteceu" (``<``, não ``<=``),
    e é a mesma de ``selectors.get_latest_completed_event`` e a da tela
    (``web/src/features/events/syncStatus.ts``) -- três lugares com uma régua só, em vez de uma
    quarta inventada aqui. Nenhuma régua acerta as duas pontas, porque o desfecho publica horas
    depois de o card começar; a escolha é a conservadora, pela assimetria dos dois erros. Gatear
    de menos gasta quota num desfecho que não existe, e quota gasta não volta. Gatear de mais
    atrasa a substituta por algumas horas num evento cujo card a autoridade já promove de graça,
    e o clique do dia seguinte resolve.

    A comparação acontece **no SQL** para que os dois lados nasçam do mesmo relógio e nenhum
    instante seja congelado em Python. Linha ausente devolve ``False`` -- "não aconteceu", o lado
    que não gasta --, embora o router já tenha carregado o evento antes de chegar aqui.
    """
    return bool(
        session.scalar(select(Event.date < func.current_date()).where(Event.id == event.id))
    )


def _source_used(*, official_consulted: bool, cito_consulted: bool) -> SourceUsed:
    """Deriva ``source_used`` (DP-04). O significado é ``SOURCE_USED_DESCRIPTION``, não daqui.

    O que esta função sabe é a **ordem**: a substituta ganha do que a autoridade fez, porque o
    valor declara a fonte de menor precedência acionada. O que "acionada" quer dizer está na
    constante, publicada no contrato -- redigitá-lo aqui foi o defeito, não a cura.

    Os dois sinalizadores já carregam a condição: ``official_consulted`` e ``cito_consulted``
    nascem ``False`` no gate de estado de cada fonte ("não havia o que promover") e ``True``
    quando havia luta agendada que ela tentaria resolver. Nenhum dos dois conta a leitura que
    ``insert_missing_bouts`` faz da autoridade em toda execução -- e é essa distinção que o
    ``Literal`` de um valor só por fonte não poderia expressar sozinho.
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
    relatorio, _scan = _discover(session, client=client, cache=cache)
    return relatorio


def _discover(
    session: Session, *, client: UfcOfficialClient | None, cache: OfficialEventCache
) -> tuple[CatalogDiscoverReport, CatalogScan]:
    """A varredura com o carimbo; devolve também o ``CatalogScan``, que a criação reusa."""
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
    return relatorio, scan


def _unmapped_window_event_ids(session: Session) -> set[int]:
    """Ids dos eventos da janela que seguem sem ``ufc_event_id``.

    Reusa ``select_window_events`` -- **guarda única** da janela da RF-03. Repetir aqui o
    predicado ``Event.date >= OFFICIAL_WINDOW_START`` criaria uma segunda guarda para a mesma
    regra, e o docstring daquela função registra por que duas guardas escondem qual delas de fato
    protege.
    """
    return {event.id for event in select_window_events(session) if event.ufc_event_id is None}


# Recorte para trás da sincronização automática. Medido em 2026-12-10 contra o catálogo em cache:
# a janela inteira (desde 2010) criaria nove eventos antigos indevidos -- cancelados da pandemia
# entre eles --, e 365 dias criam exatamente os dois Fight Nights que faltavam (1348 e 1352).
AUTO_SYNC_LOOKBACK = timedelta(days=365)

# Evento deste tanto para trás é revisitado mesmo sem luta agendada: é a janela em que a fonte
# ainda corrige card (troca de adversário publicada depois, luta acrescentada ao card).
_RECENT = timedelta(days=21)


@dataclass(frozen=True)
class CatalogSyncReport:
    """O que a sincronização automática MUDOU DE ESTADO -- e o que custou. **Zero quota.**"""

    mapped: int
    still_unmapped: int
    requests_spent: int
    events_created: int
    bouts_inserted: int
    bouts_promoted: int
    bouts_cancelled: int
    events_failed: int
    bouts_stats_filled: int = 0


def sync_official_catalog(
    session: Session,
    *,
    client: UfcOfficialClient | None,
    cache: OfficialEventCache,
    today: date,
    fetch_granular: Callable[[int], UfcOfficialFightGranular] | None = None,
) -> CatalogSyncReport:
    """Varre, carimba, cria o que falta, completa os cards e promove; **só a fonte oficial**.

    É o passo que roda sozinho (ao subir a API e a cada 6 horas) e o que o botão força. Junta o
    que antes eram quatro gestos manuais -- ``discover``, a CLI ``event_sync`` e um clique de
    sincronização por evento --, e por isso tem de ser seguro para rodar sem ninguém olhando:

    - **Nunca toca a Cito.** O gate humano de quota vale para toda execução que a toque; a reserva
      continua no clique de ``POST /events/{id}/sync``. Guarda estrutural em
      ``test_o_passo_automatico_nunca_toca_a_cito``.
    - **Commita por evento.** Uma falha da origem num evento é contada em ``events_failed`` e o
      passo segue; nada meio-escrito fica, porque o savepoint do evento é desfeito.
    - **Contrato mudado sobe.** ``UfcOfficialContractError`` é defeito nosso, não indisponibilidade:
      engoli-lo faria todo evento falhar em silêncio a cada 6 horas.

    Quais eventos são revisitados: os da janela com ``ufc_event_id``, do recorte de 365 dias em
    diante, que tenham luta agendada, card vazio, luta realizada sem estatística, ou data nos
    últimos 21 dias ou futura. Os demais estão resolvidos, e revisitá-los só leria o disco à toa.

    **As estatísticas vêm junto** (2026-12-10, "as lutas estão sem os stats"): depois da promoção,
    ``granular_sync.sync_event_granular`` preenche totais e round a round das lutas realizadas
    incompletas -- uma consulta gratuita por luta incompleta, nenhuma num rerun. ``fetch_granular``
    é injetável para teste; sem ele, usa o ``client``; sem os dois (modo offline), fica para a
    próxima execução com rede.
    """
    if fetch_granular is None and client is not None:
        fetch_granular = client.fetch_fight_granular
    descoberta, scan = _discover(session, client=client, cache=cache)
    criacao = create_missing_events(session, scan, today=today, since=today - AUTO_SYNC_LOOKBACK)
    session.commit()

    inseridas = promovidas = canceladas = falhas = com_stats = 0
    for evento in _events_to_sync(session, today=today):
        event_id, nome = evento.id, evento.name
        ufc_event_id = int(str(evento.ufc_event_id))
        try:
            # Savepoint por evento: a falha desfaz só este evento, nunca o que já foi commitado
            # nem a transação de quem chamou.
            with session.begin_nested():
                oficial = _load_official_for_sync(ufc_event_id, cache=cache, client=client)
                cartao = insert_missing_bouts(session, event_id, oficial)
                promocao = promote_event_bouts(session, event_id, _already_loaded(oficial))
                granular = (
                    sync_event_granular(session, event_id, oficial, fetch_granular)
                    if fetch_granular is not None
                    else None
                )
        except UfcOfficialContractError:
            raise
        except UfcOfficialError as exc:
            falhas += 1
            logger.warning(
                "Sincronização automática: evento %d (%r) pulado -- %s. Nada dele foi gravado; "
                "a próxima execução tenta de novo.",
                event_id,
                nome,
                exc,
            )
            continue
        session.commit()
        inseridas += len(cartao.inserted)
        canceladas += len(cartao.cancelled)
        promovidas += len(promocao.promoted)
        com_stats += 0 if granular is None else len(granular.bouts_filled)

    relatorio = CatalogSyncReport(
        mapped=descoberta.mapped,
        still_unmapped=descoberta.still_unmapped,
        requests_spent=descoberta.requests_spent,
        events_created=len(criacao.created),
        bouts_inserted=inseridas,
        bouts_promoted=promovidas,
        bouts_cancelled=canceladas,
        events_failed=falhas,
        bouts_stats_filled=com_stats,
    )
    logger.info("Sincronização automática do catálogo oficial: %s (zero quota).", relatorio)
    return relatorio


def database_today(session: Session) -> date:
    """A data corrente do **Postgres** -- o relógio único das comparações de data do app."""
    hoje = session.scalar(select(func.current_date()))
    if not isinstance(hoje, date):
        raise RuntimeError("O Postgres não devolveu a data corrente.")
    return hoje


def _already_loaded(oficial: UfcOfficialEvent) -> Callable[[], UfcOfficialEvent]:
    """O carregador de ``promote_event_bouts`` para um payload já em mãos."""
    return lambda: oficial


def _events_to_sync(session: Session, *, today: date) -> list[Event]:
    """Os eventos que a sincronização automática revisita (ver ``sync_official_catalog``)."""
    agendadas = (
        select(Bout.id)
        .where(Bout.event_id == Event.id, Bout.status == BoutStatus.SCHEDULED)
        .exists()
    )
    alguma = select(Bout.id).where(Bout.event_id == Event.id).exists()
    sem_stats = (
        select(Bout.id)
        .join(BoutFighter, BoutFighter.bout_id == Bout.id)
        .where(
            Bout.event_id == Event.id,
            Bout.status == BoutStatus.COMPLETED,
            BoutFighter.sig_strikes_landed.is_(None),
        )
        .exists()
    )
    statement = (
        select(Event)
        .where(
            Event.ufc_event_id.is_not(None),
            Event.date >= today - AUTO_SYNC_LOOKBACK,
            agendadas | ~alguma | sem_stats | (Event.date >= today - _RECENT),
        )
        .order_by(Event.date, Event.id)
    )
    return list(session.scalars(statement))


def _load_official_for_sync(
    ufc_event_id: int, *, cache: OfficialEventCache, client: UfcOfficialClient | None
) -> UfcOfficialEvent:
    """O payload do evento: da rede quando há cliente, do disco no modo offline."""
    if client is not None:
        return load_official_event(ufc_event_id, cache=cache, client=client)
    payload, _ = cache.get_or_fetch(
        ufc_event_id, lambda _alvo: None, is_durable=is_durable_event_payload
    )
    if payload is None:
        raise UfcOfficialError(f"O evento {ufc_event_id} não está no cache (modo offline).")
    return parse_event(payload, event_id=ufc_event_id)
