import { describe, expect, it } from "vitest";

import { ApiError } from "@/api/client";
import type { CatalogDiscoverReportOut } from "@/api/schema";
import {
  discoverCostSentence,
  discoverErrorMessage,
  discoverMappedSentence,
} from "@/features/events/discoverReport";

function relatorio(
  campos: Partial<CatalogDiscoverReportOut>,
): CatalogDiscoverReportOut {
  return { mapped: 0, still_unmapped: 0, requests_spent: 0, ...campos };
}

describe("discoverMappedSentence — o que a varredura mudou de estado", () => {
  it("conta os eventos que ganharam o identificador e os que seguem sem ele", () => {
    const frase = discoverMappedSentence(
      relatorio({ mapped: 3, still_unmapped: 8 }),
    );

    expect(frase).toContain("3 eventos ganharam");
    expect(frase).toContain("8 eventos seguem sem");
  });

  it("não deixa pendência subentendida quando a varredura mapeou tudo", () => {
    const frase = discoverMappedSentence(
      relatorio({ mapped: 2, still_unmapped: 0 }),
    );

    expect(frase).toContain("2 eventos ganharam");
    expect(frase).not.toMatch(/seguem? sem/i);
  });

  it("concorda no singular nos dois números", () => {
    expect(discoverMappedSentence(relatorio({ mapped: 1 }))).toContain(
      "1 evento ganhou",
    );
    expect(
      discoverMappedSentence(relatorio({ mapped: 1, still_unmapped: 1 })),
    ).toContain("1 evento segue sem");
  });

  it("com zero mapeado e pendência remanescente, NÃO conclui que o catálogo está em dia", () => {
    /*
      O defeito do commit `e834215`, na outra metade do recibo: `promoted === 0`
      lido como "já estava sincronizado". Aqui `mapped === 0` tem os mesmos dois
      sentidos, e quem os separa é `still_unmapped` — com pendência > 0 havia o
      que mapear e ele SEGUE sem identificador. Dizer "em dia" afirmaria o
      contrário do número ao lado, na mesma tela.
    */
    const frase = discoverMappedSentence(
      relatorio({ mapped: 0, still_unmapped: 3 }),
    );

    expect(frase).toContain("Nenhum evento ganhou");
    expect(frase).toContain("3 eventos seguem sem");
    expect(frase).not.toMatch(/em dia|sincronizado|já tinham/i);
  });

  it("com zero mapeado e zero pendente, diz que não havia o que mapear", () => {
    /*
      Sustentado pela aritmética do servidor: `mapped` é `|pendentes antes -
      pendentes depois|`, então `mapped === 0` com `still_unmapped === 0` implica
      que o conjunto de pendentes já era vazio ANTES da varredura.
    */
    const frase = discoverMappedSentence(
      relatorio({ mapped: 0, still_unmapped: 0 }),
    );

    expect(frase).toContain("Nenhum evento ganhou");
    expect(frase).toContain("já tinham o seu");
  });
});

describe("discoverCostSentence — o custo declarado", () => {
  it("nomeia o número de requisições e que nenhuma gasta quota", () => {
    const frase = discoverCostSentence(relatorio({ requests_spent: 41 }));

    expect(frase).toContain("41 requisições");
    expect(frase).toMatch(/sem gastar quota/i);
  });

  it("concorda no singular", () => {
    expect(discoverCostSentence(relatorio({ requests_spent: 1 }))).toContain(
      "1 requisição",
    );
  });

  it("com zero requisição não afirma que nada foi consultado", () => {
    /*
      `requests_spent: 0` é o modo offline do servidor (`client=None`), em que a
      varredura lê o catálogo já em disco. O contrato publica o NÚMERO, não essa
      distinção — então a frase declara o número e a quota, e nada além.
    */
    const frase = discoverCostSentence(relatorio({ requests_spent: 0 }));

    expect(frase).toMatch(/nenhuma requisição/i);
    expect(frase).toMatch(/quota/i);
    expect(frase).not.toMatch(/nada foi consultado|nenhuma fonte/i);
  });
});

describe("discoverErrorMessage — a frase pela regra de repetir", () => {
  it("devolve nulo sem erro", () => {
    expect(discoverErrorMessage(null)).toBeNull();
  });

  it("no 500 não convida a repetir", () => {
    // `source_contract_changed` é o único 500 do `discover` (o endpoint não
    // traduz desfecho): repetir a varredura devolve o mesmo formato.
    const frase = discoverErrorMessage(new ApiError(500, "x"));

    expect(frase).toMatch(/correção no código/i);
    expect(frase).not.toMatch(/tente de novo/i);
  });

  it("no 502 convida a tentar de novo, porque a indisponibilidade passa", () => {
    expect(discoverErrorMessage(new ApiError(502, "x"))).toMatch(
      /tente de novo/i,
    );
  });

  it("no erro sem status conhecido fica na frase neutra, sem inventar diagnóstico", () => {
    expect(discoverErrorMessage(new Error("boom"))).toMatch(
      /não foi possível falar com a api/i,
    );
    expect(discoverErrorMessage(new ApiError(0, "x"))).toMatch(
      /não foi possível falar com a api/i,
    );
  });
});
