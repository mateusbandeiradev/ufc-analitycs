import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { createElement, type ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import { ApiError } from "@/api/client";
import type { EventSyncReportOut } from "@/api/schema";
import { useEventSync } from "@/features/events/useEventSync";
import {
  CATALOG_DISCOVER_REPORT_FIXTURE,
  EVENT_SYNC_REPORT_FIXTURE,
} from "@/mocks/eventSync";
import { server } from "@/mocks/server";
import { queryKeys } from "@/queryKeys";

const EVENT_ID = 801;

/** Client e wrapper do teste. `defaults` permite provar `retry: false`. */
function setup(defaults?: {
  mutations?: { retry: number; retryDelay: number };
}): {
  queryClient: QueryClient;
  wrapper: ({ children }: { children: ReactNode }) => ReactNode;
} {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      ...(defaults?.mutations ? { mutations: defaults.mutations } : {}),
    },
  });
  function wrapper({ children }: { children: ReactNode }) {
    return createElement(
      QueryClientProvider,
      { client: queryClient },
      children,
    );
  }
  return { queryClient, wrapper };
}

/**
 * Registra a **ordem** das chamadas aos dois endpoints, não só a contagem:
 * `discover` depois do `sync` é protocolo; antes dele seria o encadeamento que a
 * decisão de desenho rejeita (cada endpoint com um propósito só).
 */
function espionarOrdem(options: {
  syncStatus?: (chamada: number) => number;
}): string[] {
  const ordem: string[] = [];
  server.use(
    http.post("*/api/v1/events/:id/sync", () => {
      ordem.push("sync");
      const chamada = ordem.filter((p) => p === "sync").length;
      const status = options.syncStatus?.(chamada) ?? 200;
      if (status !== 200) {
        /*
          Corpo de prosa ARBITRÁRIA com `code` ERRADO. É o discriminante da
          decisão: uma implementação que parseasse o corpo para reconhecer
          `missing_official_id` não chamaria o `discover` com este payload.
        */
        return HttpResponse.json(
          { detail: { code: "coisa_qualquer", message: "texto arbitrário" } },
          { status },
        );
      }
      return HttpResponse.json(EVENT_SYNC_REPORT_FIXTURE);
    }),
    http.post("*/api/v1/catalog/discover", () => {
      ordem.push("discover");
      return HttpResponse.json(CATALOG_DISCOVER_REPORT_FIXTURE);
    }),
  );
  return ordem;
}

describe("useEventSync — o caminho sem 409", () => {
  it("chama o sync uma vez e NÃO chama o discover", async () => {
    const ordem = espionarOrdem({});
    const onSynced = vi.fn<(report: EventSyncReportOut) => void>();
    const { wrapper } = setup();

    const { result } = renderHook(() => useEventSync(EVENT_ID, onSynced), {
      wrapper,
    });
    act(() => {
      result.current.start();
    });

    await waitFor(() => {
      expect(onSynced).toHaveBeenCalledTimes(1);
    });
    // A contagem zero do `discover` não é vácuo: o mesmo teste prova que o
    // `sync` disparou e concluiu.
    expect(ordem).toEqual(["sync"]);
    expect(onSynced).toHaveBeenCalledWith(EVENT_SYNC_REPORT_FIXTURE);
    expect(result.current.error).toBeNull();
  });

  it("volta à fase ociosa ao terminar", async () => {
    espionarOrdem({});
    const { wrapper } = setup();

    const { result } = renderHook(() => useEventSync(EVENT_ID, vi.fn()), {
      wrapper,
    });
    expect(result.current.phase).toBe("idle");

    act(() => {
      result.current.start();
    });
    await waitFor(() => {
      expect(result.current.isPending).toBe(false);
    });
    expect(result.current.phase).toBe("idle");
  });
});

