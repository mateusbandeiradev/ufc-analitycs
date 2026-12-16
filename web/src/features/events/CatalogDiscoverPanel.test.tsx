import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";

import { CatalogDiscoverPanel } from "@/features/events/CatalogDiscoverPanel";
import {
  CATALOG_DISCOVER_REPORT_FIXTURE,
  CATALOG_DISCOVER_REPORT_NO_GAIN_FIXTURE,
  CATALOG_DISCOVER_REPORT_NOTHING_PENDING_FIXTURE,
  catalogSyncStatusFinishedAt,
} from "@/mocks/eventSync";
import { server } from "@/mocks/server";
import { renderWithProviders } from "@/test/renderWithProviders";

/** Renderiza o painel e devolve o `user` e o botão da varredura. */
async function renderPanel(): Promise<{
  user: ReturnType<typeof userEvent.setup>;
  botao: HTMLElement;
}> {
  const user = userEvent.setup();
  renderWithProviders(<CatalogDiscoverPanel />);
  const botao = await screen.findByRole("button", {
    name: /sincronizar catálogo/i,
  });
  return { user, botao };
}

describe("CatalogDiscoverPanel — a ação antes do clique", () => {
  it("diz o que o passo faz: eventos, cards e resultados, só pela fonte oficial", async () => {
    await renderPanel();

    const descricao = screen.getByText(/cria os eventos que faltam/i);
    expect(descricao).toHaveTextContent(/fonte oficial/i);
    expect(descricao).toHaveTextContent(/quota/i);
  });

  it("diz que o passo também roda sozinho", async () => {
    await renderPanel();

    expect(screen.getByText(/a cada 6 horas/i)).toBeInTheDocument();
  });
});

describe("CatalogDiscoverPanel — o disparo automático", () => {
  function contarVarreduras(): () => number {
    let chamadas = 0;
    server.use(
      http.post("*/api/v1/catalog/discover", () => {
        chamadas += 1;
        return HttpResponse.json(CATALOG_DISCOVER_REPORT_FIXTURE);
      }),
    );
    return () => chamadas;
  }

  it("dispara sozinho quando a última sincronização é antiga", async () => {
    const chamadas = contarVarreduras();
    server.use(
      http.get("*/api/v1/catalog/sync-status", () =>
        HttpResponse.json(
          catalogSyncStatusFinishedAt(
            new Date(Date.now() - 7 * 3600 * 1000).toISOString(),
          ),
        ),
      ),
    );

    renderWithProviders(<CatalogDiscoverPanel />);

    expect(await screen.findByText(/2 eventos criados/i)).toBeInTheDocument();
    expect(chamadas()).toBe(1);
  });

  it("não dispara quando a última sincronização é recente", async () => {
    const chamadas = contarVarreduras();

    renderWithProviders(<CatalogDiscoverPanel />);

    expect(
      await screen.findByText(/última sincronização/i),
    ).toBeInTheDocument();
    expect(chamadas()).toBe(0);
  });
});

