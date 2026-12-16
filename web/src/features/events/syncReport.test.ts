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
  EVENT_SYNC_REPORT_OFFICIAL_UNRESOLVED_FIXTURE,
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

  /*
    `promoted: 0` tem DOIS sentidos, e a frase não pode colapsá-los.

    Um é "não havia o que promover": com `without_outcome: 0` nenhuma luta ficou
    agendada, e `BoutStatus` só tem dois valores (`completed`/`scheduled`), então
    todas as lutas do evento estão realizadas. O outro é "havia, e não se
    conseguiu": `without_outcome > 0` conta exatamente as lutas que a promoção
    deixou agendadas.

    O que o payload sustenta é o número, não a causa: `without_outcome` **soma**
    "a fonte não tinha o desfecho" e "a luta não casou no card"
    (`apps/events/services.py:140`). Por isso a frase fala de STATUS ("segue
    agendada"), que é o que o número significa nos dois casos, e não atribui a
    pendência à fonte.
  */
  it("distingue os dois sentidos de zero promovidas pelo `without_outcome`", () => {
    const emDia = syncOutcomeSentence(EVENT_SYNC_REPORT_IDEMPOTENT_FIXTURE);
    const pendente = syncOutcomeSentence(
      EVENT_SYNC_REPORT_OFFICIAL_UNRESOLVED_FIXTURE,
    );

    expect(emDia).not.toBe(pendente);
    expect(emDia).toMatch(/já estavam realizadas/i);
    expect(pendente).toMatch(/1 luta segue agendada/i);
    // O defeito: "zero promovidas" virava "o evento já estava sincronizado"
    // mesmo com luta pendente. A inferência não se sustenta -- zero promovidas
    // é sobre ESTA execução, não sobre o estado do evento.
    expect(pendente).not.toMatch(/já estav|sincronizad|em dia/i);
  });

  it("declara as lutas que seguem agendadas, somadas à promoção", () => {
    const frase = syncOutcomeSentence(EVENT_SYNC_REPORT_CITO_FIXTURE);

    expect(frase).toMatch(/1 luta promovida a realizada/i);
    expect(frase).toMatch(/1 luta segue agendada/i);
    // A causa da pendência é a soma de dois diagnósticos que o número não
    // separa: afirmar "sem desfecho na fonte" escolhe um deles, e no evento 805
    // é o outro (a luta não casa no card, publicada sob nome de ringue).
    expect(frase).not.toMatch(/na fonte|não publicou/i);
  });

  it("pluraliza as lutas que seguem agendadas", () => {
    expect(
      syncOutcomeSentence({
        ...EVENT_SYNC_REPORT_CITO_FIXTURE,
        without_outcome: 2,
      }),
    ).toMatch(/2 lutas seguem agendadas/i);
  });
});

describe("syncCostSentence — o custo declarado", () => {
  /*
    `"ufc_official"` diz que a autoridade foi **acionada** -- havia luta
    agendada que ela tentaria resolver --, e NÃO que ela entregou desfecho. A
    definição publicada é explícita nisso
    (`apps/events/services.py:SOURCE_USED_DESCRIPTION`), e o caminho que a
    separa existe de verdade: luta agendada que a oficial não resolve, em evento
    sem `cito_slug`, cai em `_SEM_FALLBACK` e sai `"ufc_official"` com
    `promoted: 0`.

    Quem declara entrega é a frase do desfecho, que conta as lutas promovidas.
    Esta frase declara a FONTE acionada e o CUSTO -- nada além.
  */
  it("diz que a oficial foi acionada e quanto custou, sem afirmar entrega de desfecho", () => {
    const frase = syncCostSentence(EVENT_SYNC_REPORT_FIXTURE);

    expect(frase).toMatch(/fonte oficial/i);
    expect(frase).toMatch(/acionada/i);
    expect(frase).toMatch(/sem gastar quota/i);
    // Os verbos de entrega afirmam que o desfecho veio -- e o MESMO
    // `source_used` aparece em relatório que não promoveu nada.
    expect(frase).not.toMatch(/lid[oa]|leu|trouxe|obtid[oa]|entreg/i);
  });

  it("não muda de afirmação quando a oficial foi acionada e não resolveu nada", () => {
    // Mesmo `source_used`, relatório oposto: a frase do custo tem de valer nos
    // dois, porque o campo não fala de desfecho nenhum.
    expect(
      syncCostSentence(EVENT_SYNC_REPORT_OFFICIAL_UNRESOLVED_FIXTURE),
    ).toBe(syncCostSentence(EVENT_SYNC_REPORT_FIXTURE));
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

/*
  A JUNTA das duas frases, que é onde o defeito morava.

  O recibo (`EventSyncReportNotice`) renderiza as duas uma embaixo da outra, e
  cada metade parecia razoável sozinha: "nenhuma luta foi promovida: o evento já
  estava sincronizado" + "1 luta segue sem desfecho na fonte". Juntas, a primeira
  afirma o contrário da segunda -- e nenhum teste de frase isolada veria isso.

  É o terceiro defeito desta linhagem na SPEC 012: a tela afirmando ao humano,
  em português, algo que o dado não sustenta. Os dois anteriores eram uma palavra
  errada; este é uma INFERÊNCIA errada, e inferência só aparece na junta.
*/
describe("o recibo inteiro — as duas frases não podem se contradizer", () => {
  it("não diz que o evento está em dia no mesmo recibo em que declara luta pendente", () => {
    const relatorio = EVENT_SYNC_REPORT_OFFICIAL_UNRESOLVED_FIXTURE;
    const recibo = [
      syncOutcomeSentence(relatorio),
      syncCostSentence(relatorio),
    ].join(" ");

    expect(recibo).toMatch(/nenhuma luta foi promovida/i);
    expect(recibo).toMatch(/1 luta segue agendada/i);
    // Nenhuma das metades pode afirmar sincronia, nem entrega de desfecho:
    // havia luta agendada, a oficial foi acionada e ela segue agendada.
    expect(recibo).not.toMatch(/sincronizad|em dia|já estavam realizadas/i);
    expect(recibo).not.toMatch(/lid[oa]|leu|trouxe|obtid[oa]|entreg/i);
  });

  it("afirma sincronia só quando o próprio payload a sustenta", () => {
    // `promoted: 0` com `without_outcome: 0`: nada ficou agendado, então aqui a
    // afirmação de que não havia o que promover é fato, não inferência.
    const relatorio = EVENT_SYNC_REPORT_IDEMPOTENT_FIXTURE;
    const recibo = [
      syncOutcomeSentence(relatorio),
      syncCostSentence(relatorio),
    ].join(" ");

    expect(recibo).toMatch(/já estavam realizadas/i);
    expect(recibo).toMatch(/não havia luta agendada/i);
    expect(recibo).not.toMatch(/segue agendada|seguem agendadas/i);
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
