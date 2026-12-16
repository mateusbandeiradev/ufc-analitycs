import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";

import { ApiError } from "@/api/client";
import { postEventSync } from "@/features/events/postEventSync";
import { EVENT_SYNC_REPORT_FIXTURE } from "@/mocks/eventSync";
import { server } from "@/mocks/server";

describe("postEventSync", () => {
  it("sai como POST na URL do evento, sem corpo de requisição", async () => {
    let metodo: string | null = null;
    let caminho: string | null = null;
    let corpo: string | null = null;
    server.use(
      http.post("*/api/v1/events/:id/sync", async ({ request }) => {
        metodo = request.method;
        caminho = new URL(request.url).pathname;
        corpo = await request.text();
        return HttpResponse.json(EVENT_SYNC_REPORT_FIXTURE);
      }),
    );

    await postEventSync(801);

    expect(metodo).toBe("POST");
    expect(caminho).toBe("/api/v1/events/801/sync");
    // Os dois endpoints desta SPEC não recebem payload: o id vai no caminho.
    expect(corpo).toBe("");
  });

  it("devolve o relatório tipado no sucesso", async () => {
    const report = await postEventSync(801);

    expect(report.promoted).toBe(EVENT_SYNC_REPORT_FIXTURE.promoted);
    expect(report.without_outcome).toBe(
      EVENT_SYNC_REPORT_FIXTURE.without_outcome,
    );
    expect(report.source_used).toBe(EVENT_SYNC_REPORT_FIXTURE.source_used);
    expect(report.quota_calls_spent).toBe(
      EVENT_SYNC_REPORT_FIXTURE.quota_calls_spent,
    );
  });

  /*
    Um caso por status que a tela trata com regra de retry própria. O `status`
    tem de chegar PRESERVADO: é por ele, e só por ele, que a interface decide o
    409 como protocolo e distingue "repetir resolve" de "repetir nunca resolve".
  */
  it.each([409, 500, 502])(
    "lança ApiError preservando o status %i",
    async (status) => {
      server.use(
        http.post("*/api/v1/events/:id/sync", () =>
          HttpResponse.json(
            { detail: { code: "qualquer", message: "prosa" } },
            { status },
          ),
        ),
      );

      await expect(postEventSync(801)).rejects.toBeInstanceOf(ApiError);
      await expect(postEventSync(801)).rejects.toMatchObject({ status });
    },
  );

  it("traduz a falha de rede em ApiError com status 0", async () => {
    // A requisição que não sai é um estado próprio, e a tela precisa dele
    // tipado: `syncErrorMessage` responde pela frase neutra justamente no
    // status 0. Sem a tradução, o erro cru do `fetch` chegaria à mutation.
    server.use(
      http.post("*/api/v1/events/:id/sync", () => HttpResponse.error()),
    );

    await expect(postEventSync(801)).rejects.toBeInstanceOf(ApiError);
    await expect(postEventSync(801)).rejects.toMatchObject({ status: 0 });
  });
});
