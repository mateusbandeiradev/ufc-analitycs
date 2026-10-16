import { apiPost } from "@/api/client";
import type { CatalogDiscoverReportOut } from "@/api/schema";

/**
 * Varredura incremental do catálogo: mapeia `ufc_event_id` nos eventos
 * pendentes. Sem id no caminho porque uma execução cobre **todos** os pendentes,
 * não só o evento clicado — e sem gate de quota, porque a fonte oficial é
 * gratuita (o gate existe para a Cito).
 */
export function postCatalogDiscover(): Promise<CatalogDiscoverReportOut> {
  return apiPost<CatalogDiscoverReportOut>("/catalog/discover");
}
