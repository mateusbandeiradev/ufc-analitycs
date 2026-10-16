import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { ApiError } from "@/api/client";
import type { EventSyncReportOut } from "@/api/schema";
import { postCatalogDiscover } from "@/features/events/postCatalogDiscover";
import { postEventSync } from "@/features/events/postEventSync";
import { queryKeys } from "@/queryKeys";

/** Em qual das duas fases a operação está. `idle` é parada, não "sem erro". */
export type EventSyncPhase = "idle" | "discovering" | "syncing";

export interface EventSyncHandle {
  /** Dispara a operação inteira. Sincrônica de propósito: o `onClick` do botão
   *  não pode ser `async` (o lint recusa handler que devolve promessa). */
  start: () => void;
  phase: EventSyncPhase;
  isPending: boolean;
  error: Error | null;
}

/**
 * A sincronização de um evento como **uma** mutation dona das duas fases.
 *
 * Duas mutations encadeadas por `mutateAsync` reabririam o botão no intervalo de
 * microtasks entre a rejeição do primeiro `sync` e o início do `discover` —
 * janela pequena, mas é exatamente a janela que duplica gasto de quota. Com uma
 * mutation só, `isPending` cobre a operação inteira e a fase vira estado
 * explícito, escrito nas transições.
 *
 * O **409 é protocolo**, decidido pelo `status` e nunca pela prosa do corpo (que
 * o `apiPost` descarta): primeiro `sync`, se 409 então `discover`, depois `sync`
 * de novo. Um `discover` e um só — 409 que persiste é erro, não convite a
 * repetir.
 */
export function useEventSync(
  eventId: number,
  onSynced: (report: EventSyncReportOut) => void,
): EventSyncHandle {
  const [phase, setPhase] = useState<EventSyncPhase>("idle");
  const queryClient = useQueryClient();

  const mutation = useMutation<EventSyncReportOut, Error, void>({
    // Explícito mesmo sendo o default do core (`retry: this.options.retry ?? 0`):
    // o default do CLIENT pode mudar, e aqui um retry duplicaria o trabalho e,
    // no caminho do fallback, o gasto de quota da Cito. A idempotência de estado
    // do backend protege o banco, não o gasto.
    retry: false,
    mutationFn: async () => {
      setPhase("syncing");
      try {
        return await postEventSync(eventId);
      } catch (error) {
        if (!(error instanceof ApiError) || error.status !== 409) {
          throw error;
        }
        setPhase("discovering");
        await postCatalogDiscover();
        setPhase("syncing");
        return await postEventSync(eventId);
      }
    },
    onSuccess: (report) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.eventsRoot() });
      /*
        `exact: true` é load-bearing: sem ele o prefixo ["event", id] casaria
        ["event", id, "prediction"] e refetcharia `GET /predict/event/{id}` — um
        GET que ESCREVE em `bout_predictions` com `source="api"`, sobre as lutas
        que acabaram de virar realizadas.
      */
      void queryClient.invalidateQueries({
        queryKey: queryKeys.event(eventId),
        exact: true,
      });
      onSynced(report);
    },
    onSettled: () => {
      setPhase("idle");
    },
  });

  return {
    start: () => {
      mutation.mutate();
    },
    phase,
    isPending: mutation.isPending,
    error: mutation.error,
  };
}
