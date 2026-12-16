import { apiPost } from "@/api/client";
import type { EventSyncReportOut } from "@/api/schema";

/**
 * Promove a `completed` as lutas `scheduled` do evento, lendo o desfecho da
 * fonte oficial e caindo na Cito só onde a autoridade não tem o dado.
 *
 * Responde **409** quando o evento não tem `ufc_event_id`, **sem gastar chamada
 * nenhuma**: é esse status que a interface usa como protocolo para chamar o
 * `discover` antes de repetir. O `sync` não encadeia a varredura por dentro.
 */
export function postEventSync(eventId: number): Promise<EventSyncReportOut> {
  return apiPost<EventSyncReportOut>(`/events/${String(eventId)}/sync`);
}
