import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { delay, http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";

import { EventsPage } from "@/features/events/EventsPage";
import {
  CATALOG_DISCOVER_REPORT_FIXTURE,
  EVENT_SYNC_REPORT_CITO_COMPLETO_FIXTURE,
  EVENT_SYNC_REPORT_CITO_FIXTURE,
  EVENT_SYNC_REPORT_FIXTURE,
} from "@/mocks/eventSync";
import { PAST_EVENT_FIXTURES, UPCOMING_EVENT_FIXTURES } from "@/mocks/events";
import { server } from "@/mocks/server";
import { renderWithProviders } from "@/test/renderWithProviders";

function renderEventsPage(initialEntry = "/events") {
  return renderWithProviders(<EventsPage />, {
    routes: [{ path: "/events", element: <EventsPage /> }],
    initialEntries: [initialEntry],
  });
}

/** A seção pelo seu cabeçalho acessível, para escopar as asserções. */
function section(name: RegExp): HTMLElement {
  return screen.getByRole("region", { name });
}

describe("EventsPage — as duas seções", () => {
  it("renderiza Realizados e Próximos com listas DIFERENTES na mesma tela", async () => {
    // Prova de que `when` entra na query key: sem ele as duas seções leriam a
    // mesma entrada de cache e exibiriam a mesma lista, com paginação
    // independente na URL e conteúdo idêntico na tela.
    renderEventsPage();

    const realizados = await screen.findByRole("region", {
      name: /realizados/i,
    });
    const proximos = screen.getByRole("region", { name: /próximos/i });

    const nomesRealizados = (
      await within(realizados).findAllByRole("listitem")
    ).map((li) => li.textContent);
    const nomesProximos = (
      await within(proximos).findAllByRole("listitem")
    ).map((li) => li.textContent);

    expect(nomesRealizados.length).toBeGreaterThan(0);
    expect(nomesProximos.length).toBeGreaterThan(0);
    expect(nomesRealizados).not.toEqual(nomesProximos);
    // Nenhum evento aparece nas duas seções: a partição é disjunta.
    for (const nome of nomesProximos) {
      expect(nomesRealizados).not.toContain(nome);
    }
  });

  it("mostra o evento realizado em Realizados e o por vir em Próximos", async () => {
    renderEventsPage();

    expect(
      await within(section(/realizados/i)).findByText("UFC 300"),
    ).toBeInTheDocument();
    expect(
      await within(section(/próximos/i)).findByText("UFC 335"),
    ).toBeInTheDocument();
    expect(
      within(section(/realizados/i)).queryByText("UFC 335"),
    ).not.toBeInTheDocument();
  });

  it("declara o total de cada seção separadamente", async () => {
    renderEventsPage();

    expect(
      await within(section(/realizados/i)).findByText(/25 eventos/i),
    ).toBeInTheDocument();
    expect(
      await within(section(/próximos/i)).findByText(/3 eventos/i),
    ).toBeInTheDocument();
  });
});

describe("EventsPage — paginação independente", () => {
  it("lê a posição de cada seção da URL (`?realizados=3&proximos=1`)", async () => {
    renderEventsPage("/events?realizados=3&proximos=1");

    const realizados = section(/realizados/i);
    // Página 3 de "Realizados" (10 por página, 25 eventos) não contém o UFC 300.
    expect(await within(realizados).findByText("UFC 281")).toBeInTheDocument();
    expect(within(realizados).queryByText("UFC 300")).not.toBeInTheDocument();
    expect(
      within(realizados).getByRole("navigation", {
        name: /paginação de eventos realizados/i,
      }),
    ).toHaveTextContent(/página 3 de 3/i);

    expect(
      await within(section(/próximos/i)).findByText("UFC 335"),
    ).toBeInTheDocument();
  });

  it("paginar Realizados reescreve só `realizados`, deixando `proximos` intacto", async () => {
    const user = userEvent.setup();
    const { router } = renderEventsPage("/events?realizados=2&proximos=1");

    await within(section(/realizados/i)).findByRole("navigation", {
      name: /paginação de eventos realizados/i,
    });
    await user.click(
      within(section(/realizados/i)).getByRole("link", { name: /próxima/i }),
    );

    const query = new URLSearchParams(router.state.location.search);
    expect(query.get("realizados")).toBe("3");
    expect(query.get("proximos")).toBe("1");
  });

  it("recarregar a URL preserva as duas posições", async () => {
    const { router } = renderEventsPage("/events?realizados=3&proximos=1");

    await within(section(/realizados/i)).findByText("UFC 281");

    const query = new URLSearchParams(router.state.location.search);
    expect(query.get("realizados")).toBe("3");
    expect(query.get("proximos")).toBe("1");
  });

  it("mostra o aviso de página fora do intervalo só na seção afetada", async () => {
    renderEventsPage("/events?realizados=9&proximos=1");

    const realizados = section(/realizados/i);
    expect(
      await within(realizados).findByText(/página fora do intervalo/i),
    ).toBeInTheDocument();

    // A outra seção segue mostrando sua lista — o problema é de uma só.
    expect(
      await within(section(/próximos/i)).findByText("UFC 335"),
    ).toBeInTheDocument();
    expect(
      within(section(/próximos/i)).queryByText(/fora do intervalo/i),
    ).not.toBeInTheDocument();
  });

  it("o link de volta à primeira página zera só a seção afetada", async () => {
    const user = userEvent.setup();
    const { router } = renderEventsPage("/events?realizados=9&proximos=1");

    await user.click(
      await within(section(/realizados/i)).findByRole("link", {
        name: /primeira página/i,
      }),
    );

    const query = new URLSearchParams(router.state.location.search);
    expect(query.has("realizados")).toBe(false);
    expect(query.get("proximos")).toBe("1");
    expect(
      await within(section(/realizados/i)).findByText("UFC 300"),
    ).toBeInTheDocument();
  });
});

describe("EventsPage — o botão de sincronizar na linha", () => {
  it("declara o resultado não ingerido e oferece o botão na linha de data passada", async () => {
    renderEventsPage();

    const proximos = section(/próximos/i);
    const linha = await within(proximos).findByRole("listitem", {
      name: /ufc 332/i,
    });

    // O rótulo não promete mais uma operação que nenhum comando executava: ele
    // declara o estado e põe a ação ao lado.
    expect(
      within(linha).getByText(/resultado não ingerido/i),
    ).toBeInTheDocument();
    expect(
      within(linha).getByRole("button", { name: /sincronizar/i }),
    ).toBeInTheDocument();
  });

  it("não oferece o botão na linha de Próximos cuja data ainda não chegou", async () => {
    renderEventsPage();

    const proximos = section(/próximos/i);
    const linha = await within(proximos).findByRole("listitem", {
      name: /ufc 335/i,
    });

    expect(
      within(linha).queryByText(/resultado não ingerido/i),
    ).not.toBeInTheDocument();
    expect(
      within(linha).queryByRole("button", { name: /sincronizar/i }),
    ).not.toBeInTheDocument();
  });

  it("não oferece o botão em nenhuma linha de Realizados", async () => {
    renderEventsPage();

    const realizados = section(/realizados/i);
    await within(realizados).findByText("UFC 300");

    expect(
      within(realizados).queryByText(/resultado não ingerido/i),
    ).not.toBeInTheDocument();
    expect(
      within(realizados).queryByRole("button", { name: /sincronizar/i }),
    ).not.toBeInTheDocument();
  });

  it("mantém um único link na linha: o botão é irmão dele, não descendente", async () => {
    // `<button>` dentro de `<a>` é HTML inválido e o clique borbulharia para a
    // navegação — o teste de duplo clique mediria navegação, não requisição.
    renderEventsPage();

    const linha = await within(section(/próximos/i)).findByRole("listitem", {
      name: /ufc 332/i,
    });

    expect(within(linha).getByRole("link")).toHaveAttribute(
      "href",
      "/events/801",
    );
    expect(within(linha).getAllByRole("link")).toHaveLength(1);
  });
});

describe("EventsPage — a varredura de catálogo", () => {
  it("oferece a varredura UMA vez, na seção de Próximos", async () => {
    /*
      A varredura é por **catálogo**: uma execução mapeia todos os eventos
      pendentes da janela, não o evento clicado. Um gatilho por linha seria
      mentira sobre o escopo, e dois gatilhos na mesma tela convidariam a duas
      varreduras simultâneas de dezenas de requisições.

      Ela fica em "Próximos" porque é ali que a ausência se manifesta: o botão de
      sincronizar só aparece em linha de data já passada, então evento por vir
      sem identificador não tinha caminho nenhum pela interface.
    */
    renderEventsPage();

    const proximos = section(/próximos/i);
    expect(
      await within(proximos).findByRole("button", { name: /mapear catálogo/i }),
    ).toBeInTheDocument();
    expect(
      within(section(/realizados/i)).queryByRole("button", {
        name: /mapear catálogo/i,
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: /mapear catálogo/i }),
    ).toHaveLength(1);
  });

  it("oferece a varredura também quando Próximos está vazio", async () => {
    /*
      O estado vazio declarava o problema e não oferecia ação nenhuma — a mesma
      forma do defeito que fez nascer esta SPEC. Agora a ação está ali.

      O que ele **não** passa a prometer: o card do próximo evento. A varredura
      mapeia identificador em evento já persistido; se "Próximos" está vazio, ela
      não tem como povoar a seção, e nem o recibo nem a cópia dizem que teria.
    */
    server.use(
      http.get("*/api/v1/events", ({ request }) => {
        const when = new URL(request.url).searchParams.get("when");
        const archive = when === "upcoming" ? [] : PAST_EVENT_FIXTURES;
        return HttpResponse.json({
          items: archive.slice(0, 10),
          total: archive.length,
          limit: 10,
          offset: 0,
        });
      }),
    );

    renderEventsPage();

    const proximos = section(/próximos/i);
    expect(
      await within(proximos).findByText(/catálogo dessincronizado/i),
    ).toBeInTheDocument();
    expect(
      within(proximos).getByRole("button", { name: /mapear catálogo/i }),
    ).toBeInTheDocument();
  });

  it("a varredura declara o que mudou de estado e NÃO refetcha as listas", async () => {
    /*
      Nenhum GET da SPA expõe o que a varredura escreve: `events.ufc_event_id`
      não está em `EventOut` nem em `EventDetailOut`. Refetchar as duas seções
      aqui devolveria o mesmo conteúdo — é o contrário do `sync`, que promove
      luta e muda a partição past/upcoming.

      A contagem não é vácuo: o recibo na tela prova que a varredura rodou e
      concluiu entre as duas leituras do contador.
    */
    const user = userEvent.setup();
    let listas = 0;
    server.use(
      http.get("*/api/v1/events", ({ request }) => {
        listas += 1;
        const when = new URL(request.url).searchParams.get("when");
        const archive =
          when === "upcoming" ? UPCOMING_EVENT_FIXTURES : PAST_EVENT_FIXTURES;
        return HttpResponse.json({
          items: archive.slice(0, 10),
          total: archive.length,
          limit: 10,
          offset: 0,
        });
      }),
    );

    renderEventsPage();

    const botao = await within(section(/próximos/i)).findByRole("button", {
      name: /mapear catálogo/i,
    });
    await waitFor(() => {
      expect(listas).toBe(2);
    });
    const antes = listas;

    await user.click(botao);

    expect(
      await screen.findByText(/3 eventos ganharam o identificador/i),
    ).toHaveTextContent(/8 eventos seguem sem ele/i);
    expect(listas).toBe(antes);
  });
});

/** Aperta o botão de sincronizar da linha do `UFC 332`. */
async function clicarSincronizar(): Promise<{
  user: ReturnType<typeof userEvent.setup>;
  botao: HTMLElement;
}> {
  const user = userEvent.setup();
  renderEventsPage();

  const linha = await within(section(/próximos/i)).findByRole("listitem", {
    name: /ufc 332/i,
  });
  const botao = within(linha).getByRole("button", { name: /sincronizar/i });
  await user.click(botao);
  return { user, botao };
}

describe("EventsPage — as duas fases da sincronização", () => {
  it("mostra a fase do catálogo e depois a do resultado, em sequência", async () => {
    /*
      As duas respostas ficam PRESAS em promessas liberadas pelo teste. `delay`
      numérico seria corrida: a fase "buscando o resultado…" poderia nunca ser
      observável, e a asserção passaria num teste e falharia noutro sem ninguém
      mexer no código.
    */
    let liberarDiscover!: () => void;
    const discoverPreso = new Promise<void>((r) => {
      liberarDiscover = r;
    });
    let liberarSync!: () => void;
    const syncPreso = new Promise<void>((r) => {
      liberarSync = r;
    });
    const ordem: string[] = [];

    server.use(
      http.post("*/api/v1/events/:id/sync", async () => {
        ordem.push("sync");
        if (ordem.filter((p) => p === "sync").length === 1) {
          // 409 com prosa ARBITRÁRIA e `code` errado: a decisão é pelo status.
          return HttpResponse.json(
            { detail: { code: "coisa_qualquer", message: "texto arbitrário" } },
            { status: 409 },
          );
        }
        await syncPreso;
        return HttpResponse.json(EVENT_SYNC_REPORT_FIXTURE);
      }),
      http.post("*/api/v1/catalog/discover", async () => {
        ordem.push("discover");
        await discoverPreso;
        return HttpResponse.json(CATALOG_DISCOVER_REPORT_FIXTURE);
      }),
    );

    await clicarSincronizar();

    expect(await screen.findByText(/mapeando o catálogo/i)).toBeInTheDocument();
    expect(screen.queryByText(/buscando o resultado/i)).not.toBeInTheDocument();

    liberarDiscover();

    expect(
      await screen.findByText(/buscando o resultado/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/mapeando o catálogo/i)).not.toBeInTheDocument();

    liberarSync();

    expect(
      await screen.findByText(/1 luta promovida a realizada/i),
    ).toBeInTheDocument();
    expect(ordem).toEqual(["sync", "discover", "sync"]);
  });

  it("no caminho sem 409 nunca mostra a fase do catálogo, e o discover não é chamado", async () => {
    // Discriminante contra a implementação que encadeasse as duas fases sempre:
    // o espião do `discover` em zero no mesmo teste que prova o `sync` em um.
    let discover = 0;
    let sync = 0;
    server.use(
      http.post("*/api/v1/events/:id/sync", () => {
        sync += 1;
        return HttpResponse.json(EVENT_SYNC_REPORT_FIXTURE);
      }),
      http.post("*/api/v1/catalog/discover", () => {
        discover += 1;
        return HttpResponse.json(CATALOG_DISCOVER_REPORT_FIXTURE);
      }),
    );

    await clicarSincronizar();

    expect(
      await screen.findByText(/1 luta promovida a realizada/i),
    ).toBeInTheDocument();
    expect(sync).toBe(1);
    expect(discover).toBe(0);
    expect(screen.queryByText(/mapeando o catálogo/i)).not.toBeInTheDocument();
  });
});

describe("EventsPage — a guarda contra o clique repetido", () => {
  it("desabilita o botão em voo e dois cliques disparam UMA requisição", async () => {
    let liberar!: () => void;
    const preso = new Promise<void>((r) => {
      liberar = r;
    });
    let chamadas = 0;
    server.use(
      http.post("*/api/v1/events/:id/sync", async () => {
        chamadas += 1;
        await preso;
        return HttpResponse.json(EVENT_SYNC_REPORT_FIXTURE);
      }),
    );

    const { user, botao } = await clicarSincronizar();

    /*
      A asserção de `toBeDisabled()` ANTES do segundo clique é o discriminante:
      sem a guarda, o segundo clique dispara a segunda requisição enquanto a
      primeira está em voo, e a contagem vai a 2. Prender a resposta é o que
      impede o teste de passar com a guarda ausente — com a resposta imediata o
      botão reabriria entre os cliques.
    */
    expect(botao).toBeDisabled();
    await user.click(botao);
    expect(chamadas).toBe(1);

    liberar();
    expect(
      await screen.findByText(/1 luta promovida a realizada/i),
    ).toBeInTheDocument();
    expect(chamadas).toBe(1);
  });
});

describe("EventsPage — o erro por status, e o custo declarado", () => {
  it("no 500 não convida a repetir, e a linha continua na tela", async () => {
    server.use(
      http.post("*/api/v1/events/:id/sync", () =>
        HttpResponse.json(
          { detail: { code: "unmapped_outcome_label", message: "x" } },
          { status: 500 },
        ),
      ),
    );

    await clicarSincronizar();

    expect(
      await screen.findByText(/pede correção no código/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/tente de novo/i)).not.toBeInTheDocument();
    // Nada foi invalidado no erro: a linha segue em "Próximos".
    expect(
      within(section(/próximos/i)).getByRole("listitem", { name: /ufc 332/i }),
    ).toBeInTheDocument();
  });

  it("no 502 convida a tentar de novo, e a linha continua na tela", async () => {
    server.use(
      http.post("*/api/v1/events/:id/sync", () =>
        HttpResponse.json(
          { detail: { code: "official_source_unavailable", message: "x" } },
          { status: 502 },
        ),
      ),
    );

    await clicarSincronizar();

    expect(await screen.findByText(/tente de novo/i)).toBeInTheDocument();
    expect(
      within(section(/próximos/i)).getByRole("listitem", { name: /ufc 332/i }),
    ).toBeInTheDocument();
  });

  it("no 409 persistente diz que o catálogo oficial não reconheceu o evento", async () => {
    let discover = 0;
    server.use(
      http.post("*/api/v1/events/:id/sync", () =>
        HttpResponse.json(
          { detail: { code: "missing_official_id", message: "x" } },
          { status: 409 },
        ),
      ),
      http.post("*/api/v1/catalog/discover", () => {
        discover += 1;
        return HttpResponse.json(CATALOG_DISCOVER_REPORT_FIXTURE);
      }),
    );

    await clicarSincronizar();

    expect(
      await screen.findByText(/catálogo oficial não reconheceu/i),
    ).toBeInTheDocument();
    // Um `discover` e um só: o 409 que sobrevive ao mapeamento é erro.
    expect(discover).toBe(1);
  });

  it("nomeia a Cito e a chamada de quota quando o fallback foi acionado", async () => {
    // Gasto invisível é o que o gate de quota existe para impedir.
    server.use(
      http.post("*/api/v1/events/:id/sync", () =>
        HttpResponse.json(EVENT_SYNC_REPORT_CITO_FIXTURE),
      ),
    );

    await clicarSincronizar();

    const aviso = await screen.findByText(/cito foi acionada/i);
    expect(aviso).toHaveTextContent(/1 chamada de quota/i);
  });
});

describe("EventsPage — a linha migra de seção", () => {
  it("depois do sync o evento aparece em Realizados e sai de Próximos", async () => {
    /*
      Handler COM ESTADO, espelhando a máquina de estado do servidor: o
      `UFC 332` vive em `upcoming` até o POST promover suas lutas, e em `past`
      depois. Reimplementar a regra de partição no mock não provaria nada; o que
      se prova aqui é que a interface invalida as listas e reflete o novo estado.
    */
    let promovido = false;
    server.use(
      http.get("*/api/v1/events", ({ request }) => {
        const when = new URL(request.url).searchParams.get("when");
        const ufc332 = UPCOMING_EVENT_FIXTURES.find((e) => e.id === 801)!;
        const proximos = promovido
          ? UPCOMING_EVENT_FIXTURES.filter((e) => e.id !== 801)
          : UPCOMING_EVENT_FIXTURES;
        const realizados = promovido
          ? [ufc332, ...PAST_EVENT_FIXTURES]
          : PAST_EVENT_FIXTURES;
        const archive = when === "upcoming" ? proximos : realizados;
        return HttpResponse.json({
          items: archive.slice(0, 10),
          total: archive.length,
          limit: 10,
          offset: 0,
        });
      }),
      http.post("*/api/v1/events/:id/sync", () => {
        promovido = true;
        return HttpResponse.json(EVENT_SYNC_REPORT_FIXTURE);
      }),
    );

    await clicarSincronizar();

    expect(
      await within(section(/realizados/i)).findByRole("listitem", {
        name: /ufc 332/i,
      }),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(
        within(section(/próximos/i)).queryByRole("listitem", {
          name: /ufc 332/i,
        }),
      ).not.toBeInTheDocument();
    });
  });
});

