import { useMutation } from "@tanstack/react-query";

import type { CatalogDiscoverReportOut } from "@/api/schema";
import { postCatalogDiscover } from "@/features/events/postCatalogDiscover";

export interface CatalogDiscoverHandle {
  /** Dispara a varredura. Sincrônica de propósito: o `onClick` do botão não pode
   *  ser `async` (o lint recusa handler que devolve promessa). */
  start: () => void;
  isPending: boolean;
  /** Relatório da última varredura concluída, ou `null` enquanto não houve uma. */
  report: CatalogDiscoverReportOut | null;
  error: Error | null;
}

/**
 * A varredura de catálogo como gatilho autônomo — o caminho que a interface não
 * tinha. O `discover` já era chamado, mas só por dentro do `useEventSync`, como
 * segunda fase do 409: evento de data futura não tem botão de sincronizar, logo
 * não tinha como ser mapeado pela tela.
 *
 * A operação é de **catálogo**, não de evento: uma execução mapeia todos os
 * pendentes da janela, então este hook não recebe id nenhum e a tela o monta uma
 * vez por página.
 *
 * **Nada é invalidado.** A varredura escreve uma coluna só,
 * `events.ufc_event_id`, e nenhum GET da SPA a expõe (`EventOut` e
 * `EventDetailOut` publicam `id`, `name`, `date`, `location`, `source`) — uma
 * invalidação aqui refetcharia as duas listas e o último evento da Home para
 * receber exatamente o mesmo conteúdo. O `sync` invalida porque promove luta e
 * muda a partição past/upcoming; a diferença está no que cada endpoint escreve.
 */
export function useCatalogDiscover(): CatalogDiscoverHandle {
  const mutation = useMutation<CatalogDiscoverReportOut, Error, void>({
    // Explícito mesmo sendo o default do core (`retry: this.options.retry ?? 0`):
    // o default do CLIENT pode mudar, e cada varredura são dezenas de
    // requisições sequenciais à fonte oficial.
    retry: false,
    mutationFn: () => postCatalogDiscover(),
  });

  return {
    start: () => {
      mutation.mutate();
    },
    isPending: mutation.isPending,
    report: mutation.data ?? null,
    error: mutation.error,
  };
}
