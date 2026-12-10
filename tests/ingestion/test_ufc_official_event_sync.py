"""Criação de evento a partir do catálogo oficial -- o escritor que faltava (SPEC 012).

Irmão exato do escritor do granular: o leitor existia (a varredura do catálogo, desde a SPEC
008) e **ninguém criava** `Event` a partir dele. Quem cria evento são `ingestion/seed_events.py`
(Kaggle), `ingestion/incremental.py` e `ingestion/cito/sync_scheduled.py` -- as duas últimas
custam **quota**. O `map_official_event_ids` só carimba `ufc_event_id` em evento **já
persistido**.

Consequência medida em 2026-10-16: o `UFC Fight Night: Prochazka vs. Stirling` (oficial 1348,
Doha) está no catálogo oficial e **não existe** no acervo, e o catálogo da Cito também não o tem
-- então nenhum caminho o traria.

Em que o portão deste escritor está chaveado
--------------------------------------------
Esta SPEC achou **quatro** portões chaveados em existência quando a necessidade era completude, e
o quarto foi meu. Este pergunta *"existe evento que **é** este?"*, não *"existe evento com este
nome?"* -- e quando não consegue decidir, **recusa** em vez de criar. É a única condição em que
criar é demonstravelmente seguro: nenhum candidato na janela de data.

A diferença não é teórica. Medido contra o acervo real, dois dos sete itens futuros criariam
duplicata sob um portão chaveado no nome:

- oficial 1339 (`UFC Fight Night`, 2026-10-31) contra o persistido 810
  (`UFC Fight Night: TBD vs TBD`) -- nome não casa, roster cruza **1**;
- oficial 1349 (`UFC 335: Oliveira vs. Lopes`, 2026-12-12) contra o persistido 813 (`UFC 335`,
  **sem card nenhum**) -- nome não casa, roster cruza **0** porque não há roster.

Data: criar é diferente de casar
--------------------------------
Na descoberta, fuso ausente **degrada** para a data UTC, e é seguro porque a janela de
candidatura é ±1 dia e a corroboração é obrigatória. Ao **criar** não há nada disso: a data vai
para `events.date`, que o `_upcoming_predicate` compara contra `current_date` e que nenhum
escritor corrige depois. Então aqui o fuso ausente **recusa**.

E a recusa não é teórica: o 1348 é em **Doha** e `StartTime` é `2026-11-21T22:00Z` -- 01:00 do
dia **22** no fuso do Catar. A data UTC estaria um dia atrás da local.
"""

from __future__ import annotations

import ast
import inspect
import json
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.bouts.models import Bout
from apps.events.models import Event
from ingestion.ufc_official import event_sync
from ingestion.ufc_official.discovery import CatalogScan
from ingestion.ufc_official.dto import parse_event
from ingestion.ufc_official.event_sync import (
    SOURCE,
    EventSkipReason,
    create_missing_events,
    future_catalog_items,
)
from ingestion.ufc_official.matching import OfficialCatalogItem

_FIXTURES = Path(__file__).parent / "fixtures" / "ufc_official"

# "Hoje" é sempre injetado: ``date.today()`` é proibido (DTZ011) e um teste que dependesse da
# data real da máquina passaria a falhar sozinho quando o evento da fixture virasse passado.
_HOJE = date(2026, 10, 16)

# UFC 282 serve de molde de item **com** fuso (``GMT-08:00`` na captura) e de local real
# (``T-Mobile Arena``, ``Las Vegas``, ``Nevada``, ``USA``).
_EVENT_ID = 1124


def _raw(nome: str) -> dict[str, object]:
    """Lê uma captura verbatim, exatamente como o CDN a devolveu."""
    conteudo = (_FIXTURES / nome).read_text(encoding="utf-8")
    return json.loads(conteudo)  # type: ignore[no-any-return]


def _item(
    *,
    event_id: str = "1348",
    name: str = "UFC Fight Night: Prochazka vs. Stirling",
    local_date: date = date(2026, 11, 21),
    fighter_names: frozenset[str] = frozenset(),
    local_date_from_utc: bool = False,
    location: str | None = "ABHA Arena, Doha Qatar",
) -> OfficialCatalogItem:
    """Item de catálogo do evento futuro que o acervo não tem."""
    return OfficialCatalogItem(
        event_id=event_id,
        name=name,
        local_date=local_date,
        fighter_names=fighter_names,
        local_date_from_utc=local_date_from_utc,
        location=location,
    )


