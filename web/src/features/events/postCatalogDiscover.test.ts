import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";

import { ApiError } from "@/api/client";
import { postCatalogDiscover } from "@/features/events/postCatalogDiscover";
import { CATALOG_DISCOVER_REPORT_FIXTURE } from "@/mocks/eventSync";
import { server } from "@/mocks/server";

describe("postCatalogDiscover", () => {
  it("sai como POST na URL do catálogo, sem id de evento no caminho", async () => {
    let metodo: string | null = null;
    let caminho: string | null = null;
    server.use(
      http.post("*/api/v1/catalog/discover", ({ request }) => {
        metodo = request.method;
        caminho = new URL(request.url).pathname;
        return HttpResponse.json(CATALOG_DISCOVER_REPORT_FIXTURE);
      }),
    );

    await postCatalogDiscover();

    expect(metodo).toBe("POST");
    // A varredura é do catálogo inteiro: uma execução mapeia todos os eventos
    // pendentes, não só o que foi clicado. Por isso não há id no caminho.
    expect(caminho).toBe("/api/v1/catalog/discover");
  });

  it("devolve o relatório tipado no sucesso", async () => {
    const report = await postCatalogDiscover();

    expect(report.mapped).toBe(CATALOG_DISCOVER_REPORT_FIXTURE.mapped);
    expect(report.still_unmapped).toBe(
      CATALOG_DISCOVER_REPORT_FIXTURE.still_unmapped,
    );
    expect(report.requests_spent).toBe(
      CATALOG_DISCOVER_REPORT_FIXTURE.requests_spent,
    );
  });

  it.each([500, 502])(
    "lança ApiError preservando o status %i",
    async (status) => {
      server.use(
        http.post("*/api/v1/catalog/discover", () =>
          HttpResponse.json({ detail: "prosa" }, { status }),
        ),
      );

      await expect(postCatalogDiscover()).rejects.toBeInstanceOf(ApiError);
      await expect(postCatalogDiscover()).rejects.toMatchObject({ status });
    },
  );
});
