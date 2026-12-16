import { Check } from "lucide-react";

import type { EventSyncReportOut } from "@/api/schema";
import {
  syncCostSentence,
  syncOutcomeSentence,
} from "@/features/events/syncReport";

interface EventSyncReportNoticeProps {
  eventName: string;
  report: EventSyncReportOut;
}

/**
 * O relatório do que o clique fez — em registro de **recibo**, não de
 * comemoração: duas linhas de fato, uma delas o custo.
 *
 * Vive num pai que sobrevive ao desmonte do botão (a linha sai de "Próximos" no
 * sucesso, e a página deixa de ter luta agendada), senão o relatório
 * desapareceria junto com o componente que o produziu.
 *
 * O custo tem linha própria porque é o que o gate de quota existe para tornar
 * visível: nenhum gasto pode ficar implícito.
 *
 * **Não** renderiza o aviso de defasagem. O badge do cache as-of é único por
 * tela e já é renderizado pela página do evento, fora do portão da previsão —
 * um badge aqui seria o segundo, com número possivelmente diferente do primeiro
 * numa promoção parcial.
 */
export function EventSyncReportNotice({
  eventName,
  report,
}: EventSyncReportNoticeProps) {
  return (
    <div
      role="status"
      className="rounded-md border border-border bg-card/60 px-4 py-3"
    >
      <p className="flex items-center gap-2 font-display text-[0.65rem] font-semibold uppercase tracking-[0.2em] text-muted-foreground">
        <Check aria-hidden="true" className="size-3.5 text-belt-gold" />
        Sincronização de {eventName}
      </p>
      <p className="mt-2 text-sm text-foreground">
        {syncOutcomeSentence(report)}
      </p>
      <p className="mt-1 font-mono text-xs tabular-nums text-muted-foreground">
        {syncCostSentence(report)}
      </p>
    </div>
  );
}
