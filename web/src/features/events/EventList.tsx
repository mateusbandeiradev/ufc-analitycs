import { useState, type ReactNode } from "react";

import {
  AlertTriangle,
  CalendarDays,
  ChevronRight,
  MapPin,
  RefreshCcw,
} from "lucide-react";
import { Link } from "react-router";

import type { EventOut, EventSyncReportOut } from "@/api/schema";
import { Card } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { CatalogDiscoverPanel } from "@/features/events/CatalogDiscoverPanel";
import { EventSyncButton } from "@/features/events/EventSyncButton";
import { EventSyncReportNotice } from "@/features/events/EventSyncReportNotice";
import { isAwaitingSync, todayIsoDate } from "@/features/events/syncStatus";
import { formatIsoDate } from "@/lib/format";

/**
 * Qual das duas listas de evento esta é. Controla **duas** coisas e nada mais:
 * a cópia do estado vazio e a faixa de sincronização nas linhas de `upcoming`
 * cuja data já passou. Não decide modo de página nenhum.
 */
export type EventListVariant = "past" | "upcoming";

interface EventListProps {
  events: EventOut[];
  variant: EventListVariant;
  isPending: boolean;
  isError: boolean;
  /**
   * Data de hoje como `YYYY-MM-DD`, injetável para o teste não depender do
   * relógio. O padrão é o dia corrente, que é o que a tela quer.
   */
  today?: string;
}

/**
 * Renderiza os quatro estados observáveis de uma lista de eventos a partir de
 * props: carregamento (skeleton), erro (mensagem legível), vazio (cópia por
 * variante) e sucesso. Sem lógica de servidor aqui — os dados vêm do hook via a
 * página.
 */
export function EventList({
  events,
  variant,
  isPending,
  isError,
  today = todayIsoDate(),
}: EventListProps) {
  const [sincronizado, setSincronizado] = useState<{
    report: EventSyncReportOut;
    eventName: string;
  } | null>(null);

  if (isPending) {
    return (
      <div
        data-testid="events-loading"
        aria-busy="true"
        aria-label="Carregando eventos"
        className="grid gap-3"
      >
        {Array.from({ length: 4 }).map((_, index) => (
          <Skeleton key={index} className="h-20 w-full" />
        ))}
      </div>
    );
  }

  if (isError) {
    return (
      <StatusMessage
        icon={<AlertTriangle className="size-6 text-primary" />}
        title="Não foi possível carregar os eventos"
        description="A API não respondeu como esperado. Tente novamente em instantes."
      />
    );
  }

  return (
    <>
      {/*
        A varredura de catálogo vive acima da lista de "Próximos" e fora do ramo
        de lista vazia: ela é a única ação possível para o evento por vir sem
        identificador na fonte — que não tem botão de sincronizar, porque a data
        não passou — e também é o que o estado vazio antes se limitava a
        declarar.

        É por SEÇÃO, nunca por linha: uma execução mapeia todos os pendentes da
        janela, e dois gatilhos na mesma tela convidariam a duas varreduras
        simultâneas de dezenas de requisições. Em "Realizados" não aparece:
        aqueles eventos já foram sincronizados ou nunca precisarão.
      */}
      {variant === "upcoming" ? <CatalogDiscoverPanel /> : null}
      {/* O relatório é ANCORADO AQUI, acima da lista e FORA do ramo de lista
          vazia: no sucesso a linha migra para "Realizados" e o botão desmonta
          junto, levando consigo qualquer aviso que vivesse dentro dele — e, se a
          linha era a única da seção, a lista some inteira e o estado vazio
          assume. O recibo precisa sobreviver às duas coisas, porque é ele que
          declara o gasto de quota. */}
      {sincronizado === null ? null : (
        <div className="mb-3">
          <EventSyncReportNotice
            eventName={sincronizado.eventName}
            report={sincronizado.report}
          />
        </div>
      )}
      {events.length === 0 ? (
        <EmptyMessage variant={variant} />
      ) : (
        <ul
          aria-label={
            variant === "past" ? "Eventos realizados" : "Próximos eventos"
          }
          className="grid gap-3"
        >
          {events.map((event) => (
            <EventRow
              key={event.id}
              event={event}
              awaitingSync={
                variant === "upcoming" && isAwaitingSync(event.date, today)
              }
              onSynced={(report) => {
                setSincronizado({ report, eventName: event.name });
              }}
            />
          ))}
        </ul>
      )}
    </>
  );
}