describe("CatalogDiscoverPanel — o estado em voo", () => {
  it("anuncia a fase e desabilita o botão enquanto a varredura corre", async () => {
    let liberar!: () => void;
    const preso = new Promise<void>((r) => {
      liberar = r;
    });
    server.use(
      http.post("*/api/v1/catalog/discover", async () => {
        await preso;
        return HttpResponse.json(CATALOG_DISCOVER_REPORT_FIXTURE);
      }),
    );

    const { user, botao } = await renderPanel();
    await user.click(botao);

    // Um minuto de silêncio é indistinguível de travamento, e a varredura são
    // dezenas de requisições sequenciais.
    const fase = await screen.findByText(/sincronizando o catálogo/i);
    expect(fase).toBeInTheDocument();
    expect(botao).toBeDisabled();

    liberar();
    expect(
      await screen.findByText(/3 eventos ganharam o identificador/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/sincronizando o catálogo/i),
    ).not.toBeInTheDocument();
  });

  it("dois cliques disparam UMA varredura", async () => {
    /*
      Dezenas de requisições em paralelo é desperdício visível. A asserção de
      `toBeDisabled()` ANTES do segundo clique é o discriminante: prender a
      resposta é o que impede o teste de passar com a guarda ausente — com a
      resposta imediata o botão reabriria entre os cliques.
    */
    let liberar!: () => void;
    const preso = new Promise<void>((r) => {
      liberar = r;
    });
    let chamadas = 0;
    server.use(
      http.post("*/api/v1/catalog/discover", async () => {
        chamadas += 1;
        await preso;
        return HttpResponse.json(CATALOG_DISCOVER_REPORT_FIXTURE);
      }),
    );

    const { user, botao } = await renderPanel();
    await user.click(botao);

    expect(botao).toBeDisabled();
    await user.click(botao);
    expect(chamadas).toBe(1);

    liberar();
    expect(
      await screen.findByText(/3 eventos ganharam o identificador/i),
    ).toBeInTheDocument();
    expect(chamadas).toBe(1);
  });
});

describe("CatalogDiscoverPanel — o recibo do que mudou de estado", () => {
  it("conta os mapeados, os pendentes e o custo em requisições", async () => {
    const { user, botao } = await renderPanel();
    await user.click(botao);

    const recibo = await screen.findByText(
      /3 eventos ganharam o identificador/i,
    );
    expect(recibo).toHaveTextContent(/8 eventos seguem sem ele/i);
    expect(
      screen.getByText(/41 requisições à fonte oficial/i),
    ).toHaveTextContent(/sem gastar quota/i);
  });

  it("com zero mapeado e pendência remanescente, não declara catálogo em dia", async () => {
    server.use(
      http.post("*/api/v1/catalog/discover", () =>
        HttpResponse.json(CATALOG_DISCOVER_REPORT_NO_GAIN_FIXTURE),
      ),
    );

    const { user, botao } = await renderPanel();
    await user.click(botao);

    expect(
      await screen.findByText(/nenhum evento ganhou o identificador/i),
    ).toHaveTextContent(/3 eventos seguem sem ele/i);
    expect(screen.queryByText(/em dia/i)).not.toBeInTheDocument();
  });

  it("com zero mapeado e zero pendente, diz que não havia o que mapear", async () => {
    server.use(
      http.post("*/api/v1/catalog/discover", () =>
        HttpResponse.json(CATALOG_DISCOVER_REPORT_NOTHING_PENDING_FIXTURE),
      ),
    );

    const { user, botao } = await renderPanel();
    await user.click(botao);

    expect(await screen.findByText(/já tinham o seu/i)).toBeInTheDocument();
  });
});

describe("CatalogDiscoverPanel — o erro por status", () => {
  it("no 500 não convida a repetir, e a ação segue na tela", async () => {
    server.use(
      http.post("*/api/v1/catalog/discover", () =>
        HttpResponse.json(
          { detail: { code: "source_contract_changed", message: "x" } },
          { status: 500 },
        ),
      ),
    );

    const { user, botao } = await renderPanel();
    await user.click(botao);

    expect(
      await screen.findByText(/pede correção no código/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/tente de novo/i)).not.toBeInTheDocument();
    // Nenhum número é inventado: sem relatório, não há recibo.
    expect(
      screen.queryByText(/ganhou o identificador/i),
    ).not.toBeInTheDocument();
    expect(botao).toBeEnabled();
  });

  it("no 502 convida a tentar de novo", async () => {
    server.use(
      http.post("*/api/v1/catalog/discover", () =>
        HttpResponse.json(
          { detail: { code: "official_source_unavailable", message: "x" } },
          { status: 502 },
        ),
      ),
    );

    const { user, botao } = await renderPanel();
    await user.click(botao);

    expect(await screen.findByText(/tente de novo/i)).toBeInTheDocument();
  });
});
