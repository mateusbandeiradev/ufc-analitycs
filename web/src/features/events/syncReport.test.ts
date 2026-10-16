import { readFileSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

import { ApiError } from "@/api/client";
import {
  freshnessAfterPromotion,
  syncCostSentence,
  syncErrorMessage,
  syncOutcomeSentence,
} from "@/features/events/syncReport";
import {
  EVENT_SYNC_REPORT_CITO_FIXTURE,
  EVENT_SYNC_REPORT_FIXTURE,
  EVENT_SYNC_REPORT_IDEMPOTENT_FIXTURE,
} from "@/mocks/eventSync";
import { FRESH_FEATURES, STALE_FEATURES } from "@/mocks/fighters";

/**
 * O contrato **publicado** pelo backend, do jeito que o cliente o recebe. O
 * caminho é montado com `join`, e não com `new URL(..., import.meta.url)`,
 * porque o Vite reescreve essa forma como URL de asset do servidor de
 * desenvolvimento -- o `readFileSync` receberia um `http://`.
 */
const CONTRATO_PUBLICADO = join(import.meta.dirname, "../../../openapi.json");

function isRegistro(valor: unknown): valor is Record<string, unknown> {
  return typeof valor === "object" && valor !== null;
}

/**
 * A descrição de `source_used` lida do contrato publicado — a definição única
 * que vive em `apps/events/services.py:SOURCE_USED_DESCRIPTION` e chega aqui
 * pelo OpenAPI. Lida do JSON, e não do `types.ts` gerado, porque é o JSON que
 * o backend publica; o `description` não sobrevive como valor em TypeScript.
 */
function sourceUsedDescriptionPublicada(): string {
  const contrato: unknown = JSON.parse(
    readFileSync(CONTRATO_PUBLICADO, "utf8"),
  );
  const caminho = [
    "components",
    "schemas",
    "EventSyncReportOut",
    "properties",
    "source_used",
    "description",
  ];

  let atual: unknown = contrato;
  for (const chave of caminho) {
    if (!isRegistro(atual)) {
      throw new Error(
        `O contrato publicado não tem o caminho ${caminho.join(".")}.`,
      );
    }
    atual = atual[chave];
  }

  if (typeof atual !== "string") {
    throw new Error(
      "O contrato publicado não declara a descrição de `source_used`.",
    );
  }
  return atual;
}

describe("syncErrorMessage — a mensagem pela regra de retry do status", () => {
  it("devolve nulo quando não houve erro", () => {
    expect(syncErrorMessage(null)).toBeNull();
  });

  it("diz que o catálogo oficial não reconheceu o evento no 409", () => {
    // O 409 só chega à tela quando PERSISTE depois do `discover`: o primeiro é
    // consumido como protocolo dentro da mutation.
    const mensagem = syncErrorMessage(new ApiError(409, "qualquer"));

    expect(mensagem).toMatch(/catálogo oficial/i);
    expect(mensagem).toMatch(/não reconhec/i);
  });

  it("diz que o evento saiu do acervo no 404", () => {
    expect(syncErrorMessage(new ApiError(404, "qualquer"))).toMatch(
      /não está mais no acervo/i,
    );
  });

  it("no 500 diz que precisa de correção no código", () => {
    expect(syncErrorMessage(new ApiError(500, "qualquer"))).toMatch(
      /correção no código/i,
    );
  });

  it("no 502 convida a tentar de novo", () => {
    expect(syncErrorMessage(new ApiError(502, "qualquer"))).toMatch(
      /tente de novo/i,
    );
  });

  /*
    O discriminante desta suíte. As duas frases não podem ser a mesma e só a do
    502 pode conter o convite: um "tente de novo" num 500 manda o usuário para
    um laço que nunca sai, porque nem `unmapped_outcome_label` nem
    `source_contract_changed` se resolvem repetindo — os dois pedem correção no
    código.
  */
  it("usa frases DIFERENTES no 500 e no 502, e só a do 502 convida a repetir", () => {
    const quinhentos = syncErrorMessage(new ApiError(500, "qualquer"));
    const quinhentosEDois = syncErrorMessage(new ApiError(502, "qualquer"));

    expect(quinhentos).not.toBe(quinhentosEDois);
    expect(quinhentos).not.toMatch(/tente de novo/i);
    expect(quinhentosEDois).toMatch(/tente de novo/i);
  });

  it("devolve frase neutra na falha de rede e em status desconhecido", () => {
    // `ApiError(0, ...)` é o `fetch` que não saiu; 418 é status que a tela não
    // conhece. Nos dois casos a frase é a mesma, e não inventa diagnóstico.
    expect(syncErrorMessage(new ApiError(0, "qualquer"))).toMatch(
      /não foi possível falar com a api/i,
    );
    expect(syncErrorMessage(new ApiError(418, "qualquer"))).toMatch(
      /não foi possível falar com a api/i,
    );
    expect(syncErrorMessage(new Error("erro cru"))).toMatch(
      /não foi possível falar com a api/i,
    );
  });
});

describe("syncOutcomeSentence — o que o clique fez", () => {
  it("usa o singular com uma luta promovida", () => {
    expect(syncOutcomeSentence(EVENT_SYNC_REPORT_FIXTURE)).toBe(
      "1 luta promovida a realizada.",
    );
  });

  it("usa o plural com mais de uma luta promovida", () => {
    expect(
      syncOutcomeSentence({ ...EVENT_SYNC_REPORT_FIXTURE, promoted: 3 }),
    ).toBe("3 lutas promovidas a realizadas.");
  });

  it("declara que nada mudou quando nenhuma luta foi promovida", () => {
    // Segundo clique: idempotência por estado. "Zero promovidas" não é falha, e
    // dizer "1 luta promovida" num rerun seria mentira sobre o banco.
    expect(syncOutcomeSentence(EVENT_SYNC_REPORT_IDEMPOTENT_FIXTURE)).toMatch(
      /nenhuma luta foi promovida/i,
    );
  });

  it("declara as lutas que a fonte não tinha, somadas à promoção", () => {
    const frase = syncOutcomeSentence(EVENT_SYNC_REPORT_CITO_FIXTURE);

    expect(frase).toMatch(/1 luta promovida a realizada/i);
    expect(frase).toMatch(/1 luta segue sem desfecho/i);
  });

  it("pluraliza as lutas sem desfecho", () => {
    expect(
      syncOutcomeSentence({
        ...EVENT_SYNC_REPORT_CITO_FIXTURE,
        without_outcome: 2,
      }),
    ).toMatch(/2 lutas seguem sem desfecho/i);
  });
});

describe("syncCostSentence — o custo declarado", () => {
  it("declara zero quota no caminho da fonte oficial", () => {
    const frase = syncCostSentence(EVENT_SYNC_REPORT_FIXTURE);

    expect(frase).toMatch(/fonte oficial/i);
    expect(frase).toMatch(/sem gastar quota/i);
  });

  it("nomeia a Cito e o número de chamadas no fallback", () => {
    // Gasto invisível é o que o gate de quota existe para impedir: a tela diz
    // qual fonte foi acionada e quanto custou.
    const frase = syncCostSentence(EVENT_SYNC_REPORT_CITO_FIXTURE);

    expect(frase).toMatch(/cito/i);
    expect(frase).toMatch(/1 chamada de quota/i);
  });

  it("pluraliza as chamadas de quota", () => {
    expect(
      syncCostSentence({
        ...EVENT_SYNC_REPORT_CITO_FIXTURE,
        quota_calls_spent: 2,
      }),
    ).toMatch(/2 chamadas de quota/i);
  });

  /*
    O discriminante deste bloco — e a razão de ele NÃO afirmar a frase.

    `source_used: "none"` diz que nenhuma fonte foi **acionada**; não diz que
    nenhuma requisição aconteceu. A autoridade é lida em TODA execução, de graça
    e sem quota, para comparar o card persistido com o dela, e essa leitura
    sozinha não aciona fonte nenhuma (definição única em
    `apps/events/services.py:SOURCE_USED_DESCRIPTION`, publicada como o
    `description` do campo).

    O relatório não tem campo que exponha essa leitura, então a tela não tem
    como afirmar nada sobre ela: "nenhuma fonte foi consultada" afirmava, em
    português, um fato que o payload não sustenta e que o humano não tinha como
    conferir. O que o payload sustenta é o que a frase pode dizer — não havia o
    que resolver, e a quota não foi gasta.

    Travar a frase literal foi o que permitiu a deriva: o teste afirmava a
    redação, e a redação podia estar errada sem que nada ficasse vermelho.
  */
  it("atribui o custo zero a não haver o que resolver, não a nenhuma consulta ter acontecido", () => {
    const frase = syncCostSentence(EVENT_SYNC_REPORT_IDEMPOTENT_FIXTURE);

    expect(frase).toMatch(/não havia luta agendada/i);
    expect(frase).toMatch(/quota/i);
    expect(frase).not.toMatch(/cito/i);
    // Os três verbos afirmam algo sobre a REQUISIÇÃO, e o relatório não diz
    // nada sobre requisição nenhuma. Qualquer um deles aqui é prosa que mente.
    expect(frase).not.toMatch(/consultad|requisi|buscad/i);
  });

  /*
    A única amarra executável entre a tela e a definição publicada.

    A concordância de duas prosas não é verificável por máquina — este teste não
    finge que é. Ele pina o que dá: o verbo do contrato ("acionada") é o verbo
    da tela, e a cláusula do contrato que torna "consultada" falso continua
    publicada. Se o backend reescrever a definição, isto fica vermelho e obriga
    a revisitar a frase DE PROPÓSITO, em vez de deixá-la derivar em silêncio
    como derivou em três lugares.

    O acoplamento é à prosa de uma cláusula, e isso é o limite assumido: a
    alternativa era não ter guarda alguma.
  */
  it("fala de acionamento com o verbo da definição publicada no contrato", () => {
    const definicao = sourceUsedDescriptionPublicada();

    expect(definicao).toMatch(/acionada/i);
    expect(definicao).toMatch(/nenhuma requisição aconteceu/i);
    expect(syncCostSentence(EVENT_SYNC_REPORT_IDEMPOTENT_FIXTURE)).toMatch(
      /acionada/i,
    );
  });
});

describe("freshnessAfterPromotion — a defasagem derivada", () => {
  it("eleva o granular em exatamente uma luta por promoção e acende o aviso", () => {
    /*
      A aritmética é a do servidor (`apps/features/selectors.py:85,102,109`):
      `n_bouts_current` é `COUNT(*) WHERE status='completed'`, e promover P lutas
      agendadas o eleva em exatamente P; `n_bouts_source` é carimbo da
      materialização e não se move. Medir de novo exigiria refetchar
      `GET /predict/event/{id}`, que ESCREVE em `bout_predictions`.
    */
    const depois = freshnessAfterPromotion(FRESH_FEATURES, 1);

    expect(depois).toEqual({
      materialized_at: FRESH_FEATURES.materialized_at,
      n_bouts_source: 2,
      n_bouts_current: 3,
      stale: true,
    });
  });

  it("não move o carimbo da materialização", () => {
    const depois = freshnessAfterPromotion(FRESH_FEATURES, 4);

    expect(depois.materialized_at).toBe(FRESH_FEATURES.materialized_at);
    expect(depois.n_bouts_source).toBe(FRESH_FEATURES.n_bouts_source);
    expect(depois.n_bouts_current).toBe(6);
  });

  it("devolve a entrada intacta quando nada foi promovido", () => {
    // Segundo clique idempotente: o COUNT não mudou, então nada é fabricado.
    expect(freshnessAfterPromotion(FRESH_FEATURES, 0)).toEqual(FRESH_FEATURES);
  });

  it("mantém defasado o cache que já estava defasado antes do clique", () => {
    expect(freshnessAfterPromotion(STALE_FEATURES, 0)).toEqual(STALE_FEATURES);
    expect(freshnessAfterPromotion(STALE_FEATURES, 1).stale).toBe(true);
  });
});
