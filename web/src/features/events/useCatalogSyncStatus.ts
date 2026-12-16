import { useQuery } from "@tanstack/react-query";

import { apiGet } from "@/api/client";
import type { CatalogSyncStatusOut } from "@/api/schema";
import { queryKeys } from "@/queryKeys";

/**
 * Estado da sincronização automática do catálogo oficial (`GET
 * /catalog/sync-status`). Enquanto uma execução corre na API — a agendada ou a
 * de outra aba —, consulta de novo a cada 5 s para saber quando ela termina.
 */
export function useCatalogSyncStatus() {
  return useQuery({
    queryKey: queryKeys.catalogSyncStatus(),
    queryFn: () => apiGet<CatalogSyncStatusOut>("/catalog/sync-status"),
    refetchInterval: (query) => (query.state.data?.running ? 5000 : false),
  });
}
