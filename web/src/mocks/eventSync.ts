import type {
  CatalogSyncStatusOut,
  CatalogDiscoverReportOut,
  EventSyncReportOut,
} from "@/api/schema";

/*
  Fixtures dos relatórios dos dois endpoints de escrita (`POST /events/{id}/sync`
  e `POST /catalog/discover`), espelhando `EventSyncReportOut` e
  `CatalogDiscoverReportOut` do contrato.

  As três variantes do relatório de sincronização existem porque a tela diz
  coisas diferentes em cada uma, e a diferença é de FATO, não de redação: o
  caminho da autoridade não gasta quota, o da Cito gasta e precisa declarar
  quanto, e o segundo clique não promove nada (idempotência por estado).
*/

/**
 * Caminho da autoridade: uma luta promovida, desfecho vindo da fonte oficial e
 * **zero** quota gasta. É o relatório do clique comum.
 */
export const EVENT_SYNC_REPORT_FIXTURE: EventSyncReportOut = {
  promoted: 1,
  without_outcome: 0,
  source_used: "ufc_official",
  quota_calls_spent: 0,
};

/**
 * Caminho do fallback: a oficial não tinha o desfecho de uma das lutas e a Cito
 * foi acionada, com **uma** chamada de quota. Gasto invisível é o que o gate
 * existe para impedir, então a tela nomeia a fonte e o número.
 */
export const EVENT_SYNC_REPORT_CITO_FIXTURE: EventSyncReportOut = {
  promoted: 1,
  without_outcome: 1,
  source_used: "cito",
  quota_calls_spent: 1,
};

/**
 * Caminho do fallback que **fecha** o card: a oficial não tinha o desfecho, a
 * Cito tinha, e nada ficou sem desfecho. É a forma do relatório que faz a linha
 * migrar para "Realizados" (a partição deriva do `status` da luta) **gastando**
 * uma chamada de quota — o par de fatos que o recibo tem de sobreviver para
 * declarar, mesmo quando a seção esvazia.
 */
export const EVENT_SYNC_REPORT_CITO_COMPLETO_FIXTURE: EventSyncReportOut = {
  promoted: 1,
  without_outcome: 0,
  source_used: "cito",
  quota_calls_spent: 1,
};

/**
 * A oficial **acionada** e nada resolvido — a forma que o evento 805 exibe de
 * verdade: onze lutas realizadas e uma agendada que a fonte oficial publica sob
 * nome de ringue, num evento **sem** `cito_slug`. A luta não casa no card dela,
 * a substituta não é acionada (DP-09), e o relatório sai com `promoted: 0`,
 * `without_outcome: 1` e `source_used: "ufc_official"`.
 *
 * É a fixture que separa os dois sentidos de `promoted: 0`: aqui havia luta
 * agendada e ela **não** foi resolvida, então nenhuma metade do recibo pode
 * dizer que o evento está em dia. E é a prova de que `"ufc_official"` significa
 * **acionada**, não "desfecho lido": este relatório não traz desfecho algum.
 */
export const EVENT_SYNC_REPORT_OFFICIAL_UNRESOLVED_FIXTURE: EventSyncReportOut =
  {
    promoted: 0,
    without_outcome: 1,
    source_used: "ufc_official",
    quota_calls_spent: 0,
  };

/**
 * **Segundo** clique num evento parcialmente sincronizado: a luta que sobrou
 * segue agendada, então o backend consulta as fontes de novo — e gasta quota de
 * novo — mas não promove nada, porque a fonte ainda não publicou o desfecho.
 *
 * `promoted: 0` aqui é honesto sobre o banco, e é exatamente o número que faria
 * uma derivação sem memória reproduzir a linha de base e apagar o aviso de
 * defasagem que o primeiro clique acendeu.
 */
export const EVENT_SYNC_REPORT_PARTIAL_RERUN_FIXTURE: EventSyncReportOut = {
  promoted: 0,
  without_outcome: 1,
  source_used: "cito",
  quota_calls_spent: 1,
};

/**
 * Segundo clique no mesmo evento: sem luta `scheduled` não há o que promover,
 * então nenhuma fonte é **acionada** e nenhuma quota é gasta. Idempotência por
 * estado, não por flag.
 *
 * `source_used: "none"` **não** quer dizer que nada foi requisitado: a
 * autoridade é lida neste clique também, de graça, para comparar o card
 * persistido com o dela (ver o `description` de `source_used` no contrato). A
 * fixture não tem como mostrar essa leitura, e a tela não tem como afirmá-la.
 */
export const EVENT_SYNC_REPORT_IDEMPOTENT_FIXTURE: EventSyncReportOut = {
  promoted: 0,
  without_outcome: 0,
  source_used: "none",
  quota_calls_spent: 0,
};

/** Varredura de catálogo: mapeou três dos onze pendentes, sem gastar quota. */
export const CATALOG_DISCOVER_REPORT_FIXTURE: CatalogDiscoverReportOut = {
  mapped: 3,
  still_unmapped: 8,
  requests_spent: 41,
  events_created: 2,
  bouts_inserted: 26,
  bouts_promoted: 24,
  bouts_cancelled: 2,
  events_failed: 0,
  bouts_stats_filled: 24,
};

/**
 * Varredura que **não mapeou nada** e deixou pendência: é a forma do acervo real
 * do humano, com três eventos por vir sem identificador na fonte (810, 812 e
 * 813). `mapped: 0` aqui **não** autoriza "catálogo em dia" — havia o que mapear
 * e segue havendo. É a fixture que separa os dois sentidos do contador zero, o
 * mesmo defeito que o commit `e834215` consertou na outra metade do recibo.
 */
export const CATALOG_DISCOVER_REPORT_NO_GAIN_FIXTURE: CatalogDiscoverReportOut =
  {
    mapped: 0,
    still_unmapped: 3,
    requests_spent: 41,
    events_created: 0,
    bouts_inserted: 0,
    bouts_promoted: 0,
    bouts_cancelled: 0,
    events_failed: 0,
    bouts_stats_filled: 0,
  };

/**
 * Varredura em catálogo já completo: nada ganhou identificador porque nada
 * estava sem ele. É o **outro** sentido do zero, e o único em que a tela pode
 * dizer que não havia o que mapear — `mapped` é a diferença entre os pendentes
 * de antes e os de depois, então zero mapeado com zero pendente implica conjunto
 * vazio desde o início.
 */
export const CATALOG_DISCOVER_REPORT_NOTHING_PENDING_FIXTURE: CatalogDiscoverReportOut =
  {
    mapped: 0,
    still_unmapped: 0,
    requests_spent: 12,
    events_created: 0,
    bouts_inserted: 0,
    bouts_promoted: 0,
    bouts_cancelled: 0,
    events_failed: 0,
    bouts_stats_filled: 0,
  };

/**
 * Estado da sincronização automática **recente**: o padrão dos handlers, para
 * que nenhum teste dispare a varredura sem pedir. Quem exercita o disparo
 * automático sobrescreve com `catalogSyncStatusFinishedAt(null)` ou uma data
 * antiga.
 */
export function catalogSyncStatusFinishedAt(
  lastFinishedAt: string | null,
  running = false,
): CatalogSyncStatusOut {
  return {
    running,
    last_started_at: lastFinishedAt,
    last_finished_at: lastFinishedAt,
    last_error: null,
    interval_hours: 6,
  };
}
