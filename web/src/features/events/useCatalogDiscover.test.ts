import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { createElement, type ReactNode } from "react";
import { describe, expect, it } from "vitest";

import { ApiError } from "@/api/client";
import { useCatalogDiscover } from "@/features/events/useCatalogDiscover";
import { CATALOG_DISCOVER_REPORT_FIXTURE } from "@/mocks/eventSync";
import { server } from "@/mocks/server";
import { queryKeys } from "@/queryKeys";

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

/** Conta as varreduras e serve o status pedido em cada uma. */
function espionarVarredura(status = 200): () => number {
  let chamadas = 0;
  server.use(
    http.post("*/api/v1/catalog/discover", () => {
      chamadas += 1;
      if (status !== 200) {
        return HttpResponse.json({ detail: "prosa" }, { status });
      }
      return HttpResponse.json(CATALOG_DISCOVER_REPORT_FIXTURE);
    }),
  );
  return () => chamadas;
}

describe("useCatalogDiscover — a varredura e seu relatório", () => {
  it("começa parado, sem relatório e sem erro", () => {
    espionarVarredura();
    const { wrapper } = setup();

    const { result } = renderHook(() => useCatalogDiscover(), { wrapper });

    expect(result.current.isPending).toBe(false);
    expect(result.current.report).toBeNull();
    expect(result.current.error).toBeNull();
  });

  it("dispara UMA varredura e entrega o relatório do catálogo", async () => {
    const chamadas = espionarVarredura();
    const { wrapper } = setup();

    const { result } = renderHook(() => useCatalogDiscover(), { wrapper });
    act(() => {
      result.current.start();
    });

    await waitFor(() => {
      expect(result.current.report).not.toBeNull();
    });
    expect(result.current.report).toEqual(CATALOG_DISCOVER_REPORT_FIXTURE);
    expect(chamadas()).toBe(1);
    expect(result.current.error).toBeNull();
  });

  it("preserva o status do erro para a tela escolher a frase", async () => {
    espionarVarredura(502);
    const { wrapper } = setup();

    const { result } = renderHook(() => useCatalogDiscover(), { wrapper });
    act(() => {
      result.current.start();
    });

    await waitFor(() => {
      expect(result.current.error).not.toBeNull();
    });
    expect(result.current.error).toBeInstanceOf(ApiError);
    expect(result.current.error).toMatchObject({ status: 502 });
    expect(result.current.report).toBeNull();
  });
});

describe("useCatalogDiscover — a guarda contra trabalho duplicado", () => {
  it("não repete a varredura no erro, mesmo com o client pedindo três retries", async () => {
    /*
      Discriminante real: o core do TanStack faz `retry: this.options.retry ?? 0`,
      então com o client PADRÃO a asserção passaria com e sem o `retry: false` do
      hook. Só um client cujo default manda repetir três vezes prova que a opção
      existe — e ela importa porque cada varredura são dezenas de requisições
      sequenciais à fonte oficial.
    */
    const chamadas = espionarVarredura(502);
    const { wrapper } = setup({ mutations: { retry: 3, retryDelay: 0 } });

    const { result } = renderHook(() => useCatalogDiscover(), { wrapper });
    act(() => {
      result.current.start();
    });

    await waitFor(() => {
      expect(result.current.error).not.toBeNull();
    });
    expect(chamadas()).toBe(1);
  });
});

describe("useCatalogDiscover — o que a varredura NÃO invalida", () => {
  it("deixa as listas de evento intactas, porque nada que elas mostram muda", async () => {
    /*
      A varredura escreve **uma** coluna, `events.ufc_event_id`
      (`ingestion/ufc_official/discovery.py:362`), e nenhum GET da SPA a expõe:
      `EventOut` e `EventDetailOut` publicam `id`, `name`, `date`, `location` e
      `source`, e mais nada. Invalidar aqui refetcharia as duas listas e o último
      evento da Home para devolver byte por byte o mesmo conteúdo.

      É o oposto do `sync`, que promove luta e muda a partição past/upcoming — lá
      a invalidação é obrigatória, e no `onSettled`. A diferença está no que cada
      endpoint escreve, não em preferência de estilo.
    */
    const chamadas = espionarVarredura();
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

    const { result } = renderHook(() => useCatalogDiscover(), { wrapper });
    act(() => {
      result.current.start();
    });

    await waitFor(() => {
      expect(result.current.report).not.toBeNull();
    });

    // A contagem não é vácuo: a varredura rodou de fato e concluiu.
    expect(chamadas()).toBe(1);
    expect(queryClient.getQueryState(listaProximos)?.isInvalidated).toBe(false);
    expect(queryClient.getQueryState(listaRealizados)?.isInvalidated).toBe(
      false,
    );
    expect(
      queryClient.getQueryState(queryKeys.latestEvent())?.isInvalidated,
    ).toBe(false);
  });
});