def _scan(*itens: OfficialCatalogItem) -> CatalogScan:
    """``CatalogScan`` montado à mão -- a criação não precisa saber de onde os itens vieram."""
    return CatalogScan(
        items=itens,
        fetched=0,
        cache_hits=len(itens),
        misses=0,
        highest_id=max((int(item.event_id) for item in itens), default=0),
        discarded_other_promotions=0,
        utc_dated=(),
    )


def _semeia(session: Session, nome: str, quando: date, **extras: object) -> Event:
    """Evento persistido de ``source="cito"`` -- a linhagem real dos eventos próximos."""
    evento = Event(name=nome, date=quando, location=None, source="cito", **extras)
    session.add(evento)
    session.flush()
    return evento


def _contagem(session: Session) -> int:
    session.flush()
    return session.scalar(select(func.count()).select_from(Event)) or 0


# --------------------------------------------------------------------------- #
# O conserto: o evento futuro que só a fonte oficial tem passa a existir.
# --------------------------------------------------------------------------- #


def test_cria_o_evento_futuro_que_o_acervo_nao_tem(db_session: Session) -> None:
    """A lacuna fechada: item futuro sem nenhum candidato na janela vira linha nova.

    ``source`` é o da fonte que criou a linha -- nunca composto. O identificador oficial é
    carimbado na criação (é o que o rerun encontra) e o ``cito_slug`` fica **nulo**: a Cito não
    participou, e inventar slug é proibido (ADR 0005).
    """
    item = _item(local_date=date(2026, 11, 21), local_date_from_utc=False)

    report = create_missing_events(db_session, _scan(item), today=_HOJE)

    assert len(report.created) == 1
    assert report.future_items == 1
    assert report.skipped == ()
    criado = db_session.get(Event, report.created[0])
    assert criado is not None
    assert criado.name == "UFC Fight Night: Prochazka vs. Stirling"
    assert criado.date == date(2026, 11, 21)
    assert criado.ufc_event_id == "1348"
    assert criado.cito_slug is None
    assert criado.cito_event_id is None
    assert criado.source == SOURCE == "ufc_official"


def test_o_local_vem_do_payload_oficial(db_session: Session) -> None:
    """``Location`` está em **1.347 de 1.347** payloads: deixar a coluna nula é perda gratuita.

    O precedente é explícito -- ``cito.sync_scheduled._assign_if_changed`` grava ``location``
    porque "o dado vem no payload já pago, a coluna existe e é servida em ``EventOut``; deixá-la
    nula renderizaria 'sem local' nos eventos próximos e exigiria reingestão para corrigir".
    """
    report = create_missing_events(db_session, _scan(_item()), today=_HOJE)

    criado = db_session.get(Event, report.created[0])
    assert criado is not None
    assert criado.location == "ABHA Arena, Doha Qatar"


def test_o_evento_criado_nasce_sem_card(db_session: Session) -> None:
    """Uma responsabilidade por escritor: este cria o evento e **nenhuma luta**.

    Quem preenche o card é ``ufc_official.card_sync.insert_missing_bouts``, que já existe, é
    gratuito e roda sobre o **mesmo** payload. Evento sem card é estado legítimo e já tratado --
    o ``UFC 335`` (persistido 813) está assim e foi ele que motivou o segundo ramo do
    ``_upcoming_predicate``.

    Fabricar luta aqui seria o defeito que ``sync_scheduled`` e ``card_sync`` já documentam: na
    criação, ``method`` nulo degradaria para ``NO_CONTEST`` e gravaria como dado o rótulo que o
    preditivo treina.
    """
    report = create_missing_events(db_session, _scan(_item()), today=_HOJE)

    lutas = db_session.scalar(
        select(func.count()).select_from(Bout).where(Bout.event_id == report.created[0])
    )
    assert lutas == 0


