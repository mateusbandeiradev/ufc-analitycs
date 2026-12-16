"""Varredura do catálogo oficial e mapeamento de ``events.ufc_event_id`` (SPEC 008, Slice 02).

Resolve, para cada evento **já persistido** da janela (2010-03-21 em diante), qual é o seu
``EventId`` na API oficial da UFC, e emite o relatório de cobertura com a ambiguidade contada e
os eventos problemáticos **nomeados**.

Estratégia de descoberta incremental (decisão em aberto nº 2 da SPEC 008)
=========================================================================

**O problema.** Os ``eventId`` da fonte são **estáveis** (reconferidos idênticos após uma hora)
mas **não são ordenados por data do evento**: a varredura devolveu eventos de 1993 a 2026 fora
de ordem cronológica. Logo, a descoberta incremental **não pode** assumir "buscar ids acima do
último evento processado por data", nem inferir "id alto implica evento recente".

**A decisão.** Catálogo local materializado por varredura de id, com cache em disco por
``eventId`` e **fronteira crescente**:

1. **O catálogo é a varredura.** A fonte não expõe endpoint de listagem; o catálogo é construído
   buscando ``/api/v3/event/live/{eventId}.json`` id a id.
2. **Cada sucesso é gravado cru em disco**, um arquivo por id
   (``.cache/ufc_official/event_live_{id}.json``). A varredura completa acontece **uma vez**;
   execuções seguintes leem o cache.
3. **A execução incremental busca na rede apenas** (a) os ids **ausentes do cache** dentro do
   intervalo já conhecido (os buracos) e (b) a **fronteira**: ids acima do maior id conhecido,
   avançando até acumular ``FRONTIER_MISS_STREAK`` ausências consecutivas. É o que satisfaz o
   RF-09 -- um evento novo custa dezenas de requisições, não ~1.300.
4. **Por que a fronteira por id funciona apesar da não-ordenação.** A não-ordenação é entre
   ``eventId`` e **data do evento** (o histórico foi carregado em bloco e eventos futuros são
   cadastrados fora de ordem cronológica). A alocação do id, porém, é monotônica no **momento de
   criação do registro**, então um evento recém-anunciado recebe id acima do máximo conhecido. A
   fronteira é ancorada no **maior id já visto**, nunca na data do último evento ingerido -- que
   é exatamente a inferência que a não-ordenação proíbe.
5. **Ausência não é cacheada, e o provisório tampouco.** Um id que hoje não existe pode existir
   amanhã; gravar a ausência congelaria o buraco. Pela mesma tese, evento ``Upcoming`` não vai
   para o disco: gravá-lo congelaria o **retrato** de um card que ainda enche (ver
   ``cache.OfficialEventCache`` e ``dto.is_durable_event_payload``). Re-sondar buracos e
   provisórios é irrelevante em custo (fonte gratuita, sem quota). A fronteira continua ancorada
   em ``known_ids`` -- que mede **exploração do espaço de ids**, não frescor de conteúdo, e por
   isso não aplica o predicado de durabilidade.
6. **A premissa da fronteira é falsificável e o alarme é o relatório.** Se a alocação de id
   deixar de ser monotônica na criação, a contagem de eventos da janela sem ``ufc_event_id``
   sobe entre execuções. A revarredura completa não precisa de flag: basta apagar o diretório de
   cache (``rm -rf .cache/ufc_official``).
7. **Sem gate humano de quota.** A fonte é gratuita, sem autenticação e sem rate limit
   observado -- o gate ``--confirmar-gasto-de-quota`` da Cito **não** se aplica aqui, e a sua
   ausência é deliberada, não esquecimento. A varredura é **sequencial**, sem paralelismo, para
   não parecer abuso da origem.

**Alternativas descartadas.** (a) "Buscar acima do último id" ancorado no último evento
*ingerido*: quebra pela não-ordenação por data. (b) Revarredura completa a cada execução: viola
o RF-09 e desperdiça ~1.300 requisições por um punhado de eventos novos. (c) Persistir o
catálogo inteiro no banco: criaria tabela para dado que só serve de índice intermediário, sem
consumidor a jusante.

Dois tiers de casamento (Sprint 008-08)
=======================================
O tier de **nome normalizado** resolve a grande maioria dos eventos. Para os que sobram por
divergência de grafia -- herança do ``gap_sync`` do M6, que criou o evento pelo catálogo da
Cito quando ele ainda estava agendado, antes de o nome final existir --, entra o tier de
**roster**: a interseção entre os lutadores do card já persistido (``persisted_rosters``) e os
do card oficial (``OfficialCatalogItem.fighter_names``). Ele só é consultado quando o tier de
nome não resolve, e o relatório nomeia um a um os eventos que ele recuperou, por ser o tier de
confiança menor. O roster **não custa requisição**: sai do payload que o cache já guarda.

Ausência na fonte é 200 com envelope vazio
==========================================
A fonte **não** responde 404 para id inexistente: devolve **HTTP 200** com
``{"LiveEventDetail": {}}`` (medido nos ids 0, 1344, 1345, 1350, 1400, 2000, 5000 e 99999).
Por isso a varredura consulta ``is_absent_event_payload`` **antes** de validar: sem essa
distinção, o primeiro id acima da fronteira derrubaria a execução como se a fonte tivesse
quebrado o contrato. Quebra de contrato de verdade (``UfcOfficialContractError``) continua
falhando alto e não é capturada aqui (RF-10).
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from itertools import count
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.bouts.models import Bout, BoutFighter
from apps.events.models import Event
from apps.fighters.models import Fighter
from ingestion.normalize import normalize_name
from ingestion.ufc_official import OFFICIAL_WINDOW_START
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.client import UfcOfficialClient
from ingestion.ufc_official.dto import (
    UfcOfficialError,
    UfcOfficialEvent,
    is_absent_event_payload,
    is_durable_event_payload,
    parse_event,
)
from ingestion.ufc_official.matching import (
    AmbiguousOfficialEventMatchError,
    OfficialCatalogItem,
    official_event_candidates,
    resolve_official_event_match,
)
from mma_analytics.db import SessionLocal

logger = logging.getLogger(__name__)

# Ausências consecutivas que encerram a fronteira. A fonte responde 200 com envelope vazio para
# QUALQUER id (inclusive 99999), então sem um critério de parada a varredura não terminaria.
# Vinte e cinco é folga sobre os buracos observados no intervalo real e custa 25 requisições por
# execução incremental -- ordens de grandeza abaixo das ~1.300 de uma revarredura.
FRONTIER_MISS_STREAK = 25

# ``OrganizationId`` do UFC no payload oficial. A fonte cobre PRIDE (2), WEC (3), Strikeforce
# (4), DREAM (8), K-1 (9), Gladiator FC (33), DWCS (67) e Road to UFC (68) -- 42% de uma amostra
# de 85 eventos sondada em 2026-09-01 não era do UFC. O escopo do projeto é só UFC, e as fases de
# promoção (travadas em 2026-08-31) mantêm DWCS e Road to UFC para depois.
#
# O filtro é EXATO porque a promoção é campo de primeira classe do payload -- diferente do filtro
# da Cito (``is_ufc_catalog_item``), que precisa excluir marcadores no slug por não ter esse
# campo. E ele acontece ANTES do cálculo da data local, o que não é detalhe: o id 380
# (``Gladiator FC - Day 2``, de 2004) vem com ``TimeZone`` nulo, e calcular a data antes de
# filtrar derrubava a varredura inteira num evento que nem nos interessa.
UFC_ORGANIZATION_ID = 1

# Diretório default do cache em disco da varredura (padrão do ``.cache/`` do M5/M6).
_DEFAULT_CACHE_DIR = Path(".cache") / "ufc_official"


@dataclass(frozen=True)
class CatalogScan:
    """Resultado da varredura: os itens do catálogo e o custo que eles tiveram.

    ``highest_id`` é a âncora da fronteira da **próxima** execução e, no relatório, o alarme de
    uma varredura fria truncada: se ele ficar muito abaixo do intervalo conhecido da fonte, o
    intervalo tem um buraco maior que ``FRONTIER_MISS_STREAK``.

    ``utc_dated`` são os eventos **do UFC** que a fonte não sabe datar (``TimeZone`` nulo).
    Desde 2026-10-16 eles **entram** no catálogo com a data **UTC** de ``StartTime``, e este
    conjunto os nomeia. Antes eram descartados, e o campo se chamava ``undatable`` -- o nome
    mudou porque "indatável" passou a ser falso, e campo com nome falso é a própria família de
    defeito que esta sessão passou consertando.
    """

    items: tuple[OfficialCatalogItem, ...]
    fetched: int
    cache_hits: int
    misses: int
    highest_id: int
    discarded_other_promotions: int
    utc_dated: tuple[tuple[int, str], ...]


class NameAlignRefusal(StrEnum):
    """Por que o nome de um evento casado **não** foi alinhado ao da fonte oficial.

    Motivos separados, nunca num balde só: cada um pede uma ação diferente de quem lê o log.
    ``FROZEN_SNAPSHOT`` pede esperar (ou rodar com rede, que rebusca sozinho);
    ``SEEDED_FROM_KAGGLE`` não pede nada -- é política, e permanente enquanto o seed chavear
    pelo nome; ``NAME_COLLISION`` pede desempate humano entre dois eventos da mesma data.
    """

    FROZEN_SNAPSHOT = "frozen_snapshot"
    SEEDED_FROM_KAGGLE = "seeded_from_kaggle"
    NAME_COLLISION = "name_collision"


@dataclass(frozen=True)
class EventRename:
    """Uma renomeação de evento, com o nome **antes** e **depois**.

    ``refusal`` é ``None`` em toda entrada de ``DiscoveryReport.renamed`` (foi aplicada) e está
    sempre preenchido em toda entrada de ``rename_refused``. As duas listas vivem separadas no
    relatório porque respondem perguntas diferentes -- "o que mudou no acervo?" e "o que a fonte
    queria mudar e nós recusamos?" --, e colapsá-las esconderia a segunda, que é a acionável.
    """

    event_id: int
    before: str
    after: str
    refusal: NameAlignRefusal | None = None


@dataclass(frozen=True)
class DiscoveryReport:
    """Cobertura do mapeamento: o que casou, o que não casou e **por quê**.

    As três listas guardam ``(event_id, name)`` porque uma contagem sozinha não é acionável --
    quem lê o relatório precisa saber *quais* eventos inspecionar.

    ``needs_review`` e ``unmatched`` são diagnósticos diferentes de propósito: o primeiro é
    divergência de grafia (havia candidato na janela de data, nenhum corroborou por nome) e o
    segundo é ausência na fonte (nenhum candidato). Colapsá-los esconderia qual dos dois
    problemas a cobertura tem.

    ``utc_dated`` vem da varredura e não é uma categoria dos **nossos** eventos: são eventos do
    UFC que a **fonte** não sabe datar e que entraram no catálogo pela data UTC.
    ``matched_with_utc_date`` é o lado de cá da mesma história -- quais dos **nossos** eventos
    casaram com um desses itens. Os dois existem porque respondem perguntas diferentes, e
    porque degradar em silêncio trocaria um defeito ruidoso (o descarte, que gritava no log)
    por um calado.
    """

    catalog_items: int
    discarded_other_promotions: int
    fetched: int
    cache_hits: int
    matched_by_name: int
    # Nomeado, não só contado (Sprint 008-08): o tier de nome é o de alta confiança e são
    # centenas de eventos -- nomeá-los todos viraria ruído. O de roster é corroboração indireta
    # e chega a um punhado de eventos; cada um precisa ser inspecionável pelo nome.
    matched_by_roster: tuple[tuple[int, str], ...]
    # Nossos eventos que casaram com um item cuja data veio da UTC (a fonte omitiu o fuso).
    # Ortogonal ao tier: um evento pode estar aqui **e** em ``matched_by_roster``, porque os dois
    # descrevem coisas diferentes -- a procedência da data e o critério da corroboração.
    matched_with_utc_date: tuple[tuple[int, str], ...]
    needs_review: tuple[tuple[int, str], ...]
    unmatched: tuple[tuple[int, str], ...]
    ambiguous: tuple[tuple[int, str], ...]
    utc_dated: tuple[tuple[int, str], ...]
    # Nomes alinhados ao da autoridade nesta execução, e os que foram recusados com o motivo.
    # Ortogonais ao casamento: só evento **casado** chega a ser considerado, e um nome recusado
    # não impede o ``ufc_event_id`` de ser escrito.
    renamed: tuple[EventRename, ...]
    rename_refused: tuple[EventRename, ...]

    @property
    def matched(self) -> int:
        """Eventos que ganharam identificador, somando os dois tiers."""
        return self.matched_by_name + len(self.matched_by_roster)

    @property
    def total(self) -> int:
        """Eventos persistidos **da janela** considerados na execução."""
        return self.matched + len(self.needs_review) + len(self.unmatched) + len(self.ambiguous)

    @property
    def coverage(self) -> float:
        """Fração de eventos casados; janela sem evento -> ``0.0`` (sem divisão por zero)."""
        return self.matched / self.total if self.total else 0.0


def select_window_events(session: Session) -> list[Event]:
    """Eventos persistidos de ``OFFICIAL_WINDOW_START`` em diante, em ordem ``(date, id)``.

    Guarda **única** da janela da RF-03: nada a jusante repete o filtro. Duas guardas para a
    mesma regra escondem qual delas de fato protege -- e a que sobra, quando uma é removida por
    engano, costuma ser a que não estava protegendo.
    """
    statement = (
        select(Event).where(Event.date >= OFFICIAL_WINDOW_START).order_by(Event.date, Event.id)
    )
    return list(session.scalars(statement))


def persisted_rosters(session: Session, events: Sequence[Event]) -> dict[int, frozenset[str]]:
    """``event_id -> {nome normalizado dos lutadores do card persistido}``, em UMA consulta.

    É o lado **nosso** da interseção do tier de roster; o lado da fonte é ``fighter_names`` do
    item de catálogo, projetado com a mesma ``normalize_name``. Evento sem canto persistido não
    aparece no mapa (chave ausente, nunca conjunto vazio gravado): o default fica num lugar só,
    em quem consome.

    Escopada pelos eventos que ``select_window_events`` já selecionou -- a janela da RF-03 tem
    guarda **única**, e repeti-la aqui esconderia qual das duas de fato protege. Uma consulta
    por evento seria N+1 sobre os ~641 eventos da janela a cada execução.

    **Não filtra ``bouts.status``, e isso é decisão ativa** (M9, RF-07), não omissão: o roster
    de um evento agendado é insumo legítimo do casamento por interseção (tier 2 do M7) -- o
    card futuro é exatamente o conjunto de nomes que a fonte publica antes do evento. Filtrar
    aqui empobreceria a interseção justamente no caso em que ela é mais necessária. Fixado por
    ``tests/ingestion/test_guarda_de_luta_agendada.py``.
    """
    rows = session.execute(
        select(Bout.event_id, Fighter.name_normalized)
        .join(BoutFighter, BoutFighter.bout_id == Bout.id)
        .join(Fighter, Fighter.id == BoutFighter.fighter_id)
        .where(Bout.event_id.in_([event.id for event in events]))
    ).all()

    by_event: dict[int, set[str]] = {}
    for event_id, name_normalized in rows:
        by_event.setdefault(event_id, set()).add(name_normalized)
    return {event_id: frozenset(names) for event_id, names in by_event.items()}


def _fetch_payload(client: UfcOfficialClient | None, event_id: int) -> object | None:
    """Busca o payload cru de um id; ``None`` quando o id não existe ou a busca falha.

    É **aqui** que a ausência vira ``None``, antes do cache: a fonte responde 200 com envelope
    vazio para id inexistente, e deixar esse corpo chegar ao disco congelaria o buraco -- o id
    passaria a ser "conhecido" e nunca mais seria re-sondado.

    ``client=None`` é o **modo offline**: nada é buscado e o catálogo passa a ser exatamente o
    que já está no cache. ``UfcOfficialError`` (HTTP não-200, rede, corpo não-JSON) também vira
    ausência: a varredura passa por mais de mil ids e não pode morrer no primeiro soluço da
    origem. Quebra de contrato **não** passa por aqui -- ela nasce na validação, depois, e
    falha alto (RF-10).
    """
    if client is None:
        return None
    try:
        payload = client.fetch_event_payload(event_id)
    except UfcOfficialError as exc:
        logger.warning("Id %d pulado (falha transitória na fonte): %s", event_id, exc)
        return None
    return None if is_absent_event_payload(payload) else payload


def discover_official_catalog(
    client: UfcOfficialClient | None, cache: OfficialEventCache
) -> CatalogScan:
    """Varre os ids: buracos do intervalo conhecido + fronteira até a sequência de ausências.

    Sequencial e sem paralelismo, por educação com a origem. O cache decide o que custa rede;
    esta função decide **quais ids** consultar (ver a estratégia na docstring do módulo).
    """
    known = cache.known_ids()
    highest_known = max(known, default=0)

    items: list[OfficialCatalogItem] = []
    utc_dated: list[tuple[int, str]] = []
    fetched = 0
    cache_hits = 0
    misses = 0
    discarded = 0
    highest_id = 0
    miss_streak = 0

    for event_id in count(1):
        if event_id > highest_known and miss_streak >= FRONTIER_MISS_STREAK:
            break

        payload, cache_hit = cache.get_or_fetch(
            event_id,
            lambda id_alvo: _fetch_payload(client, id_alvo),
            is_durable=is_durable_event_payload,
        )
        if payload is None:
            misses += 1
            miss_streak += 1
            continue

        if cache_hit:
            cache_hits += 1
        else:
            fetched += 1
        miss_streak = 0
        highest_id = event_id

        # Único ponto da varredura que conhece a forma do payload. A ordem das duas guardas é
        # load-bearing: a promoção é checada ANTES da data, porque há evento fora do escopo sem
        # ``TimeZone`` na fonte (id 380) e não há razão para datar um evento que nem nos
        # interessa -- nem por degradação.
        event = parse_event(payload, event_id=event_id)
        if event.organization.organization_id != UFC_ORGANIZATION_ID:
            discarded += 1
            continue
        local_date, from_utc = _catalog_date(event)
        if from_utc:
            utc_dated.append((event_id, event.name))
        items.append(
            OfficialCatalogItem(
                event_id=str(event.event_id),
                name=event.name,
                local_date=local_date,
                fighter_names=frozenset(
                    normalize_name(f"{fighter.name.first_name} {fighter.name.last_name}")
                    for fight in event.fight_card
                    for fighter in fight.fighters
                ),
                local_date_from_utc=from_utc,
                from_frozen_snapshot=cache_hit and not is_durable_event_payload(payload),
                location=event.location_text,
            )
        )

    logger.info(
        "Varredura do catálogo oficial: %d eventos do UFC (%d do cache, %d baixados), "
        "%d descartados de outras promoções, %d ids ausentes, maior id visto=%d",
        len(items),
        cache_hits,
        fetched,
        discarded,
        misses,
        highest_id,
    )
    for event_id, name in utc_dated:
        logger.warning(
            "Evento %r (eventId %d) do UFC entrou no catálogo com a data **UTC**: a fonte não "
            "traz 'TimeZone' para ele. O erro máximo é de um dia, que a janela de candidatura "
            "do casamento (±1 dia) absorve, e a corroboração por nome ou roster segue "
            "obrigatória -- nada casa só por data. Medido em 1.347 payloads (2026-10-16): 4 "
            "eventos do UFC, ids 1069, 1171, 1287 e 1348.",
            name,
            event_id,
        )
    return CatalogScan(
        items=tuple(items),
        fetched=fetched,
        cache_hits=cache_hits,
        misses=misses,
        highest_id=highest_id,
        discarded_other_promotions=discarded,
        utc_dated=tuple(utc_dated),
    )


def _catalog_date(event: UfcOfficialEvent) -> tuple[date, bool]:
    """A data do item de catálogo e se ela veio da **UTC**: ``(data, degradada)``.

    Caminho normal: ``event.local_date``, o instante de ``StartTime`` sob o fuso de ``TimeZone``.
    Quando a fonte **omite** o fuso (4 eventos do UFC em 1.347 payloads, medido em 2026-10-16),
    degrada para a data UTC em vez de descartar o evento.

    Por que degradar é seguro aqui -- e **só** aqui
    -----------------------------------------------
    1. O erro máximo entre a data UTC e a data local do mesmo instante é **exatamente um dia**
       (fusos de -12:00 a +14:00), e ``matching._EVENT_DATE_TOLERANCE`` é ``±1 dia``. O item
       degradado nunca cai fora da janela de candidatura **por causa da degradação**.
    2. Candidatura não é casamento. O tier de nome ou o de roster (``>= 4`` lutadores em comum)
       tem de corroborar, e candidato único sem corroboração é **recusado** de propósito. É a
       corroboração que protege, não a tolerância.
    3. A janela da **RF-03** não é decidida por esta data: ``select_window_events`` a decide
       sobre ``events.date``, o lado persistido, e é a guarda única dela. Um evento persistido
       fora da janela nunca chega a ser considerado, então a degradação não pode arrastar nada
       para dentro dela. Esta era a razão que a política anterior dava para descartar -- e ela
       não vale neste caminho.

    Por isso a degradação mora **na descoberta** e não em ``UfcOfficialEvent.local_date``, que
    segue levantando: o DTO é a borda tipada e o seu trabalho é dizer o que a fonte diz, e para
    estes eventos ela diz "não sei o fuso". Devolver dali uma data que a fonte não publica
    fabricaria fato na borda e exportaria para todo consumidor futuro uma garantia que só este
    caminho oferece (a janela e a corroboração).

    O limite, declarado: se a data persistida e a local verdadeira já divergirem um dia -- a
    divergência residual entre fontes que a tolerância existe para absorver --, a degradação soma
    o seu e o evento **segue** sem casar. Ela nunca é pior que o descarte, que nunca casa; só
    pode deixar de recuperar. Medido nos 3 eventos reais: a data UTC coincide com a persistida
    nos três.
    """
    if event.time_zone is None:
        return event.start_time.date(), True
    return event.local_date, False


def _assign_if_changed(event: Event, item: OfficialCatalogItem) -> None:
    """Escreve o identificador só quando o valor muda -- rerun não produz UPDATE (CA-05)."""
    if event.ufc_event_id != item.event_id:
        event.ufc_event_id = item.event_id


# ``source`` da linha cujo nome **não** é realinhável: o seed do Kaggle chaveia o get-or-create
# em ``(name, date)`` EXATA (``seed_events.load_events``) e o CSV não traz identificador nenhum
# de reserva -- o nome é a única chave que o criador daquela linha possui.
_SOURCE_SEM_IDENTIFICADOR = "kaggle"


def names_in_use(session: Session) -> dict[tuple[str, date], int]:
    """``(name, date) -> event_id`` de **todos** os eventos: a chave que o banco torna única.

    Uma consulta, materializada **fora** do laço do mapeamento. Cobre o acervo inteiro, não só a
    janela: a unicidade de ``uq_event_name_date`` não conhece janela, e um evento de fora dela na
    mesma data ocuparia a chave do mesmo jeito.
    """
    return {
        (name, event_date): event_id
        for event_id, name, event_date in session.execute(select(Event.id, Event.name, Event.date))
    }


def _align_event_name(
    event: Event, item: OfficialCatalogItem, *, in_use: dict[tuple[str, date], int]
) -> EventRename | None:
    """Alinha ``event.name`` ao nome da autoridade; devolve a mudança, a recusa, ou ``None``.

    ``None`` significa "nada a fazer": os nomes já coincidem. Não é mudança, não vai para o
    relatório e **não** produz ``UPDATE`` -- é a mesma disciplina de ``_assign_if_changed``, e é
    o que torna o rerun gratuito também aqui.

    Os três portões, e em que cada um está chaveado
    -----------------------------------------------
    A pergunta não é *"o nome difere?"* -- é *"escrever este nome é seguro e melhor?"*. Os três
    recusam por razões **mecânicas**, nunca por juízo sobre a qualidade do rótulo:

    1. **A linha veio do seed do Kaggle** (``SEEDED_FROM_KAGGLE``). A regra é "só realinho nome
       em que o get-or-create do criador não depende". O do Kaggle depende: chaveia em
       ``(name, date)`` exata, sem identificador de reserva no CSV, então um re-seed inseriria
       duplicata do evento **e de todas as lutas dele** (``upsert_bout`` chaveia em
       ``(event_id, par)``, e um ``event_id`` novo parte de índice vazio). Irrecuperável contra
       cosmético. Os criadores que **não** dependem do nome foram conferidos um a um:
       ``cito.sync_scheduled.upsert_scheduled_event`` e ``cito.gap_sync.select_gap_events``
       buscam por identificador exato antes do nome, e ``incremental.upsert_event`` passou a
       fazê-lo nesta mesma sprint -- era defeito latente, com o identificador à mão e sem uso.
    2. **O nome veio de retrato congelado** (``FROZEN_SNAPSHOT``). Payload ``Upcoming`` servido
       do disco é o card de quando o arquivo foi escrito, não o de hoje: o do evento oficial 1339
       diz ``'UFC Fight Night'`` enquanto a fonte publica ``'UFC Fight Night: Moicano vs.
       Nolan'``. Escrever o congelado é pior que não escrever por **duas** razões, e a segunda é
       a que importa: além de perder informação, nome genérico é mais colidível por nome
       normalizado na janela de ±1 dia, e um item novo do catálogo poderia se grudar ao evento
       errado. Com rede o caso não acontece -- ``cache.get_or_fetch`` recusa o hit no não-durável
       e rebusca --, então a recusa é temporária por construção: a execução seguinte alinha.
    3. **O nome novo já está ocupado na mesma data** (``NAME_COLLISION``). ``events`` tem
       ``UniqueConstraint("name", "date")``: sem a guarda, a violação apareceria no ``flush`` e
       derrubaria a execução **inteira**, levando consigo os ``ufc_event_id`` que a mesma
       transação acabou de escrever. Medido em 2026-10-16: zero colisões entre as 38 renomeações
       propostas -- a guarda troca um defeito que mata a execução por uma recusa nomeada.

    ``source`` **não muda** em nenhum caminho: é a origem da LINHA, não do campo (CLAUDE.md), e
    compor valores é proibido. A procedência do nome fica no log e no relatório.
    """
    if event.name == item.name:
        return None

    proposta = EventRename(event_id=event.id, before=event.name, after=item.name)
    if event.source == _SOURCE_SEM_IDENTIFICADOR:
        return replace(proposta, refusal=NameAlignRefusal.SEEDED_FROM_KAGGLE)
    if item.from_frozen_snapshot:
        return replace(proposta, refusal=NameAlignRefusal.FROZEN_SNAPSHOT)
    ocupante = in_use.get((item.name, event.date))
    if ocupante is not None and ocupante != event.id:
        return replace(proposta, refusal=NameAlignRefusal.NAME_COLLISION)

    # A chave velha é liberada e a nova ocupada, para que duas renomeações da mesma data não
    # colidam entre si. ``pop`` tolerante: a ausência da chave velha não é motivo para derrubar
    # a execução, e o unico efeito de remove-la e' liberar o lugar.
    in_use.pop((event.name, event.date), None)
    in_use[(item.name, event.date)] = event.id
    event.name = item.name
    return proposta


# O que fazer diante de cada recusa. Mora junto do log porque é mensagem para humano, e separado
# do enum porque o enum é o **fato** e isto é a orientação -- um dia a orientação muda e o fato
# não.
_RENAME_REFUSAL_HINT: dict[NameAlignRefusal, str] = {
    NameAlignRefusal.SEEDED_FROM_KAGGLE: (
        "A linha veio do seed do Kaggle, cujo get-or-create chaveia em (name, date) EXATA sem "
        "identificador de reserva: renomeá-la faria um re-seed inserir duplicata do evento e de "
        "todas as lutas dele. Nada a fazer -- é política, não falha."
    ),
    NameAlignRefusal.FROZEN_SNAPSHOT: (
        "O nome da fonte veio de um retrato CONGELADO em disco (payload 'Upcoming' de quando o "
        "arquivo foi escrito), não do que ela publica hoje. Rode com rede: o predicado de "
        "durabilidade rebusca o provisório sozinho e a execução seguinte alinha o nome fresco."
    ),
    NameAlignRefusal.NAME_COLLISION: (
        "Outro evento da MESMA data já ocupa esse nome, e events tem UniqueConstraint(name, "
        "date): escrever violaria a chave e derrubaria a execução inteira. O desempate é humano "
        "-- confira se os dois eventos não são o mesmo evento duplicado."
    ),
}


def _log_coverage(report: DiscoveryReport) -> None:
    """Emite o relatório de cobertura via ``logging`` (``print`` é proibido, regra T20)."""
    logger.info(
        "Resumo do mapeamento da fonte oficial: itens de catálogo (UFC)=%d; descartados de "
        "outras promoções=%d; eventos da janela=%d; cobertura %d/%d (%.1f%%); casados por "
        "nome=%d; casados por roster=%d; casados com data UTC=%d; em revisão=%d; "
        "não casados=%d; ambíguos=%d; ids baixados=%d; cache hits=%d",
        report.catalog_items,
        report.discarded_other_promotions,
        report.total,
        report.matched,
        report.total,
        report.coverage * 100,
        report.matched_by_name,
        len(report.matched_by_roster),
        len(report.matched_with_utc_date),
        len(report.needs_review),
        len(report.unmatched),
        len(report.ambiguous),
        report.fetched,
        report.cache_hits,
    )
    for event_id, name in report.matched_by_roster:
        logger.info(
            "Evento %r (id %d) casado pelo tier de ROSTER: o nome diverge da fonte, e a "
            "corroboração veio da interseção dos lutadores do card -- evidência independente, "
            "nunca a forma do rótulo. Vale inspeção, por ser o tier de confiança menor.",
            name,
            event_id,
        )
    for event_id, name in report.ambiguous:
        logger.warning(
            "Evento %r (id %d) pulado por AMBIGUIDADE: mais de um evento da fonte concorda por "
            "nome na janela de data; nada foi escrito para ele.",
            name,
            event_id,
        )
    for event_id, name in report.needs_review:
        logger.warning(
            "Evento %r (id %d) EM REVISÃO: há candidato na janela de data, mas nenhum concorda "
            "por nome; nada foi escrito (id errado é pior que id ausente).",
            name,
            event_id,
        )
    for event_id, name in report.matched_with_utc_date:
        logger.warning(
            "Evento %r (id %d) casado com um item cuja data veio da **UTC**: a fonte não traz "
            "'TimeZone' para esse evento. A corroboração foi a de sempre (nome ou roster) e a "
            "diferença de data é de no máximo um dia, dentro da janela de candidatura -- mas "
            "vale inspeção, porque a data do item não é a data local publicada.",
            name,
            event_id,
        )
    for event_id, name in report.utc_dated:
        logger.warning(
            "Evento %r (eventId %d) do UFC entrou no catálogo com a data UTC (a fonte não traz "
            "'TimeZone'). Se ele casou, aparece acima; se não, aparece abaixo como NÃO CASADO "
            "ou EM REVISÃO -- e aí o problema é outro, não a data.",
            name,
            event_id,
        )
    for event_id, name in report.unmatched:
        logger.info(
            "Evento %r (id %d) NÃO CASADO: nenhum candidato na janela de data da fonte oficial.",
            name,
            event_id,
        )
    for rename in report.renamed:
        logger.info(
            "Evento id %d RENOMEADO para o nome da autoridade: %r -> %r. A fonte oficial é a "
            "autoridade do nome de exibição; 'source' da linha NÃO muda (é a origem da linha, "
            "não do campo).",
            rename.event_id,
            rename.before,
            rename.after,
        )
    for rename in report.rename_refused:
        logger.warning(
            "Evento %r (id %d) NÃO renomeado para %r (%s). %s",
            rename.before,
            rename.event_id,
            rename.after,
            rename.refusal,
            _RENAME_REFUSAL_HINT[rename.refusal] if rename.refusal is not None else "",
        )


def map_official_event_ids(session: Session, scan: CatalogScan) -> DiscoveryReport:
    """Escreve ``ufc_event_id`` nos eventos da janela que a fonte corrobora, e reporta o resto.

    O catálogo que chega aqui já é só do UFC (a
        descoberta filtra na projeção).

        A ambiguidade é capturada **por evento**: o evento entra em ``ambiguous``, nada é escrito
        para ele e o laço segue. Não há ``SAVEPOINT``, diferente do backfill do M5 -- a decisão de
        casar **precede** qualquer escrita, então não existe estado parcial a reverter (mesmo padrão
        de ``ingestion.cito.sync_catalog``). O commit é do chamador.
    """
    catalog = scan.items
    events = select_window_events(session)
    # Uma consulta, FORA do laço: por evento seriam ~641 por execução (N+1).
    rosters = persisted_rosters(session, events)
    # Idem, e cobrindo o acervo inteiro: a chave única do banco não conhece a janela.
    in_use = names_in_use(session)

    matched_by_name = 0
    matched_by_roster: list[tuple[int, str]] = []
    matched_with_utc_date: list[tuple[int, str]] = []
    needs_review: list[tuple[int, str]] = []
    unmatched: list[tuple[int, str]] = []
    ambiguous: list[tuple[int, str]] = []
    renamed: list[EventRename] = []
    rename_refused: list[EventRename] = []

    for event in events:
        candidates = official_event_candidates(event, catalog)
        try:
            match = resolve_official_event_match(
                event, candidates, roster=rosters.get(event.id, frozenset())
            )
        except AmbiguousOfficialEventMatchError:
            ambiguous.append((event.id, event.name))
            continue
        if match is None:
            destino = needs_review if candidates else unmatched
            destino.append((event.id, event.name))
            continue
        _assign_if_changed(event, match.item)
        if match.matched_by == "name":
            matched_by_name += 1
        else:
            matched_by_roster.append((event.id, event.name))
        # Ortogonal ao tier, e por isso um ``if`` à parte e não um ``elif``: a procedência da
        # data e o critério da corroboração são fatos diferentes sobre o mesmo casamento.
        if match.item.local_date_from_utc:
            matched_with_utc_date.append((event.id, event.name))
        # Depois das categorias do casamento, porque elas reportam o nome **antes** do
        # alinhamento -- é por ele que quem lê o log reconhece o evento que tinha no acervo.
        rename = _align_event_name(event, match.item, in_use=in_use)
        if rename is not None:
            (rename_refused if rename.refusal is not None else renamed).append(rename)

    report = DiscoveryReport(
        catalog_items=len(catalog),
        discarded_other_promotions=scan.discarded_other_promotions,
        fetched=scan.fetched,
        cache_hits=scan.cache_hits,
        matched_by_name=matched_by_name,
        matched_by_roster=tuple(matched_by_roster),
        matched_with_utc_date=tuple(matched_with_utc_date),
        needs_review=tuple(needs_review),
        unmatched=tuple(unmatched),
        ambiguous=tuple(ambiguous),
        utc_dated=scan.utc_dated,
        renamed=tuple(renamed),
        rename_refused=tuple(rename_refused),
    )
    _log_coverage(report)
    return report


def run_discovery(
    session: Session, client: UfcOfficialClient | None, cache: OfficialEventCache
) -> DiscoveryReport:
    """Varre o catálogo e mapeia os eventos da janela -- o entrypoint testável do comando."""
    return map_official_event_ids(session, discover_official_catalog(client, cache))


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Interpreta os argumentos de linha de comando da descoberta."""
    parser = argparse.ArgumentParser(
        description=(
            "Descobre o eventId da API oficial da UFC de cada evento persistido da janela "
            "(2010-03-21 em diante) e grava events.ufc_event_id."
        ),
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=_DEFAULT_CACHE_DIR,
        help=(
            "Diretório do cache em disco da varredura (payload cru por eventId). "
            "Apague-o para revarrer o catálogo inteiro."
        ),
    )
    parser.add_argument(
        "--fixture-dir",
        type=Path,
        default=None,
        help=(
            "Modo OFFLINE: lê este diretório como cache e não toca a rede "
            "(demonstração sobre o conjunto de fixtures)."
        ),
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """``python -m ingestion.ufc_official.discovery [--cache-dir DIR] [--fixture-dir DIR]``.

    **Sem gate de quota**: a fonte é gratuita e não autenticada, ao contrário da Cito -- a
    ausência do ``--confirmar-gasto-de-quota`` é deliberada. Para revarrer o catálogo inteiro,
    apague o diretório de cache. Commita só no sucesso.
    """
    logging.basicConfig(level=logging.INFO)
    args = _parse_args(argv)

    offline = args.fixture_dir is not None
    cache = OfficialEventCache(args.fixture_dir if offline else args.cache_dir)
    client = None if offline else UfcOfficialClient()

    with SessionLocal() as session:
        run_discovery(session, client, cache)
        session.commit()


if __name__ == "__main__":
    main()