describe("useEventSync — o 409 como protocolo", () => {
  it("chama o discover e repete o sync, nessa ordem, decidindo pelo STATUS", async () => {
    const ordem = espionarOrdem({
      syncStatus: (chamada) => (chamada === 1 ? 409 : 200),
    });
    const onSynced = vi.fn<(report: EventSyncReportOut) => void>();
    const { wrapper } = setup();

    const { result } = renderHook(() => useEventSync(EVENT_ID, onSynced), {
      wrapper,
    });
    act(() => {
      result.current.start();
    });

    await waitFor(() => {
      expect(onSynced).toHaveBeenCalledTimes(1);
    });
    expect(ordem).toEqual(["sync", "discover", "sync"]);
    expect(result.current.error).toBeNull();
  });

  it("não entra em laço quando o 409 persiste depois do discover", async () => {
    // Discriminante contra o laço: o `discover` é chamado UMA vez, não N. Um
    // 409 que sobrevive ao mapeamento é erro, não convite a repetir.
    const ordem = espionarOrdem({ syncStatus: () => 409 });
    const onSynced = vi.fn<(report: EventSyncReportOut) => void>();
    const { wrapper } = setup();

    const { result } = renderHook(() => useEventSync(EVENT_ID, onSynced), {
      wrapper,
    });
    act(() => {
      result.current.start();
    });

    await waitFor(() => {
      expect(result.current.error).not.toBeNull();
    });
    expect(ordem).toEqual(["sync", "discover", "sync"]);
    expect(ordem.filter((p) => p === "discover")).toHaveLength(1);
    expect(result.current.error).toBeInstanceOf(ApiError);
    expect(result.current.error).toMatchObject({ status: 409 });
    expect(onSynced).not.toHaveBeenCalled();
  });
});

describe("useEventSync — a guarda contra trabalho duplicado", () => {
  it("não repete a requisição no erro, mesmo com o client pedindo três retries", async () => {
    /*
      Discriminante real: o core do TanStack faz `retry: this.options.retry ?? 0`,
      então com o client PADRÃO a asserção passaria com e sem o `retry: false` do
      hook. Só um client cujo default manda repetir três vezes prova que a opção
      existe — e ela importa porque, no caminho do fallback, um soluço de rede
      duplicaria gasto de quota da Cito.
    */
    const ordem = espionarOrdem({ syncStatus: () => 502 });
    const { wrapper } = setup({ mutations: { retry: 3, retryDelay: 0 } });

    const { result } = renderHook(() => useEventSync(EVENT_ID, vi.fn()), {
      wrapper,
    });
    act(() => {
      result.current.start();
    });

    await waitFor(() => {
      expect(result.current.error).not.toBeNull();
    });
    expect(ordem).toEqual(["sync"]);
    expect(result.current.error).toMatchObject({ status: 502 });
  });
});

/**
 * O 500 que o backend devolve **tendo escrito**: a fonte oficial promoveu o que
 * resolveu, a Cito publicou conteúdo que o fallback recusa traduzir, e o service
 * commita a parte da autoridade antes de deixar o erro subir
 * (`apps/events/services.py:185-201`, `apps/events/api.py:376-385`).
 *
 * O corpo é o real, com o `code` legível por máquina ao lado da prosa: um erro
 * genérico não distinguiria este caso — justamente o único em que o banco mudou
 * e a resposta foi de falha.
 */
function servirCitoOutcomeRejected(): () => number {
  let chamadas = 0;
  server.use(
    http.post("*/api/v1/events/:id/sync", () => {
      chamadas += 1;
      return HttpResponse.json(
        {
          detail: {
            code: "cito_outcome_rejected",
            message: `Evento ${String(EVENT_ID)}: token de método fora do mapa`,
          },
        },
        { status: 500 },
      );
    }),
  );
  return () => chamadas;
}

