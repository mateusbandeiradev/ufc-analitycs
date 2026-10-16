import { ApiError } from "@/api/client";
import type { CatalogDiscoverReportOut } from "@/api/schema";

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