def test_criar_duas_vezes_nao_duplica(db_session: Session) -> None:
    """Idempotência por **estado**: a segunda execução reencontra pelo ``ufc_event_id`` e para."""
    item = _item()
    create_missing_events(db_session, _scan(item), today=_HOJE)
    antes = _contagem(db_session)

    report = create_missing_events(db_session, _scan(item), today=_HOJE)

    assert report.created == ()
    assert report.skipped == (("1348", EventSkipReason.ALREADY_PERSISTED),)
    assert _contagem(db_session) == antes


# --------------------------------------------------------------------------- #
# O portão: "existe evento que É este?", e a recusa quando não dá para decidir.
# --------------------------------------------------------------------------- #


def test_nao_cria_quando_o_nome_normalizado_casa_na_janela_de_um_dia(db_session: Session) -> None:
    """O mesmo evento sob grafia vizinha não ganha uma segunda linha.

    ``normalize_event_name`` **remove pontuação**, então ``'Bonfim vs. Brady'`` da fonte casa com
    ``'Bonfim vs Brady'`` persistido -- é o caso real dos eventos 808 e 811. A janela de ±1 dia é
    a mesma de ``cito.sync_scheduled.upsert_scheduled_event``, no mesmo sentido (catálogo como
    âncora, base como destino).

    O ``ufc_event_id`` **não** é carimbado aqui: isso é trabalho de
    ``discovery.map_official_event_ids``, que casa com dois tiers e nomeia o que não resolve. Um
    segundo escritor da mesma coluna, com critério mais pobre, divergiria dele em silêncio.
    """
    persistido = _semeia(db_session, "UFC Fight Night: Bonfim vs Brady", date(2026, 11, 8))
    item = _item(
        event_id="1343", name="UFC Fight Night: Bonfim vs. Brady", local_date=date(2026, 11, 7)
    )
    antes = _contagem(db_session)

    report = create_missing_events(db_session, _scan(item), today=_HOJE)

    assert report.created == ()
    assert report.skipped == (("1343", EventSkipReason.ALREADY_PERSISTED),)
    assert _contagem(db_session) == antes
    assert persistido.ufc_event_id is None  # o carimbo é da descoberta, não daqui


def test_recusa_criar_quando_ha_candidato_na_janela_sem_corroboracao(db_session: Session) -> None:
    """O portão que de fato protege o acervo -- e ele é **medido**, não hipotético.

    Nos sete itens futuros de 2026-10-16, **dois** cairiam aqui, e os dois criariam duplicata sob
    um portão chaveado no nome: o oficial 1339 (``UFC Fight Night``) contra o persistido 810
    (``UFC Fight Night: TBD vs TBD``), e o oficial 1349 (``UFC 335: Oliveira vs. Lopes``) contra
    o persistido 813 (``UFC 335``, sem card).

    Candidato na janela que o nome não explica é ``NEEDS_REVIEW``: nada é escrito, o evento é
    nomeado no log e o desempate é humano. Errar para o lado de **não criar** deixa o acervo
    incompleto; errar para o outro o **corrompe**, e corrupção não se desfaz com um rerun.
    """
    _semeia(db_session, "UFC Fight Night: TBD vs TBD", date(2026, 10, 31))
    item = _item(event_id="1339", name="UFC Fight Night", local_date=date(2026, 10, 31))
    antes = _contagem(db_session)

    report = create_missing_events(db_session, _scan(item), today=_HOJE)

    assert report.created == ()
    assert report.skipped == (("1339", EventSkipReason.NEEDS_REVIEW),)
    assert _contagem(db_session) == antes


def test_mais_de_um_candidato_por_nome_na_janela_nao_cria(db_session: Session) -> None:
    """Ambiguidade **falha para o lado de não escrever**, como em todo o projeto.

    Dois persistidos com o mesmo nome normalizado na janela: qualquer escolha seria casar no
    escuro. Aqui não há escrita a decidir -- o item simplesmente não vira linha nova --, então a
    ambiguidade é **reportada**, não levantada: abortar o lote puniria os itens que estão sãos.
    """
    _semeia(db_session, "UFC 400: A vs B", date(2026, 11, 20))
    _semeia(db_session, "UFC 400 - A vs B", date(2026, 11, 21))
    item = _item(event_id="1400", name="UFC 400: A vs B", local_date=date(2026, 11, 21))
    antes = _contagem(db_session)

    report = create_missing_events(db_session, _scan(item), today=_HOJE)

    assert report.created == ()
    assert report.skipped == (("1400", EventSkipReason.AMBIGUOUS),)
    assert _contagem(db_session) == antes


