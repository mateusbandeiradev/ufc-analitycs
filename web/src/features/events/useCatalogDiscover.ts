import { useMutation, useQueryClient } from "@tanstack/react-query";

import type { CatalogDiscoverReportOut } from "@/api/schema";
import { postCatalogDiscover } from "@/features/events/postCatalogDiscover";
import { queryKeys } from "@/queryKeys";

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
 * **Invalida o que o passo escreve** (desde 2026-12-10, quando o `discover`
 * virou o passo completo da sincronização automática: cria evento, insere luta,
 * cancela troca de adversário e promove resultado). Listas, detalhe de evento e
 * detalhe de luta mudam. O palpite do evento fica de fora de propósito:
 * `GET /predict/event/{id}` ESCREVE em `bout_predictions`, e refetchá-lo sobre
 * lutas recém-promovidas registraria palpite de luta já realizada — por isso o
 * predicado exige a chave `["event", id]` exata, de dois elementos.
 *
 * No `onSettled`, como no `sync`: um 500 de contrato pode chegar depois de
 * eventos já commitados (o passo commita por evento).
 */
export function useCatalogDiscover(): CatalogDiscoverHandle {
  const queryClient = useQueryClient();
  const mutation = useMutation<CatalogDiscoverReportOut, Error, void>({
    // Explícito mesmo sendo o default do core (`retry: this.options.retry ?? 0`):
    // o default do CLIENT pode mudar, e cada varredura são dezenas de
    // requisições sequenciais à fonte oficial.
    retry: false,
    mutationFn: () => postCatalogDiscover(),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.eventsRoot() });
      void queryClient.invalidateQueries({ queryKey: ["bout"] });
      void queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === "event" && query.queryKey.length === 2,
      });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.catalogSyncStatus(),
      });
    },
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