describe("EventsPage — o recibo sobrevive à lista que esvazia", () => {
  it("declara o gasto de quota mesmo quando o evento sincronizado era o único de Próximos", async () => {
    /*
      O caso que o aviso ancorado acima da lista ainda não cobria: se o evento
      defasado é o ÚNICO de "Próximos", a promoção o migra para "Realizados", a
      seção esvazia e o estado vazio assume. O recibo tem de sobreviver a isso —
      ele carrega a declaração de gasto de quota, e gasto invisível é exatamente
      o que o gate de quota existe para impedir.

      O relatório é o do fallback que FECHA o card (`without_outcome: 0`): a
      partição deriva do `status` da luta, então só a promoção completa esvazia a
      seção. E ele gasta uma chamada da Cito, que é o número que não pode se
      perder.
    */
    let promovido = false;
    server.use(
      http.get("*/api/v1/events", ({ request }) => {
        const when = new URL(request.url).searchParams.get("when");
        const ufc332 = UPCOMING_EVENT_FIXTURES.find((e) => e.id === 801)!;
        const proximos = promovido ? [] : [ufc332];
        const realizados = promovido
          ? [ufc332, ...PAST_EVENT_FIXTURES]
          : PAST_EVENT_FIXTURES;
        const archive = when === "upcoming" ? proximos : realizados;
        return HttpResponse.json({
          items: archive.slice(0, 10),
          total: archive.length,
          limit: 10,
          offset: 0,
        });
      }),
      http.post("*/api/v1/events/:id/sync", () => {
        promovido = true;
        return HttpResponse.json(EVENT_SYNC_REPORT_CITO_COMPLETO_FIXTURE);
      }),
    );

    await clicarSincronizar();

    const proximos = section(/próximos/i);
    // A seção de fato esvaziou: o estado vazio está na tela, e a linha migrou.
    expect(
      await within(proximos).findByText(/catálogo dessincronizado/i),
    ).toBeInTheDocument();
    expect(
      within(section(/realizados/i)).getByRole("listitem", {
        name: /ufc 332/i,
      }),
    ).toBeInTheDocument();

    // E o recibo segue ali, com a fonte e o número.
    const aviso = within(proximos).getByText(/cito foi acionada/i);
    expect(aviso).toHaveTextContent(/1 chamada de quota/i);
  });
});