describe("useEventSync — a invalidação no caminho que escreveu", () => {
  it("invalida as listas e o detalhe depois do 500, e segue poupando a previsão", async () => {
    /*
      O caminho de sucesso já invalidava; o defeito era só aqui. Neste 500 o
      banco mudou — lutas que a autoridade resolveu ficaram `completed` e as
      inseridas ficaram `scheduled` —, então uma tela que não refetcha mostra
      estado velho ao lado da mensagem de erro correta, divergindo do próprio
      contrato (o `description` do 500 declara que as promoções ficam gravadas).

      O `exact: true` tem de continuar valendo AQUI: invalidar o detalhe por
      prefixo alcançaria ["event", id, "prediction"] e refetcharia
      `GET /predict/event/{id}`, que ESCREVE em `bout_predictions`. Consertar a
      mudez abrindo essa torneira seria inverter o defeito, não fechá-lo.
    */
    const chamadas = servirCitoOutcomeRejected();
    const onSynced = vi.fn<(report: EventSyncReportOut) => void>();
    const { queryClient, wrapper } = setup();

    const listaProximos = queryKeys.events({
      when: "upcoming",
      limit: 10,
      offset: 0,
    });
    const listaRealizados = queryKeys.events({
      when: "past",
      limit: 10,
      offset: 0,
    });
    queryClient.setQueryData(listaProximos, { items: [], total: 0 });
    queryClient.setQueryData(listaRealizados, { items: [], total: 0 });
    queryClient.setQueryData(queryKeys.latestEvent(), { id: 42 });
    queryClient.setQueryData(queryKeys.event(EVENT_ID), { id: EVENT_ID });
    queryClient.setQueryData(queryKeys.eventPrediction(EVENT_ID), {
      event_id: EVENT_ID,
    });

    const { result } = renderHook(() => useEventSync(EVENT_ID, onSynced), {
      wrapper,
    });
    act(() => {
      result.current.start();
    });

    await waitFor(() => {
      expect(result.current.error).not.toBeNull();
    });
    expect(result.current.error).toMatchObject({ status: 500 });

    await waitFor(() => {
      expect(
        queryClient.getQueryState(queryKeys.event(EVENT_ID))?.isInvalidated,
      ).toBe(true);
    });
    // As três sob ["events"]: as duas seções da lista e o último evento da Home.
    expect(queryClient.getQueryState(listaProximos)?.isInvalidated).toBe(true);
    expect(queryClient.getQueryState(listaRealizados)?.isInvalidated).toBe(
      true,
    );
    expect(
      queryClient.getQueryState(queryKeys.latestEvent())?.isInvalidated,
    ).toBe(true);
    expect(
      queryClient.getQueryState(queryKeys.eventPrediction(EVENT_ID))
        ?.isInvalidated,
    ).toBe(false);

    // O recibo NÃO é içado: no erro não existe relatório, e inventar um seria
    // afirmar números que o servidor não devolveu.
    expect(onSynced).not.toHaveBeenCalled();
    // A contagem não é vácuo: o `sync` disparou uma vez e falhou de fato.
    expect(chamadas()).toBe(1);
  });
});

describe("useEventSync — a invalidação cirúrgica", () => {
  it("invalida as listas e o detalhe, e NÃO a previsão do evento", async () => {
    espionarOrdem({});
    const { queryClient, wrapper } = setup();

    // Cache populado como a navegação real o deixaria: as duas seções da lista,
    // o último evento da Home, o detalhe e a previsão do card.
    const listaProximos = queryKeys.events({
      when: "upcoming",
      limit: 10,
      offset: 0,
    });
    const listaRealizados = queryKeys.events({
      when: "past",
      limit: 10,
      offset: 0,
    });
    queryClient.setQueryData(listaProximos, { items: [], total: 0 });
    queryClient.setQueryData(listaRealizados, { items: [], total: 0 });
    queryClient.setQueryData(queryKeys.latestEvent(), { id: 42 });
    queryClient.setQueryData(queryKeys.event(EVENT_ID), { id: EVENT_ID });
    queryClient.setQueryData(queryKeys.eventPrediction(EVENT_ID), {
      event_id: EVENT_ID,
    });

    const { result } = renderHook(() => useEventSync(EVENT_ID, vi.fn()), {
      wrapper,
    });
    act(() => {
      result.current.start();
    });

    await waitFor(() => {
      expect(
        queryClient.getQueryState(queryKeys.event(EVENT_ID))?.isInvalidated,
      ).toBe(true);
    });
    // Promover luta muda a partição past/upcoming E qual é o último realizado.
    expect(queryClient.getQueryState(listaProximos)?.isInvalidated).toBe(true);
    expect(queryClient.getQueryState(listaRealizados)?.isInvalidated).toBe(
      true,
    );
    expect(
      queryClient.getQueryState(queryKeys.latestEvent())?.isInvalidated,
    ).toBe(true);

    /*
      A chave da previsão é ["event", id, "prediction"], prefixo-FILHO de
      ["event", id]: invalidar o detalhe sem `exact: true` alcançaria a previsão
      e refetcharia `GET /predict/event/{id}` — um GET que ESCREVE em
      `bout_predictions` com `source="api"`, justamente sobre as lutas que
      acabaram de virar realizadas.
    */
    expect(
      queryClient.getQueryState(queryKeys.eventPrediction(EVENT_ID))
        ?.isInvalidated,
    ).toBe(false);
  });
});
