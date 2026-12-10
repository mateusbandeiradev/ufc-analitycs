"""Criação de evento futuro a partir do catálogo oficial -- o escritor que faltava (SPEC 012).

Irmão exato do escritor do granular, e a mesma forma de lacuna: o **leitor** existia desde a SPEC
008 (a varredura do catálogo) e **ninguém criava** ``Event`` a partir dele. Quem cria evento são
``ingestion.seed_events`` (Kaggle, carga única), ``ingestion.incremental`` e
``ingestion.cito.sync_scheduled`` -- as duas últimas custam **quota**. O
``discovery.map_official_event_ids`` só carimba ``ufc_event_id`` em evento **já persistido**.

Consequência medida em 2026-10-16: o ``UFC Fight Night: Prochazka vs. Stirling`` (oficial 1348,
Doha) está no catálogo oficial e **não existe** no acervo -- e o catálogo da Cito também não o
tem (6 itens futuros em cache, todos já persistidos), então nenhum caminho o traria. Hoje a fonte
oficial é **estritamente mais rica**, não só mais barata.

Em que o portão deste escritor está chaveado
--------------------------------------------
Esta SPEC achou **quatro** portões chaveados em existência quando a necessidade era completude --
e o quarto nasceu dentro da correção dos três primeiros. Este pergunta *"existe evento que **é**
este?"*, não *"existe evento com este nome?"*, e quando não consegue decidir **recusa** em vez de
criar. Criar é provadamente seguro numa condição só: **nenhum** candidato na janela de data.

Não é zelo teórico. Dos sete itens futuros de 2026-10-16, **dois** criariam duplicata sob um
portão chaveado no nome:

- oficial 1339 (``UFC Fight Night``, 2026-10-31) contra o persistido 810
  (``UFC Fight Night: TBD vs TBD``) -- o nome não casa e o roster cruza **1**;
- oficial 1349 (``UFC 335: Oliveira vs. Lopes``, 2026-12-12) contra o persistido 813
  (``UFC 335``) -- o nome não casa e o roster cruza **0**, porque o 813 não tem card nenhum.

Errar para o lado de **não criar** deixa o acervo incompleto, e um rerun conserta. Errar para o
outro o **corrompe**, e duplicata de evento não se desfaz com rerun -- foi o que custou
desambiguação humana no 812 (``Polymarket UFC 334``, cujo prefixo de patrocinador
``normalize_event_name`` não remove).

Criar é diferente de casar -- e a data é onde isso morde
--------------------------------------------------------
Na descoberta, fuso ausente **degrada** para a data UTC, e é seguro porque há dois mecanismos
compensatórios: a janela de candidatura de ±1 dia e a corroboração obrigatória por nome ou
roster. Ao **criar** não há nenhum dos dois: a data vai para ``events.date``, que o
``_upcoming_predicate`` compara contra ``current_date``, que a tela mostra, e que **nenhum**
escritor corrige depois. Então aqui o fuso ausente **recusa** (``UNDATABLE``).

A assimetria é a mesma tese que separa o gate do escopo no escritor do granular, e o caso é real:
o 1348 é em **Doha** e ``StartTime`` é ``2026-11-21T22:00Z``, que no fuso do Catar (+3) é **01:00
do dia 22** -- a data UTC estaria um dia atrás da local. Os dois eventos da ``ABHA Arena`` no
cache (1287 e 1348) vêm **ambos** sem fuso, então a lacuna acompanha o local e não é sorteio. O
1287 passou pela degradação da descoberta sem dano justamente porque o ``StartTime`` dele
(15:00Z) não cruza a meia-noite; o 1348 cruza.

Nenhuma flag afrouxa isso. Um limiar que se afrouxa por conveniência deixa de ser garantia.

Precedência "oficial primeiro, Cito como semente" -- e por que ela NÃO é um ``except``
---------------------------------------------------------------------------------------
``UfcOfficialContractError`` **herda** de ``UfcOfficialError`` (medido em ``dto.py``). Então um
``except UfcOfficialError`` escrito para cair na semente capturaria **também** a quebra de
contrato: ganharíamos eventos e perderíamos a notícia de que o nosso parser quebrou, pagando
quota todo mês por isso, em silêncio. Por isso este módulo **não tem manipulador nenhum** das
duas -- a política é estrutural, não depende de ordem de ``except``, e há guarda executável
disso.

As duas falhas já têm tratamento certo, e ele não é aqui:

========================== ===================== =========================================
Falha                      Onde é tratada        O que acontece
========================== ===================== =========================================
``UfcOfficialError``       ``discovery.          engolida **por id**, para a varredura de
(fora do ar, transiente)  _fetch_payload``      mais de mil ids não morrer no primeiro
                                                soluço; o id entra em ``misses``
``UfcOfficialContract      ``parse_event``,      **propaga** e aborta (RF-10) -- nasce
Error`` (a forma mudou)   fora daquele ``try``  depois do fetch, então aquele ``except``
                                                não a alcança
========================== ===================== =========================================

E a semente da Cito **não é reimplementada aqui**: ``ingestion.cito.sync_scheduled`` já cria
evento agendado a partir do catálogo dela, com o gate humano de quota (três portas). Um segundo
caminho seria duplicar capacidade auditada e, pior, torná-la acionável **sem o humano saber** --
exatamente o que o gate existe para impedir. A precedência vive na **ordem de execução** (rode
este comando; se a fonte oficial não trouxer o evento futuro, o log diz qual é o comando da
semente e que ele gasta quota), nunca num desvio automático.

O que este módulo NÃO faz
-------------------------
- **Não cria luta.** Uma responsabilidade por escritor: o card é de
  ``ufc_official.card_sync.insert_missing_bouts``, que já existe, é gratuito e roda sobre o
  **mesmo** payload. Evento sem card é estado legítimo e já tratado -- o ``UFC 335`` (persistido
  813) está assim e motivou o segundo ramo do ``_upcoming_predicate``. Fabricar luta aqui
  repetiria o defeito que ``sync_scheduled`` documenta: na criação, ``method`` nulo degrada para
  ``NO_CONTEST`` e grava como dado o rótulo que o preditivo treina.
- **Não carimba ``ufc_event_id`` em evento já persistido.** Isso é de
  ``discovery.map_official_event_ids``, que casa com dois tiers e nomeia o que não resolve. Um
  segundo escritor da mesma coluna, com critério mais pobre, divergiria dele em silêncio.
- **Não toca evento existente.** Nem nome, nem data, nem ``source``, nem ``location``.
- **Não enche lacuna histórica.** O escopo é o **futuro** (``local_date >= today``). Criar evento
  passado que falta é outro trabalho, muito mais arriscado, e não é este.
- **Não compõe ``source``.** A linha nasce ``"ufc_official"`` porque foi a fonte oficial que a
  criou; ``source`` é a origem da LINHA (CLAUDE.md).

Uso
---
``uv run python -m ingestion.ufc_official.event_sync [--cache-dir DIR]``
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.events.models import Event
from ingestion.normalize import normalize_event_name
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.client import UfcOfficialClient
from ingestion.ufc_official.discovery import CatalogScan, discover_official_catalog
from ingestion.ufc_official.matching import OfficialCatalogItem
from mma_analytics.db import SessionLocal

logger = logging.getLogger(__name__)

# ``source`` da linha que **este** módulo cria. O mesmo valor que ``card_sync`` e
# ``granular_sync`` usam para esta fonte. Nunca composto.
SOURCE = "ufc_official"

# Janela de busca de candidato, em dias. **A mesma** de
# ``cito.sync_scheduled.EVENT_DATE_TOLERANCE`` e de ``matching._EVENT_DATE_TOLERANCE``, e no
# mesmo sentido daquela (o catálogo é a âncora, a base é o destino): a data persistida e a da
# fonte divergem em até um dia de forma legítima, e procurar candidato só no dia exato acharia
# "nenhum candidato" para o mesmo evento gravado com um dia de diferença -- e aí criaria a
# duplicata que este módulo existe para não criar.
#
# Importar a constante de um dos dois daria a impressão de que mudar lá muda aqui, quando os três
# usos respondem perguntas diferentes (candidatura do casamento, get-or-create da Cito, recusa de
# criação). A duplicação do **valor** é deliberada; a do **motivo** está escrita.
_CANDIDATE_WINDOW_DAYS = 1

# Diretório default do cache em disco da varredura (o mesmo da descoberta).
_DEFAULT_CACHE_DIR = Path(".cache") / "ufc_official"


class EventSkipReason(StrEnum):
    """Por que um item do catálogo **não** virou linha nova.

    Motivos separados, nunca num balde só: cada um pede uma ação diferente de quem lê o log.
    ``ALREADY_PERSISTED`` não pede nada (é o caso comum e sadio); ``NEEDS_REVIEW`` e
    ``AMBIGUOUS`` pedem desempate humano entre o acervo e a fonte; ``UNDATABLE`` pede esperar a
    fonte publicar o fuso -- ou decidir, com os olhos abertos, pagar a quota da Cito por uma data
    local.
    """

    ALREADY_PERSISTED = "already_persisted"
    NEEDS_REVIEW = "needs_review"
    AMBIGUOUS = "ambiguous"
    UNDATABLE = "undatable"


@dataclass(frozen=True)
class EventCreationReport:
    """O que a criação escreveu -- e o que recusou, nomeado.

    ``created`` são os ``events.id`` criados, não uma contagem: é por eles que o chamador
    inspeciona o que apareceu.

    ``future_items`` é o **denominador**, e existe para que "zero criados" não seja indistinguível
    de "a fonte não devolveu nada". Com ele, uma varredura que voltou vazia (fonte fora do ar,
    cache frio) se separa de uma em que tudo já estava no acervo.

    ``skipped`` guarda o ``EventId`` **da fonte**, não o nosso: o item recusado não tem
    ``events.id``, justamente por não ter sido escrito.
    """

    created: tuple[int, ...]
    future_items: int
    skipped: tuple[tuple[str, EventSkipReason], ...]


def future_catalog_items(scan: CatalogScan, *, today: date) -> tuple[OfficialCatalogItem, ...]:
    """Itens do catálogo cuja data é **hoje ou depois**, em ordem cronológica estável.

    O corte é a **data**, não o ``Status`` da fonte, e isso é medição: o cache tem **18** payloads
    ``Upcoming`` e só **7** com data futura. Os outros 11 são retratos velhos de eventos que já
    aconteceram -- o cache guardava o provisório antes da correção de durabilidade desta SPEC --,
    e gatear por ``Status`` tentaria criar onze eventos passados.

    A fronteira é **inclusiva**: o evento de hoje ainda não aconteceu e tem de estar no acervo.
    """
    return tuple(
        sorted(
            (item for item in scan.items if item.local_date >= today),
            key=lambda item: (item.local_date, item.event_id),
        )
    )


def create_missing_events(
    session: Session, scan: CatalogScan, *, today: date, since: date | None = None
) -> EventCreationReport:
    """Cria os eventos futuros do catálogo que o acervo não tem; **não** comita.

    ``since`` estende o escopo **para trás**, até essa data: é o que a sincronização automática
    usa para pegar o evento recente que passou sem ninguém rodar a CLI (os Fight Nights 1348 e
    1352, em 2026-12-10). Sem ele, o escopo é só o futuro. O corte é do chamador porque é
    medição, não regra: a janela inteira desde 2010 criaria nove eventos antigos indevidos, e
    365 dias criam exatamente os que faltam.

    Idempotente por **estado**, como o resto da ingestão: não há flag "já criado". A segunda
    execução reencontra cada item pelo ``ufc_event_id`` que a primeira carimbou e insere zero.

    A ordem das guardas é load-bearing, e vai da evidência mais forte para a mais fraca:

    1. **``ufc_event_id`` exato** -> já está no acervo. É o que um rerun encontra, e é
       identificador externo, não palpite.
    2. **nenhum candidato na janela de ±1 dia** -> cria. É a única condição em que criar é
       provadamente seguro.
    3. **mais de um candidato com o nome normalizado igual** -> ``AMBIGUOUS``, nada é escrito.
    4. **exatamente um candidato com o nome igual** -> é o mesmo evento sob grafia vizinha;
       ``ALREADY_PERSISTED``, e o carimbo do identificador fica para a descoberta.
    5. **havia candidato e o nome não explicou nenhum** -> ``NEEDS_REVIEW``. É a guarda que
       protege o acervo, e a que dois itens reais acionam hoje.

    A trava de data (``UNDATABLE``) vem **antes** de todas: um item que não se sabe datar não
    deveria nem procurar candidato, porque a própria janela de busca dependeria da data suspeita.
    """
    itens = future_catalog_items(scan, today=today if since is None else min(since, today))
    criados: list[int] = []
    pulados: list[tuple[str, EventSkipReason]] = []

    for item in itens:
        motivo = _skip_reason(session, item)
        if motivo is not None:
            _log_skip(item, motivo)
            pulados.append((item.event_id, motivo))
            continue
        criados.append(_insert_event(session, item))

    report = EventCreationReport(
        created=tuple(criados), future_items=len(itens), skipped=tuple(pulados)
    )
    _log_report(report)
    return report


def _skip_reason(session: Session, item: OfficialCatalogItem) -> EventSkipReason | None:
    """O motivo para **não** criar este item, ou ``None`` quando criar é seguro.

    Consulta pura: nenhuma escrita, nenhum ``flush``. Ver a ordem das guardas em
    ``create_missing_events``.
    """
    if item.local_date_from_utc:
        return EventSkipReason.UNDATABLE

    por_id = session.scalars(select(Event).where(Event.ufc_event_id == item.event_id)).one_or_none()
    if por_id is not None:
        return EventSkipReason.ALREADY_PERSISTED

    candidatos = _candidates_in_window(session, item)
    if not candidatos:
        return None

    chave = normalize_event_name(item.name)
    por_nome = [evento for evento in candidatos if normalize_event_name(evento.name) == chave]
    if len(por_nome) > 1:
        return EventSkipReason.AMBIGUOUS
    if por_nome:
        return EventSkipReason.ALREADY_PERSISTED
    return EventSkipReason.NEEDS_REVIEW


def _candidates_in_window(session: Session, item: OfficialCatalogItem) -> list[Event]:
    """Eventos persistidos cuja data está a no máximo um dia da data do item.

    Consulta local, e **não** ``matching.official_event_candidates``: aquela recebe um ``Event``
    persistido como âncora e varre o catálogo em memória -- é o sentido inverso deste. A mesma
    inversão que ``cito.sync_scheduled.upsert_scheduled_event`` registra para o lado da Cito
    ("a função de lá não é reusável porque o parâmetro dela é um ``Event`` já persistido").
    """
    janela = timedelta(days=_CANDIDATE_WINDOW_DAYS)
    return list(
        session.scalars(
            select(Event)
            .where(
                Event.date >= item.local_date - janela,
                Event.date <= item.local_date + janela,
            )
            .order_by(Event.date, Event.id)
        )
    )


def _insert_event(session: Session, item: OfficialCatalogItem) -> int:
    """Insere o evento e devolve o ``events.id``. Sem luta, sem identificador da Cito.

    ``cito_slug``/``cito_event_id`` ficam **nulos**: a Cito não participou desta linha, e derivar
    slug é proibido (ADR 0005). Quem os preenche, se um dia o evento aparecer no catálogo dela, é
    ``cito.sync_catalog``.
    """
    evento = Event(
        name=item.name,
        date=item.local_date,
        location=item.location,
        ufc_event_id=item.event_id,
        source=SOURCE,
    )
    session.add(evento)
    session.flush()  # materializa o id para quem for inserir o card depois
    logger.info(
        "Evento %r (%s, eventId oficial %s) INSERIDO com source=%s (id=%d). Ele nasce **sem "
        "card**: quem o preenche é ingestion.ufc_official.card_sync, de graça, sobre o mesmo "
        "payload.",
        item.name,
        item.local_date,
        item.event_id,
        SOURCE,
        evento.id,
    )
    return evento.id


def _log_skip(item: OfficialCatalogItem, motivo: EventSkipReason) -> None:
    """Emite o motivo da recusa com o contexto que a torna acionável."""
    if motivo is EventSkipReason.ALREADY_PERSISTED:
        logger.debug(
            "Item %s (%r, %s) já está no acervo; nada a criar.",
            item.event_id,
            item.name,
            item.local_date,
        )
        return
    if motivo is EventSkipReason.UNDATABLE:
        logger.warning(
            "Item %s (%r) NÃO criado: a fonte não publica 'TimeZone' para ele, e a data que "
            "sobraria é a UTC de 'StartTime' -- que pode estar um dia atrás da local (o caso "
            "medido é Doha, 22:00Z = 01:00 do dia seguinte). Na descoberta essa degradação é "
            "segura, porque a janela de ±1 dia e a corroboração a absorvem; aqui a data iria "
            "para events.date, que ninguém corrige depois. Quando a fonte publicar o fuso, uma "
            "nova execução cria o evento sozinha.",
            item.event_id,
            item.name,
        )
        return
    logger.warning(
        "Item %s (%r, %s) NÃO criado (%s): há evento persistido a até %d dia da data dele que o "
        "nome não explica. Criar às cegas duplicaria o evento, e duplicata não se desfaz com "
        "rerun -- o desempate é humano. Rode ingestion.ufc_official.discovery (gratuito): o "
        "tier de roster dele costuma resolver o que o nome não resolve.",
        item.event_id,
        item.name,
        item.local_date,
        motivo.value,
        _CANDIDATE_WINDOW_DAYS,
    )


def _log_report(report: EventCreationReport) -> None:
    """Resumo da execução. O ponteiro para a semente da Cito fica na CLI (``main``)."""
    logger.info(
        "Criação de evento pelo catálogo oficial (source=%s): %d evento(s) criado(s) de %d item "
        "futuro(s) considerado(s); %d recusado(s). Custo zero de quota.",
        SOURCE,
        len(report.created),
        report.future_items,
        len(report.skipped),
    )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Interpreta os argumentos de linha de comando da criação de evento."""
    parser = argparse.ArgumentParser(
        description=(
            "Cria os eventos FUTUROS do catálogo oficial da UFC que o acervo não tem. Custo "
            "zero de quota: a fonte é gratuita e não autenticada. Não cria luta (o card é de "
            "ingestion.ufc_official.card_sync) e nunca cria evento cuja data sairia da UTC."
        ),
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=_DEFAULT_CACHE_DIR,
        help="Diretório do cache em disco da varredura (o mesmo da descoberta).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """``python -m ingestion.ufc_official.event_sync [--cache-dir DIR]``.

    **Sem gate de quota**: o ``--confirmar-gasto-de-quota`` protege o free tier da Cito, e este
    caminho não a toca. Commita só no sucesso.

    A data corrente vem de ``datetime.now(UTC).date()`` -- ``date.today()`` é proibido (DTZ011).
    Ela é **injetada** em ``create_missing_events`` em vez de lida lá dentro, para que o teste
    não dependa do calendário da máquina.
    """
    logging.basicConfig(level=logging.INFO)
    args = _parse_args(argv)
    with SessionLocal() as session:
        report = create_missing_events(
            session,
            discover_official_catalog(UfcOfficialClient(), OfficialEventCache(args.cache_dir)),
            today=datetime.now(UTC).date(),
        )
        session.commit()
    # O ponteiro para a semente vive só na CLI: a sincronização automática da API chama
    # ``create_missing_events`` a cada 6 horas, e repetir ali uma sugestão de gastar quota seria
    # ruído -- ou convite.
    if not report.future_items:
        logger.warning(
            "A varredura não trouxe NENHUM evento futuro, e nada foi criado. Ou o cache está "
            "frio e a fonte oficial está inalcançável, ou o catálogo mudou de forma. A semente "
            "da Cito é 'python -m ingestion.cito.sync_scheduled --confirmar-gasto-de-quota' -- "
            "ela GASTA QUOTA do free tier de 500/mês e passa pelo gate humano, então é decisão "
            "sua, nunca desvio automático deste comando."
        )


if __name__ == "__main__":
    main()