# --------------------------------------------------------------------------- #
# Data: criar é diferente de casar.
# --------------------------------------------------------------------------- #


def test_recusa_criar_evento_cuja_data_sairia_da_utc(db_session: Session) -> None:
    """Fuso ausente **recusa** na criação, mesmo tendo **degradado** na descoberta.

    A assimetria é a tese, e é a mesma que separa gate de escopo no escritor do granular: a
    degradação só é aceitável onde há mecanismo compensatório. Casar tem dois (janela de ±1 dia e
    corroboração obrigatória); criar não tem nenhum -- a data vai para ``events.date``, que o
    ``_upcoming_predicate`` compara contra ``current_date`` e que nenhum escritor corrige depois.

    E o caso é real, não construído: o 1348 é em **Doha** e ``StartTime`` é ``2026-11-21T22:00Z``,
    que no fuso do Catar (+3) é **01:00 do dia 22**. A data UTC estaria um dia atrás. Os dois
    eventos da ``ABHA Arena`` no cache (1287 e 1348) vêm **ambos** sem fuso, então a lacuna
    acompanha o local -- não é sorteio.

    Nenhuma flag afrouxa isto. Um limiar que se afrouxa por conveniência deixa de ser garantia.
    """
    item = _item(local_date_from_utc=True)
    antes = _contagem(db_session)

    report = create_missing_events(db_session, _scan(item), today=_HOJE)

    assert report.created == ()
    assert report.skipped == (("1348", EventSkipReason.UNDATABLE),)
    assert _contagem(db_session) == antes


def test_a_data_gravada_e_a_local_da_captura_verbatim(db_session: Session) -> None:
    """A data que se grava é a **local**, nunca a UTC -- conferida contra a captura real.

    O UFC 282 começou em ``2022-12-10T23:30Z`` sob ``GMT-08:00``: a data UTC é 2022-12-10 e a
    local é a mesma, mas o caminho é o de ``local_date``, não ``start_time.date()``. A prova de
    que o caminho importa é o UFC 184 (``2015-03-01T00:00Z`` sob ``GMT-08:00`` -> 2015-02-28),
    fixada em ``test_ufc_official_contract_real_payload``.
    """
    official = parse_event(_raw(f"event_live_{_EVENT_ID}.json"), event_id=_EVENT_ID)
    assert official.time_zone == "GMT-08:00"

    item = _item(
        event_id=str(official.event_id), name=official.name, local_date=official.local_date
    )
    report = create_missing_events(db_session, _scan(item), today=date(2022, 12, 1))

    criado = db_session.get(Event, report.created[0])
    assert criado is not None
    assert criado.date == date(2022, 12, 10)


# --------------------------------------------------------------------------- #
# Escopo: só o futuro.
# --------------------------------------------------------------------------- #


def test_item_do_passado_nao_e_criado(db_session: Session) -> None:
    """O escopo é o **futuro**: encher lacuna histórica é outro trabalho, muito mais arriscado.

    O corte é a **data**, não o ``Status`` da fonte, e isso é medição: o cache tem **18** payloads
    ``Upcoming``, mas só **7** com data futura -- os outros 11 são retratos velhos de eventos que
    já aconteceram (o cache guardava provisório antes da correção de durabilidade desta SPEC).
    Gatear por ``Status`` tentaria criar onze eventos passados.
    """
    passado = _item(event_id="1124", name="UFC 282", local_date=date(2022, 12, 10))
    futuro = _item()

    report = create_missing_events(db_session, _scan(passado, futuro), today=_HOJE)

    assert report.future_items == 1
    assert len(report.created) == 1
    criado = db_session.get(Event, report.created[0])
    assert criado is not None and criado.ufc_event_id == "1348"


