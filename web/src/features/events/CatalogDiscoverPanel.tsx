import { useQueryClient } from "@tanstack/react-query";
import { Radar } from "lucide-react";
import { useEffect, useRef } from "react";

import {
  discoverCostSentence,
  discoverErrorMessage,
  discoverMappedSentence,
  discoverSyncSentence,
  isCatalogSyncStale,
} from "@/features/events/discoverReport";
import { useCatalogDiscover } from "@/features/events/useCatalogDiscover";
import { useCatalogSyncStatus } from "@/features/events/useCatalogSyncStatus";
import { queryKeys } from "@/queryKeys";

const DATA_HORA = new Intl.DateTimeFormat("pt-BR", {
  dateStyle: "short",
  timeStyle: "short",
});

/**
 * A varredura de catálogo oferecida como ação própria — o gatilho que a
 * interface não tinha. O `discover` só era alcançável como segunda fase do 409
 * do `sync`, e o botão de sincronizar aparece apenas em linha de data já
 * passada: evento por vir sem identificador não tinha caminho nenhum pela tela.
 *
 * A ação é de **catálogo**, não de linha, e a forma diz isso. O painel é
 * emoldurado em **tracejado**, o mesmo recurso que os estados vazios usam para
 * declarar um fato sobre o acervo, e **não** leva a tira de cinturão em ouro
 * cheio, que neste app marca a identidade de um evento. Um botão por linha seria
 * mentira sobre o escopo: uma execução mapeia todos os pendentes da janela.
 *
 * O painel mora acima da lista de "Próximos" — a seção em que a ausência se
 * manifesta —, e por ficar fora da `<ul>` não é descendente de link nenhum.
 *
 * Desde 2026-12-10 a ação é o **passo completo** da sincronização automática:
 * cria os eventos que faltam, completa os cards, cancela trocas de adversário e
 * promove resultados — só pela fonte oficial, sem quota. Ele roda sozinho na API
 * (ao subir e a cada `interval_hours`) **e** aqui, quando o painel monta e a
 * última execução é antiga (`isCatalogSyncStale`). O botão força na hora.
 */
export function CatalogDiscoverPanel() {
  const { start, isPending, report, error } = useCatalogDiscover();
  const mensagemDeErro = discoverErrorMessage(error);
  const queryClient = useQueryClient();
  const { data: status } = useCatalogSyncStatus();

  // Disparo automático: no máximo um por montagem do painel.
  const disparou = useRef(false);
  useEffect(() => {
    if (disparou.current || isPending || status === undefined) {
      return;
    }
    if (isCatalogSyncStale(status, new Date())) {
      disparou.current = true;
      start();
    }
  }, [status, isPending, start]);

  // A execução agendada terminou enquanto a tela estava aberta: as listas e os
  // cards podem ter mudado. O disparo pela própria tela já invalida no hook.
  const ultimoFim = status?.last_finished_at ?? null;
  const fimVisto = useRef<string | null | undefined>(undefined);
  useEffect(() => {
    if (status === undefined) {
      return;
    }
    if (fimVisto.current !== undefined && fimVisto.current !== ultimoFim) {
      void queryClient.invalidateQueries({ queryKey: queryKeys.eventsRoot() });
    }
    fimVisto.current = ultimoFim;
  }, [status, ultimoFim, queryClient]);

  const rodandoNaApi = status?.running === true && !isPending;

  return (
    <div className="mb-3 grid gap-2 rounded-lg border border-dashed border-border bg-card/50 px-4 py-3">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <span className="font-mono text-[0.7rem] uppercase tracking-widest text-muted-foreground">
          Catálogo oficial
        </span>
        <span aria-hidden="true" className="text-border">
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
          <Radar aria-hidden="true" className="size-3" />
          Sincronizar catálogo
        </button>
      </div>

      <p className="max-w-prose text-xs text-muted-foreground">
        Cria os eventos que faltam, completa os cards e promove os resultados
        lendo só a fonte oficial — nenhuma quota gasta. São dezenas de
        requisições sequenciais.
      </p>
      <p className="max-w-prose text-xs text-muted-foreground">
        Roda sozinho ao abrir o app e a cada{" "}
        {String(status?.interval_hours ?? 6)} horas.
        {status?.last_finished_at ? (
          <>
            {" "}
            Última sincronização:{" "}
            {DATA_HORA.format(new Date(status.last_finished_at))}.
          </>
        ) : null}
      </p>

      {isPending ? (
        <p role="status" className="text-xs text-muted-foreground">
          Sincronizando o catálogo…
        </p>
      ) : null}
      {rodandoNaApi ? (
        <p role="status" className="text-xs text-muted-foreground">
          A sincronização automática está rodando…
        </p>
      ) : null}

      {mensagemDeErro === null ? null : (
        <p role="status" className="text-xs text-primary">
          {mensagemDeErro}
        </p>
      )}

      {/*
        O recibo fica DENTRO do painel, diferente do relatório do `sync`, que
        precisa de um pai que sobreviva: lá a linha migra de seção e o botão
        desmonta. Aqui o painel não pertence a linha nenhuma, então o que produziu
        o relatório é o mesmo que segue na tela para exibi-lo.
      */}
      {report === null ? null : (
        <div
          role="status"
          className="grid gap-1 border-t border-border/60 pt-2"
        >
          <p className="text-sm text-foreground">
            {discoverSyncSentence(report)}
          </p>
          <p className="text-xs text-muted-foreground">
            {discoverMappedSentence(report)}
          </p>
          <p className="font-mono text-xs tabular-nums text-muted-foreground">
            {discoverCostSentence(report)}
          </p>
        </div>
      )}
    </div>
  );
}
