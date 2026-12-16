import { describe, expect, it } from "vitest";

import type { BoutDetailOut, BoutFighterStatsOut } from "@/api/schema";
import {
  formatAttempts,
  formatDuration,
  formatStat,
  resolveResult,
} from "@/features/bouts/format";
import { DASH } from "@/lib/format";
import { NULL_STRIKE_SPLITS } from "@/mocks/strikeSplits";

/*
  Funções puras de apresentação da luta. A duração (tempo de encerramento e tempo
  de controle) é segundo inteiro no contrato (decisão de schema); a formatação
  mm:ss é apresentação, feita aqui no cliente.
*/

function stats(
  overrides: Partial<BoutFighterStatsOut> = {},
): BoutFighterStatsOut {
  return {
    fighter_id: 1,
    name: "Jon Jones",
    corner: "red",
    knockdowns: 0,
    sig_strikes_landed: 45,
    sig_strikes_attempted: 80,
    takedowns_landed: 2,
    takedowns_attempted: 5,
    submission_attempts: 1,
    control_time_seconds: 315,
    ...NULL_STRIKE_SPLITS,
    source: "kaggle",
    ...overrides,
  };
}

function bout(overrides: Partial<BoutDetailOut> = {}): BoutDetailOut {
  return {
    id: 1,
    event: {
      id: 10,
      name: "UFC 300",
      date: "2024-04-13",
      location: "Las Vegas, USA",
      source: "kaggle",
    },
    winner_id: 1,
    method: "decision",
    round: 3,
    ending_time_seconds: 300,
    weight_class: "Light Heavyweight",
    status: "completed",
    card_section: "Main Card",
    title_bout: false,
    scheduled_rounds: 3,
    referee: "Herb Dean",
    rounds: [],
    source: "kaggle",
    fighters: [
      stats({ fighter_id: 1, name: "Jon Jones", corner: "red" }),
      stats({ fighter_id: 2, name: "Daniel Cormier", corner: "blue" }),
    ],
    ...overrides,
  };
}

describe("formatDuration", () => {
  it("formata segundos como mm:ss", () => {
    expect(formatDuration(315)).toBe("5:15");
  });

  it("preenche o segundo com zero à esquerda", () => {
    expect(formatDuration(65)).toBe("1:05");
  });

  it("formata zero como 0:00", () => {
    expect(formatDuration(0)).toBe("0:00");
  });

  it("retorna traço quando a duração é nula", () => {
    expect(formatDuration(null)).toBe(DASH);
  });
});

describe("formatStat", () => {
  it("mostra o número quando presente (inclusive zero)", () => {
    expect(formatStat(0)).toBe("0");
    expect(formatStat(3)).toBe("3");
  });

  it("retorna traço quando o valor é nulo", () => {
    expect(formatStat(null)).toBe(DASH);
  });
});

describe("formatAttempts", () => {
  it("combina acertados e tentados como 'x de y'", () => {
    expect(formatAttempts(45, 80)).toBe("45 de 80");
  });

  it("usa traço no campo nulo, preservando o outro", () => {
    expect(formatAttempts(null, 80)).toBe(`${DASH} de 80`);
    expect(formatAttempts(2, null)).toBe(`2 de ${DASH}`);
  });

  it("retorna um único traço quando ambos são nulos", () => {
    expect(formatAttempts(null, null)).toBe(DASH);
  });
});

describe("resolveResult", () => {
  it("resolve o vencedor pelo nome cruzando winner_id com o canto", () => {
    expect(resolveResult(bout({ winner_id: 2 }))).toEqual({
      kind: "winner",
      name: "Daniel Cormier",
    });
  });

  it("classifica como empate quando winner_id é nulo e o método não é no contest", () => {
    expect(
      resolveResult(bout({ winner_id: null, method: "decision" })),
    ).toEqual({ kind: "draw" });
  });

  it("classifica como agendada pelo `status`, e não como empate", () => {
    /*
      A luta agendada chega sem `winner_id` e sem `method`. Sem esta guarda ela
      cairia no ramo do empate — a tela afirmaria um desfecho que não existe.
      Quem decide é o `status` (RF-31 / D-14): o modo da página nunca vem da data
      nem da ausência de método.
    */
    expect(
      resolveResult(
        bout({ status: "scheduled", winner_id: null, method: null }),
      ),
    ).toEqual({ kind: "scheduled" });
  });

  it("classifica como cancelada pelo `status`, e não como empate", () => {
    /*
      Troca de adversário: a luta antiga nunca aconteceu e chega sem
      `winner_id` e sem `method`, exatamente como o empate de método
      desconhecido. Só o `status` as separa.
    */
    expect(
      resolveResult(
        bout({ status: "cancelled", winner_id: null, method: null }),
      ),
    ).toEqual({ kind: "cancelled" });
  });

  it("não rotula 'agendada' a luta realizada de método desconhecido", () => {
    /*
      `method === null` é PROXY de luta agendada: coincide com a realidade do
      banco hoje, mas o contrato admite luta realizada sem método conhecido, e o
      proxy a rotularia "Agendada" — afirmação errada sobre uma luta que
      aconteceu.
    */
    const resultado = resolveResult(
      bout({ status: "completed", method: null, winner_id: 2 }),
    );

    expect(resultado).toEqual({ kind: "winner", name: "Daniel Cormier" });
  });

  it("classifica como empate a realizada sem método e sem vencedor", () => {
    // Realizada, sem método e sem vencedor: o empate mora na nulabilidade do
    // vencedor, e é o que resta quando o desfecho existe mas o método não veio.
    expect(
      resolveResult(
        bout({ status: "completed", method: null, winner_id: null }),
      ),
    ).toEqual({ kind: "draw" });
  });

  it("classifica como sem resultado quando o método é no contest", () => {
    expect(
      resolveResult(bout({ winner_id: null, method: "no_contest" })),
    ).toEqual({ kind: "no_contest" });
  });
});
