import { Radar } from "lucide-react";

import {
  discoverCostSentence,
  discoverErrorMessage,
  discoverMappedSentence,
} from "@/features/events/discoverReport";
import { useCatalogDiscover } from "@/features/events/useCatalogDiscover";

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
 * O que ele **não** promete: evento novo. A varredura escreve
 * `events.ufc_event_id` nos eventos já persistidos e nada mais; nem cria evento,
 * nem ingere card. A cópia nomeia exatamente isso, porque prometer o que a ação
 * não faz é a linhagem de defeito que esta SPEC nasceu para fechar.
 */
export function CatalogDiscoverPanel() {
  const { start, isPending, report, error } = useCatalogDiscover();
  const mensagemDeErro = discoverErrorMessage(error);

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
          Mapear catálogo
        </button>
      </div>

      <p className="max-w-prose text-xs text-muted-foreground">
        Casa os eventos do acervo com o catálogo oficial e grava o identificador
        que a sincronização exige. São dezenas de requisições sequenciais à
        fonte oficial, e nenhuma delas gasta quota.
      </p>

      {isPending ? (
        <p role="status" className="text-xs text-muted-foreground">
          Mapeando o catálogo…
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
        desmonta. Aqui a varredura não muda nada que as listas mostrem, então o
        painel que produziu o relatório é o mesmo que segue na tela para exibi-lo.
      */}
      {report === null ? null : (
        <div
          role="status"
          className="grid gap-1 border-t border-border/60 pt-2"
        >
          <p className="text-sm text-foreground">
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
