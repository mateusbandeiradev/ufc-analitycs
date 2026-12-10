import { ApiError } from "@/api/client";
import type {
  CatalogDiscoverReportOut,
  CatalogSyncStatusOut,
} from "@/api/schema";

/*
  Leitura do relatório da varredura de catálogo: funções puras, sem DOM e sem
  server-state. A tela só as chama.

  O relatório tem três campos (`mapped`, `still_unmapped`, `requests_spent`) e
  cada frase daqui sai de um deles. Nada que o contrato não publique é afirmado —
  a varredura escreve **uma** coluna (`events.ufc_event_id`) e nenhum GET da SPA
  a expõe, então a tela não tem como mostrar o efeito dela a não ser contando o
  que o próprio relatório conta.
*/

/**
 * Mensagem do erro pela **regra de repetir** de cada status, nunca pela prosa do
 * corpo — que o `apiPost` descarta de propósito.
 *
 * O `discover` documenta **dois** status de erro e só dois (`openapi.json`:
 * `/catalog/discover`): 500 `source_contract_changed` e 502
 * `official_source_unavailable`. A frase do 500 não coincide com a do `sync`
 * porque a causa não é a mesma: lá o 500 também cobre desfecho que o código não
 * traduz; aqui a varredura não lê desfecho nenhum.
 */
export function discoverErrorMessage(error: Error | null): string | null {
  if (error === null) {
    return null;
  }

  const status = error instanceof ApiError ? error.status : null;
  switch (status) {
    case 500:
      return "A fonte oficial mudou de formato e o código não a reconhece. Repetir não resolve: isso pede correção no código.";
    case 502:
      return "A fonte oficial está indisponível agora. Tente de novo em instantes.";
    default:
      return "Não foi possível falar com a API.";
  }
}

/**
 * O que a varredura mudou de estado, no grão do evento.
 *
 * `mapped: 0` tem **dois** sentidos, e colapsá-los num só é o defeito que já
 * aconteceu na outra metade do recibo (commit `e834215`, `promoted === 0` lido
 * como "já estava sincronizado"). Quem os separa é `still_unmapped`:
 *
 * - `0` — nada ganhou identificador porque nada estava sem ele. A aritmética do
 *   servidor sustenta a inferência: `mapped` é `|pendentes antes − pendentes
 *   depois|` (`apps/events/services.py:370`), então `mapped === 0` com
 *   `still_unmapped === 0` só acontece se o conjunto de pendentes já era vazio.
 * - `> 0` — havia evento sem identificador e ele **segue** sem. Concluir
 *   "catálogo em dia" aqui afirmaria o contrário do número ao lado.
 *
 * A frase não qualifica o conjunto ("do acervo", "dos próximos"): `still_unmapped`
 * conta os pendentes da **janela** da fonte oficial, e esse recorte não é
 * publicado no contrato. Contar sem nomear o conjunto é o que o relatório
 * sustenta.
 */
export function discoverMappedSentence(
  report: CatalogDiscoverReportOut,
): string {
  const pendentes =
    report.still_unmapped === 1
      ? "1 evento segue sem ele"
      : `${String(report.still_unmapped)} eventos seguem sem ele`;

  if (report.mapped === 0) {
    return report.still_unmapped === 0
      ? "Nenhum evento ganhou o identificador do catálogo oficial: todos os da varredura já tinham o seu."
      : `Nenhum evento ganhou o identificador do catálogo oficial: ${pendentes}.`;
  }

  const ganho =
    report.mapped === 1
      ? "1 evento ganhou o identificador do catálogo oficial."
      : `${String(report.mapped)} eventos ganharam o identificador do catálogo oficial.`;

  return report.still_unmapped === 0 ? ganho : `${ganho} ${pendentes}.`;
}