def test_com_corte_para_tras_o_evento_recente_que_passou_e_criado(db_session: Session) -> None:
    """``since`` estende o escopo para trás: o Fight Night que passou sem ninguém rodar a CLI.

    Caso real de 2026-12-10: os Fight Nights 1348 (21/11) e 1352 (05/12) já estavam ``Final`` e
    nunca entraram, porque o escopo era só o futuro. O corte continua existindo -- medido, a
    janela inteira desde 2010 criaria nove eventos antigos que não devem entrar --, e quem o
    escolhe é o chamador. Sem ``since``, o comportamento é o de antes (só o futuro).
    """
    antigo = _item(event_id="1124", name="UFC 282", local_date=date(2022, 12, 10))
    recente = _item(local_date=_HOJE - timedelta(days=10))

    report = create_missing_events(
        db_session, _scan(antigo, recente), today=_HOJE, since=_HOJE - timedelta(days=365)
    )

    assert report.future_items == 1
    assert len(report.created) == 1
    criado = db_session.get(Event, report.created[0])
    assert criado is not None and criado.ufc_event_id == "1348"


def test_evento_de_hoje_entra_no_escopo(db_session: Session) -> None:
    """A fronteira é inclusiva: o evento de hoje ainda não aconteceu e tem de estar no acervo."""
    de_hoje = _item(event_id="1332", name="UFC Fight Night: Hoje", local_date=_HOJE)
    ontem = _item(event_id="1331", name="UFC Fight Night: Ontem", local_date=_HOJE - timedelta(1))

    itens = future_catalog_items(_scan(de_hoje, ontem), today=_HOJE)

    assert [item.event_id for item in itens] == ["1332"]


# --------------------------------------------------------------------------- #
# Guarda estrutural: a precedência não pode mascarar quebra de contrato.
# --------------------------------------------------------------------------- #


def test_o_escritor_nao_captura_erro_da_fonte_oficial() -> None:
    """A guarda central: ``UfcOfficialContractError`` **herda** de ``UfcOfficialError``.

    Medido no código (``dto.py``): ``class UfcOfficialContractError(UfcOfficialError)``. Então um
    ``except UfcOfficialError`` escrito para cair na semente da Cito capturaria **também** a
    quebra de contrato -- ganharíamos eventos e perderíamos a notícia de que o nosso parser
    quebrou, pagando quota todo mês por isso, em silêncio.

    A política fica **estrutural** em vez de depender de ordem de ``except``: este módulo não tem
    nenhum manipulador das duas. A indisponibilidade já é tratada onde deve ser -- a varredura
    (``discovery._fetch_payload``) engole ``UfcOfficialError`` **por id**, para não morrer no
    primeiro soluço em mais de mil ids, e a quebra de contrato nasce em ``parse_event``, **fora**
    daquele ``try``, e propaga (RF-10).
    """
    arvore = ast.parse(inspect.getsource(event_sync))
    capturados = {
        nome.id
        for no in ast.walk(arvore)
        if isinstance(no, ast.ExceptHandler) and no.type is not None
        for nome in ast.walk(no.type)
        if isinstance(nome, ast.Name)
    }

    assert not capturados & {"UfcOfficialError", "UfcOfficialContractError"}
    # ``except:`` pelado capturaria as duas sem nomeá-las, e a asserção acima não o veria.
    assert not [
        no for no in ast.walk(arvore) if isinstance(no, ast.ExceptHandler) and no.type is None
    ]


def test_o_escritor_nao_depende_da_cito() -> None:
    """A semente da Cito **não** é reimplementada aqui, e a ausência é verificável.

    ``ingestion.cito.sync_scheduled`` já cria evento agendado a partir do catálogo da Cito, com
    o gate humano de quota (três portas). Um segundo caminho seria duplicação de capacidade
    auditada -- e, pior, acionável **sem** o humano saber, que é exatamente o que o gate existe
    para impedir. A precedência "oficial primeiro, Cito como semente" vive na ordem de execução,
    não num ``except`` silencioso.
    """
    importados = {
        no.module
        for no in ast.walk(ast.parse(inspect.getsource(event_sync)))
        if isinstance(no, ast.ImportFrom) and no.module
    }

    assert importados
    assert not [modulo for modulo in importados if modulo.startswith("ingestion.cito")]