/** Seção sem nenhum evento, com a cópia da variante. */
function EmptyMessage({ variant }: { variant: EventListVariant }) {
  return variant === "upcoming" ? (
    // Nunca bloco vazio e mudo: ausência de evento por vir é um fato sobre a
    // sincronização do catálogo, não sobre o acervo — que tem 30 anos de UFC.
    <StatusMessage
      icon={<RefreshCcw className="size-6 text-belt-gold" />}
      title="Catálogo dessincronizado"
      description="Nenhum evento por vir no acervo. A ingestão do próximo card ainda não rodou."
    />
  ) : (
    <StatusMessage
      icon={<CalendarDays className="size-6 text-muted-foreground" />}
      title="Nenhum evento encontrado"
      description="Não há eventos realizados nesta parte do acervo."
    />
  );
}

/**
 * Entrada do arquivo de eventos: faixa lateral no ouro do cinturão (identidade
 * do evento, distinta do vermelho do lutador), nome em destaque, a data em
 * monoespaçada dourada e o local com marcador. A linha inteira é clicável e a
 * seta convida a abrir o card, respeitando `prefers-reduced-motion`.
 */
function EventRow({
  event,
  awaitingSync,
  onSynced,
}: {
  event: EventOut;
  awaitingSync: boolean;
  onSynced: (report: EventSyncReportOut) => void;
}) {
  return (
    <li aria-label={event.name} className="grid gap-1.5">
      <Link
        to={`/events/${String(event.id)}`}
        className="group block rounded-lg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background"
      >
        <Card className="relative flex items-center gap-4 overflow-hidden p-4 pl-5 transition-colors motion-reduce:transition-none group-hover:border-primary/60">
          {/* Faixa do cinturão — identidade do evento. */}
          <span
            aria-hidden="true"
            className="absolute inset-y-0 left-0 w-1 bg-belt-gold/70"
          />
          <div className="min-w-0 flex-1">
            <h3 className="truncate font-display text-lg font-semibold uppercase tracking-wide transition-colors motion-reduce:transition-none group-hover:text-primary">
              {event.name}
            </h3>
            <p className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs uppercase tracking-wide">
              <span className="inline-flex items-center gap-1.5 font-mono tabular-nums text-belt-gold">
                <CalendarDays aria-hidden="true" className="size-3.5" />
                {formatIsoDate(event.date)}
              </span>
              {event.location ? (
                <span className="inline-flex items-center gap-1 text-muted-foreground">
                  <MapPin aria-hidden="true" className="size-3.5" />
                  {event.location}
                </span>
              ) : null}
            </p>
          </div>
          <ChevronRight
            aria-hidden="true"
            className="size-5 shrink-0 text-muted-foreground/40 transition-transform motion-reduce:transition-none group-hover:translate-x-0.5 group-hover:text-primary"
          />
        </Card>
      </Link>
      {/*
        A faixa de sincronização é IRMÃ do `<Link>`, dentro do mesmo `<li>`:
        `<button>` dentro de `<a>` é HTML inválido, e o clique borbulharia para a
        navegação. A faixa também não contém link nenhum, para a linha seguir
        tendo um só.
      */}
      {awaitingSync ? (
        <EventSyncButton eventId={event.id} onSynced={onSynced} />
      ) : null}
    </li>
  );
}

function StatusMessage({
  icon,
  title,
  description,
}: {
  icon: ReactNode;
  title: string;
  description: string;
}) {
  return (
    <div
      role="status"
      className="flex flex-col items-center justify-center gap-2 rounded-lg border border-dashed border-border bg-card/50 px-6 py-12 text-center"
    >
      {icon}
      <p className="font-display text-lg font-semibold uppercase tracking-wide">
        {title}
      </p>
      <p className="max-w-sm text-sm text-muted-foreground">{description}</p>
    </div>
  );
}