describe("EventsPage — estados e guardas", () => {
  it("mostra o skeleton de carregamento em cada seção enquanto os dados chegam", () => {
    server.use(
      http.get("*/api/v1/events", async () => {
        await delay("infinite");
        return HttpResponse.json({ items: [], total: 0, limit: 10, offset: 0 });
      }),
    );

    renderEventsPage();

    expect(screen.getAllByTestId("events-loading")).toHaveLength(2);
  });

  it("mostra mensagem legível de erro quando o backend falha", async () => {
    server.use(
      http.get("*/api/v1/events", () =>
        HttpResponse.json({ detail: "boom" }, { status: 500 }),
      ),
    );

    renderEventsPage();

    // As duas seções falham de forma independente: cada uma tem sua própria
    // entrada de cache, logo cada uma mostra a própria mensagem.
    await waitFor(() => {
      expect(
        screen.getAllByText(/não foi possível carregar os eventos/i),
      ).toHaveLength(2);
    });
  });

  it("mostra estado vazio por variante quando a seção não tem evento", async () => {
    server.use(
      http.get("*/api/v1/events", ({ request }) => {
        const when = new URL(request.url).searchParams.get("when");
        if (when === "upcoming") {
          return HttpResponse.json({
            items: [],
            total: 0,
            limit: 10,
            offset: 0,
          });
        }
        return HttpResponse.json({
          items: [
            {
              id: 1,
              name: "UFC 1",
              date: "1993-11-12",
              location: null,
              source: "kaggle",
            },
          ],
          total: 1,
          limit: 10,
          offset: 0,
        });
      }),
    );

    renderEventsPage();

    // O estado vazio de "Próximos" fala do catálogo dessincronizado, não de
    // "nenhum evento no acervo" — o acervo tem; é o card futuro que falta.
    expect(
      await within(section(/próximos/i)).findByText(
        /catálogo dessincronizado/i,
      ),
    ).toBeInTheDocument();
    expect(
      await within(section(/realizados/i)).findByText("UFC 1"),
    ).toBeInTheDocument();
  });

  it("não renderiza aviso de defasagem de features (D-09)", async () => {
    renderEventsPage();

    await within(section(/realizados/i)).findByText("UFC 300");

    // Nenhum endpoint de /events lê o cache as-of, logo a tela não pode exibir
    // diagnóstico de defasagem — seria dado que o endpoint não serve.
    expect(screen.queryByText(/defasad/i)).not.toBeInTheDocument();
    expect(
      screen.queryByText(/atributos recalculados/i),
    ).not.toBeInTheDocument();
  });
});
