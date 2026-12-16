import { RefreshCcw } from "lucide-react";

import type { EventSyncReportOut } from "@/api/schema";
import { syncErrorMessage } from "@/features/events/syncReport";
import { useEventSync } from "@/features/events/useEventSync";

interface EventSyncButtonProps {
  eventId: number;
  /**
   * Relatório do sync concluído, içado para um pai que **sobrevive**. Não é
   * opcional (`?:`): `exactOptionalPropertyTypes` distingue "ausente" de
   * "presente com `undefined`" e recusaria a forma opcional recebendo o valor de
   * um mapa.
   */
  onSynced: (report: EventSyncReportOut) => void;
}

/**
 * A faixa que troca a promessa pela ação: o estado do acervo declarado em
 * monoespaçada — é um fato de registro, não uma frase editorial — e, ao lado, o
 * botão que executa.
 *
 * Fica no ouro do cinturão, que neste app significa **evento/acervo**, e não no
 * vermelho, que significa lutador e interação: a sincronização age sobre o
 * registro de um evento. A faixa também não compete com o vermelho que a linha
 * assume no hover.
 *
 * A faixa é **irmã** do `<Link>` da linha, nunca descendente: `<button>` dentro
 * de `<a>` é HTML inválido, e o clique borbulharia para a navegação.
 *
 * Em voo, o botão fica `disabled` e a fase é anunciada em `role="status"` — um
 * minuto de silêncio é indistinguível de travamento, e o `discover` varre
 * dezenas de requisições sequenciais.
 */
export function EventSyncButton({ eventId, onSynced }: EventSyncButtonProps) {
  const { start, phase, isPending, error } = useEventSync(eventId, onSynced);
  const mensagemDeErro = syncErrorMessage(error);

  return (
    <div className="relative grid gap-2 overflow-hidden rounded-md border border-belt-gold/25 bg-belt-gold/[0.04] py-2.5 pl-5 pr-3">
      {/* Continuação da faixa do cinturão da linha: a tira segue no registro. */}
      <span
        aria-hidden="true"
        className="absolute inset-y-0 left-0 w-1 bg-belt-gold/40"
      />

      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <span className="font-mono text-[0.7rem] uppercase tracking-widest text-belt-gold">
          Resultado não ingerido
        </span>
        <span aria-hidden="true" className="text-belt-gold/40">
          ·
        </span>
        <button
          type="button"
          disabled={isPending}
          onClick={() => {
            start();
          }}
          className="inline-flex items-center gap-1.5 rounded-sm border border-belt-gold/50 px-2.5 py-1 font-display text-[0.7rem] font-semibold uppercase tracking-widest text-belt-gold transition-colors motion-reduce:transition-none hover:border-belt-gold hover:bg-belt-gold/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background disabled:cursor-not-allowed disabled:border-border disabled:text-muted-foreground/60 disabled:hover:bg-transparent"
        >
          <RefreshCcw aria-hidden="true" className="size-3" />
          Sincronizar
        </button>
      </div>

      {isPending ? (
        <p role="status" className="text-xs text-muted-foreground">
          {phase === "discovering"
            ? "Sincronizando o catálogo…"
            : "Buscando o resultado…"}
        </p>
      ) : null}

      {mensagemDeErro === null ? null : (
        <p role="status" className="text-xs text-primary">
          {mensagemDeErro}
        </p>
      )}
    </div>
  );
}
