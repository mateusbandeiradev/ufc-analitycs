import { ApiError } from "@/api/client";
import type { EventSyncReportOut, FeaturesFreshnessOut } from "@/api/schema";

/*
  Leitura do relatório de sincronização: funções puras, sem DOM e sem
  server-state. A tela só as chama.
*/

/**
 * Mensagem do erro pela **regra de retry** de cada status, nunca pela prosa do
 * corpo — que o `apiPost` descarta de propósito, deixando a tela fisicamente
 * incapaz de parseá-la (é o mesmo princípio que rejeitou o 422 genérico: código
 * legível por máquina, nunca texto).
 *
 * As frases de 500 e 502 nunca coincidem, porque a ação humana é oposta: um
 * "tente de novo" no 500 manda o usuário para um laço que não sai: nem
 * `unmapped_outcome_label`, nem `source_contract_changed`, nem
 * `cito_outcome_rejected` se resolvem repetindo. Os três dividem **uma** frase
 * porque a ação é a mesma — distinguir exigiria ler o corpo.
 *
 * O **409 que chega aqui** só pode ser o segundo: o primeiro é consumido como
 * protocolo dentro da mutation, que chama o `discover` e repete o `sync`.
 */
export function syncErrorMessage(error: Error | null): string | null {
  if (error === null) {
    return null;
  }

  const status = error instanceof ApiError ? error.status : null;
  switch (status) {
    case 409:
      return "O catálogo oficial não reconheceu este evento. O mapeamento rodou e ele segue sem identificador na fonte, então a sincronização não tem de onde ler o resultado.";
    case 404:
      return "Este evento não está mais no acervo.";
    case 500:
      return "A fonte publicou um desfecho que o código não traduz, ou mudou de formato. Repetir não resolve: isso pede correção no código.";
    case 502:
      return "A fonte oficial está indisponível agora. Tente de novo em instantes.";
    default:
      return "Não foi possível falar com a API.";
  }
}

/**
 * O que o clique fez, no grão da luta.
 *
 * `promoted: 0` tem **dois** sentidos, e colapsá-los num só era o defeito: ele
 * diz que nada foi promovido **nesta execução**, não que o evento esteja em dia.
 * Quem distingue é `without_outcome`:
 *
 * - `0` — nenhuma luta ficou agendada. Como `BoutStatus` só tem `completed` e
 *   `scheduled` (`apps/bouts/enums.py`), isso é "todas já estavam realizadas":
 *   não havia o que promover.
 * - `> 0` — havia luta agendada e ela **segue** agendada. Dizer "já estava
 *   sincronizado" aqui afirma o contrário do número ao lado, na mesma tela.
 *
 * A frase fala de **status**, não de causa: `without_outcome` soma dois
 * diagnósticos que a promoção mantém separados — luta casada sem desfecho
 * publicado e luta ausente do card da fonte (`apps/events/services.py:140`) —, e
 * o número não diz qual dos dois. "Sem desfecho na fonte" escolhia um deles, e
 * no evento 805 é justamente o outro: a luta agendada está publicada sob nome de
 * ringue e não casa no card. O que vale nos dois casos é que ela segue agendada.
 */
export function syncOutcomeSentence(report: EventSyncReportOut): string {
  const pendentes =
    report.without_outcome === 1
      ? "1 luta segue agendada"
      : `${String(report.without_outcome)} lutas seguem agendadas`;

  if (report.promoted === 0) {
    return report.without_outcome === 0
      ? "Nenhuma luta foi promovida: todas as lutas deste evento já estavam realizadas."
      : `Nenhuma luta foi promovida: ${pendentes}.`;
  }

  const promocao =
    report.promoted === 1
      ? "1 luta promovida a realizada."
      : `${String(report.promoted)} lutas promovidas a realizadas.`;

  return report.without_outcome === 0 ? promocao : `${promocao} ${pendentes}.`;
}

/**
 * O custo do clique, declarado. Gasto invisível é o que o gate de quota existe
 * para impedir, então a frase nomeia a fonte **e** o número de chamadas.
 *
 * O significado de `source_used` **não** é redigitado aqui: a definição única
 * vive em `apps/events/services.py:SOURCE_USED_DESCRIPTION` e chega publicada
 * como o `description` do campo (visível no `src/api/types.ts` gerado). Foi
 * parafraseá-la em cada camada que deixou três lugares dizendo coisas
 * diferentes, e **duas delas falsas**, sobre o mesmo campo.
 *
 * O que esta função precisa saber é só o que cada valor autoriza a tela a
 * afirmar, e os três valores falam de **acionamento**, nunca de entrega:
 *
 * - `"ufc_official"` autoriza "a autoridade foi acionada" — e **não** "o
 *   desfecho foi lido dela". O caminho que separa as duas coisas existe de
 *   verdade: luta agendada que a oficial não resolve, em evento sem `cito_slug`,
 *   cai em `_SEM_FALLBACK` (DP-09) e sai `"ufc_official"` com `promoted: 0`.
 *   Quem declara entrega é `syncOutcomeSentence`, que conta as promovidas.
 * - `"none"` autoriza "não havia o que resolver" — e **não** autoriza "nada foi
 *   consultado", porque a autoridade é lida em toda execução, de graça, sem que
 *   isso acione fonte alguma.
 */
export function syncCostSentence(report: EventSyncReportOut): string {
  switch (report.source_used) {
    case "ufc_official":
      return "A fonte oficial da UFC foi acionada, sem gastar quota.";
    case "cito":
      return report.quota_calls_spent === 1
        ? "A Cito foi acionada: 1 chamada de quota gasta."
        : `A Cito foi acionada: ${String(report.quota_calls_spent)} chamadas de quota gastas.`;
    case "none":
      return "Nenhuma fonte foi acionada: não havia luta agendada para resolver, e o clique não gastou quota.";
  }
}

/**
 * Defasagem que a promoção **acabou** de causar. Derivada, não medida: medir de
 * novo exigiria refetchar `GET /predict/event/{id}`, que **escreve** em
 * `bout_predictions` com `source="api"` — exatamente a requisição que o portão
 * por `status` da luta existe para não disparar num evento realizado.
 *
 * A aritmética é a do servidor (`apps/features/selectors.py:85,102,109`):
 * `n_bouts_current` é `COUNT(*) WHERE status='completed'`, e promover P lutas
 * `scheduled` o eleva em exatamente P; `n_bouts_source` é carimbo da
 * materialização e não se move; `stale` é `n_bouts_current != n_bouts_source`.
 *
 * Com `promoted === 0` o resultado é a entrada **intacta** — cache já defasado
 * antes continua avisando, e nada é fabricado.
 */
export function freshnessAfterPromotion(
  before: FeaturesFreshnessOut,
  promoted: number,
): FeaturesFreshnessOut {
  const nBoutsCurrent = before.n_bouts_current + promoted;
  return {
    materialized_at: before.materialized_at,
    n_bouts_source: before.n_bouts_source,
    n_bouts_current: nBoutsCurrent,
    stale: nBoutsCurrent !== before.n_bouts_source,
  };
}