/**
 * O custo do clique, declarado. A varredura é gratuita em **quota** e caríssima
 * em **tempo** — dezenas de requisições sequenciais —, e as duas coisas são
 * fatos distintos: dizer só "sem gastar quota" esconderia o custo que o usuário
 * de fato sente.
 *
 * `requests_spent: 0` é o modo offline do servidor (`client=None`), em que nada
 * é requisitado. A frase declara o número e a quota, e **não** diz "nada foi
 * consultado": a varredura lê o catálogo em disco nesse caminho, e essa
 * distinção não está no contrato.
 */
export function discoverCostSentence(report: CatalogDiscoverReportOut): string {
  if (report.requests_spent === 0) {
    return "Nenhuma requisição à fonte oficial, e nenhuma quota gasta.";
  }
  return report.requests_spent === 1
    ? "1 requisição à fonte oficial, sem gastar quota."
    : `${String(report.requests_spent)} requisições à fonte oficial, sem gastar quota.`;
}

function plural(n: number, singular: string, plural: string): string {
  return `${String(n)} ${n === 1 ? singular : plural}`;
}

/**
 * O que o passo **escreveu**: eventos criados e lutas alteradas. Desde
 * 2026-12-10 o `discover` é o passo completo da sincronização automática (só a
 * fonte oficial), e cada número daqui é um campo do contrato — nenhum é
 * inferido.
 *
 * `events_failed > 0` é dito com a consequência: o evento ficou como estava e a
 * próxima execução (sozinha, a cada 6 horas) tenta de novo.
 */
export function discoverSyncSentence(report: CatalogDiscoverReportOut): string {
  const lutas: string[] = [];
  if (report.bouts_inserted > 0) {
    lutas.push(
      plural(
        report.bouts_inserted,
        "luta acrescentada aos cards",
        "lutas acrescentadas aos cards",
      ),
    );
  }
  if (report.bouts_promoted > 0) {
    lutas.push(
      plural(
        report.bouts_promoted,
        "promovida a realizada",
        "promovidas a realizadas",
      ),
    );
  }
  if (report.bouts_cancelled > 0) {
    lutas.push(
      plural(
        report.bouts_cancelled,
        "cancelada por não ter acontecido no evento",
        "canceladas por não terem acontecido no evento",
      ),
    );
  }

  const partes: string[] = [];
  if (report.events_created > 0) {
    partes.push(
      `${plural(report.events_created, "evento criado", "eventos criados")}.`,
    );
  }
  if (lutas.length > 0) {
    const ultima = lutas.pop() ?? "";
    const lista = lutas.length > 0 ? `${lutas.join(", ")} e ${ultima}` : ultima;
    partes.push(`${lista}.`);
  }
  if (report.bouts_stats_filled > 0) {
    partes.push(
      `${plural(report.bouts_stats_filled, "luta recebeu estatísticas", "lutas receberam estatísticas")}.`,
    );
  }
  if (partes.length === 0) {
    partes.push("Nenhum evento criado e nenhuma luta alterada.");
  }
  if (report.events_failed > 0) {
    partes.push(
      `${plural(report.events_failed, "evento não pôde ser lido", "eventos não puderam ser lidos")} da fonte oficial; a próxima sincronização tenta de novo.`,
    );
  }
  return partes.join(" ");
}

/**
 * A SPA dispara a sincronização sozinha quando a última é **antiga** — a outra
 * metade da decisão de 2026-12-10 (a API já roda o passo ao subir e a cada
 * `interval_hours`). Antiga é: nenhuma neste processo da API, ou mais velha que
 * o intervalo. Nunca dispara com uma em curso: a API serializa, e a segunda
 * ficaria só esperando a primeira terminar.
 */
export function isCatalogSyncStale(
  status: CatalogSyncStatusOut,
  now: Date,
): boolean {
  if (status.running) {
    return false;
  }
  if (status.last_finished_at === null) {
    return true;
  }
  const idadeMs = now.getTime() - new Date(status.last_finished_at).getTime();
  return idadeMs > status.interval_hours * 3600 * 1000;
}
