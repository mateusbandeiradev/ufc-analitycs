"""O nome do evento alinhado à fonte oficial, e os três portões que o protegem (SPEC 012).

O humano viu na tela o evento ``'UFC Fight Night: TBD vs TBD'`` e decidiu alinhar o nome à
autoridade. Medido no acervo em 2026-10-16: **38 de 653** eventos mapeados divergem do nome
oficial, em quatro formas -- prefixo de patrocinador (``'Crypto.com UFC 331'``), sufixo de
confronto ausente (``'UFC 320'``), pontuação (``'... vs Parnasse'``) e placeholder
(``'... TBD vs TBD'``).

O que estes testes protegem
---------------------------
**O portão de frescor é a razão de o conserto valer.** Para evento **futuro** o nome em disco
está velho de propósito: a correção de durabilidade desta SPEC **não grava** payload
``Upcoming``, e os arquivos dos seis eventos futuros do cache são de 2026-09-01. O cache do
evento oficial 1339 diz ``'UFC Fight Night'`` (genérico) enquanto a busca fresca traz
``'UFC Fight Night: Moicano vs. Nolan'``. Alinhar a partir do disco escreveria o genérico, que
é **pior** que o placeholder -- e não só por ser menos informativo: nome genérico é mais
colidível por nome normalizado na janela de ±1 dia, então ele aumenta a chance de um item novo
do catálogo se grudar no evento **errado**. É por isso que o portão existe, e é por isso que ele
é provado aqui em vez de assumido.

**A recusa da linha semeada do Kaggle** vem da regra "só realinho nome em que o get-or-create do
criador não depende": ``seed_events.load_events`` chaveia em ``(name, date)`` **exata** e o CSV
não tem identificador nenhum de reserva, então renomear faria um re-seed inserir duplicata do
evento **e de todas as lutas dele** (``upsert_bout`` chaveia em ``(event_id, par)``, e um
``event_id`` novo parte de índice vazio). Medido: **1 dos 38** é ``source='kaggle'``.

**A guarda de colisão** existe porque ``events`` tem ``UniqueConstraint("name", "date")``: uma
colisão viraria ``IntegrityError`` no commit e derrubaria a execução inteira, levando consigo os
``ufc_event_id`` que a mesma transação acabou de escrever. Medido hoje: zero colisões entre as
38 -- a guarda converte um defeito que mata a execução numa recusa nomeada.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from copy import deepcopy
from datetime import date
from pathlib import Path

import httpx
import pytest
from sqlalchemy import event as sa_event
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutMethod, Corner
from apps.bouts.models import Bout, BoutFighter
from apps.events.models import Event
from apps.fighters.models import Fighter
from ingestion.normalize import normalize_name
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.client import UfcOfficialClient
from ingestion.ufc_official.discovery import (
    CatalogScan,
    NameAlignRefusal,
    discover_official_catalog,
    map_official_event_ids,
)
from ingestion.ufc_official.matching import OfficialCatalogItem

_FIXTURES = Path(__file__).parent / "fixtures" / "ufc_official"
_BASE_URL = "https://d29dxerjsp82wz.cloudfront.net"

# Captura verbatim de evento ``Upcoming`` (13 de 13 lutas sem desfecho) -- o retrato provisório
# que o cache não deve mais gravar nem servir. Nome publicado: 'UFC 331: Van vs. Pantoja 2'.
_UPCOMING_EVENT_ID = 1335
# Captura verbatim de evento ``Final`` -- registro definitivo, nome final.
_FINAL_EVENT_ID = 1124

# O nome genérico que o retrato congelado carregaria. É a forma real do caso medido (o cache do
# evento oficial 1339 diz exatamente isto), e é o nome que o portão de frescor recusa.
_NOME_GENERICO = "UFC Fight Night"

# Ausência na fonte: HTTP 200 com envelope vazio (medido -- a fonte nunca devolve 404).
_ENVELOPE_VAZIO: dict[str, dict[str, object]] = {"LiveEventDetail": {}}


def _raw(event_id: int) -> dict[str, object]:
    """Lê uma captura verbatim, exatamente como o CDN a devolveu."""
    conteudo = (_FIXTURES / f"event_live_{event_id}.json").read_text(encoding="utf-8")
    return json.loads(conteudo)  # type: ignore[no-any-return]


def _com_nome(event_id: int, nome: str) -> dict[str, object]:
    """A captura crua com o ``Name`` trocado -- mutação de captura real, nunca payload inventado.

    O padrão é o de ``_com_status`` em ``test_ufc_official_cache_durabilidade.py``: inventar o
    payload inteiro é o que escondeu a divergência ``sigStrikes`` do M5 por meses.
    """
    payload = deepcopy(_raw(event_id))
    detail = payload["LiveEventDetail"]
    assert isinstance(detail, dict)
    detail["Name"] = nome
    return payload


def _grava(cache_dir: Path, event_id: int, payload: dict[str, object]) -> None:
    """Materializa um payload em disco como o cache o materializaria."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / f"event_live_{event_id}.json").write_text(
        json.dumps(payload, separators=(",", ":")), encoding="utf-8"
    )


class _FonteQueServeUmEvento:
    """Fonte oficial que devolve um payload para um id e envelope vazio para todo o resto."""

    def __init__(self, event_id: int, payload: dict[str, object]) -> None:
        self._event_id = event_id
        self._payload = payload
        self.chamadas = 0

    def _handler(self, request: httpx.Request) -> httpx.Response:
        pedido = int(request.url.path.removeprefix("/api/v3/event/live/").removesuffix(".json"))
        self.chamadas += 1
        if pedido != self._event_id:
            return httpx.Response(200, json=_ENVELOPE_VAZIO)
        return httpx.Response(200, json=self._payload)

    @property
    def client(self) -> UfcOfficialClient:
        return UfcOfficialClient(base_url=_BASE_URL, transport=httpx.MockTransport(self._handler))


def _item(
    nome: str,
    *,
    event_id: str = "1124",
    quando: date = date(2022, 12, 10),
    roster: frozenset[str] = frozenset(),
    from_frozen_snapshot: bool = False,
) -> OfficialCatalogItem:
    """Item de catálogo já projetado -- o mapeamento não precisa saber de onde ele veio."""
    return OfficialCatalogItem(
        event_id=event_id,
        name=nome,
        local_date=quando,
        fighter_names=roster,
        from_frozen_snapshot=from_frozen_snapshot,
    )


def _scan(*itens: OfficialCatalogItem) -> CatalogScan:
    return CatalogScan(
        items=itens,
        fetched=0,
        cache_hits=len(itens),
        misses=0,
        highest_id=max((int(item.event_id) for item in itens), default=0),
        discarded_other_promotions=0,
        utc_dated=(),
    )


def _semeia(
    session: Session, nome: str, quando: date, *, source: str = "cito", cito_id: str | None = "c1"
) -> Event:
    """Evento persistido de uma fonte que **não** é o seed do Kaggle, e por isso realinhável."""
    evento = Event(name=nome, date=quando, location=None, source=source, cito_event_id=cito_id)
    session.add(evento)
    session.flush()
    return evento


def _semeia_card(session: Session, evento: Event) -> frozenset[str]:
    """Duas lutas persistidas no evento e devolve o roster normalizado dos quatro cantos.

    Quatro é exatamente ``matching._MIN_ROSTER_OVERLAP``: é o card mínimo que o tier 2 aceita,
    e é por ele que o evento de nome genérico casa sem o nome ajudar.
    """
    nomes = ("Alex Vermelho", "Bruno Azul", "Carlos Vermelho", "Dante Azul")
    lutadores = []
    for nome in nomes:
        lutador = Fighter(
            name=nome,
            name_normalized=normalize_name(nome),
            nickname=None,
            date_of_birth=None,
            height_cm=None,
            reach_cm=None,
            stance=None,
            weight_kg=None,
            wins=0,
            losses=0,
            draws=0,
            source="cito",
        )
        session.add(lutador)
        lutadores.append(lutador)
    session.flush()

    for vermelho, azul in ((lutadores[0], lutadores[1]), (lutadores[2], lutadores[3])):
        luta = Bout(
            event_id=evento.id,
            winner_id=None,
            method=BoutMethod.DECISION,
            round=None,
            ending_time_seconds=None,
            weight_class=None,
            source="cito",
        )
        session.add(luta)
        session.flush()
        for canto, lutador in ((Corner.RED, vermelho), (Corner.BLUE, azul)):
            session.add(
                BoutFighter(bout_id=luta.id, fighter_id=lutador.id, corner=canto, source="cito")
            )
    session.flush()
    return frozenset(normalize_name(nome) for nome in nomes)


@pytest.fixture
def updates_de_eventos(db_session: Session) -> Iterator[list[str]]:
    """Espia o SQL da sessão e coleta os ``UPDATE`` de ``events`` -- a prova da idempotência."""
    coletados: list[str] = []

    def _antes_do_cursor(
        conn: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("UPDATE EVENTS"):
            coletados.append(statement)

    bind = db_session.get_bind()
    sa_event.listen(bind, "before_cursor_execute", _antes_do_cursor)
    try:
        yield coletados
    finally:
        sa_event.remove(bind, "before_cursor_execute", _antes_do_cursor)


# --------------------------------------------------------------------------- #
# O portão de frescor na projeção: o item sabe se veio de retrato congelado
# --------------------------------------------------------------------------- #


def test_item_de_retrato_congelado_em_disco_vem_marcado(tmp_path: Path) -> None:
    """Payload ``Upcoming`` servido do disco marca o item: o conteúdo dele é retrato velho.

    No modo offline não há busca a substituir, então o cache serve o não-durável mesmo assim
    (trocar dado velho por dado sumido seria pior). A marca é o que permite ao consumidor
    distinguir os dois casos em vez de tratar todo item como igualmente fresco.
    """
    _grava(tmp_path, _UPCOMING_EVENT_ID, _com_nome(_UPCOMING_EVENT_ID, _NOME_GENERICO))

    scan = discover_official_catalog(None, OfficialEventCache(tmp_path))

    item = next(item for item in scan.items if item.event_id == str(_UPCOMING_EVENT_ID))
    assert item.name == _NOME_GENERICO
    assert item.from_frozen_snapshot is True


def test_item_de_registro_duravel_nao_vem_marcado(tmp_path: Path) -> None:
    """Payload ``Final`` em disco é registro definitivo: o nome dele é o nome final."""
    _grava(tmp_path, _FINAL_EVENT_ID, _raw(_FINAL_EVENT_ID))

    scan = discover_official_catalog(None, OfficialEventCache(tmp_path))

    item = next(item for item in scan.items if item.event_id == str(_FINAL_EVENT_ID))
    assert item.from_frozen_snapshot is False


def test_busca_fresca_vence_o_retrato_congelado_e_o_item_nao_vem_marcado(tmp_path: Path) -> None:
    """A propriedade que faz o conserto valer: ler pelo cache **rebusca** e entrega o fresco.

    Reproduz o caso real do evento oficial 1339 -- disco com o nome genérico de 2026-09-01,
    fonte publicando hoje o nome com o confronto. O predicado de durabilidade recusa o hit, a
    busca acontece, e o item sai com o nome de **hoje** e sem a marca de congelado.

    Sem esta propriedade o alinhamento seria uma regressão para todo evento futuro, porque o
    único nome disponível seria o retrato velho.
    """
    _grava(tmp_path, _UPCOMING_EVENT_ID, _com_nome(_UPCOMING_EVENT_ID, _NOME_GENERICO))
    fonte = _FonteQueServeUmEvento(_UPCOMING_EVENT_ID, _raw(_UPCOMING_EVENT_ID))

    scan = discover_official_catalog(fonte.client, OfficialEventCache(tmp_path))

    item = next(item for item in scan.items if item.event_id == str(_UPCOMING_EVENT_ID))
    assert item.name == "UFC 331: Van vs. Pantoja 2"
    assert item.from_frozen_snapshot is False
    # E o disco passa a guardar a **última** leitura (desde 2026-12-10): o provisório nunca vira
    # hit, mas o fallback offline deixa de servir o retrato velho de 2026-09-01.
    em_disco = json.loads(
        (tmp_path / f"event_live_{_UPCOMING_EVENT_ID}.json").read_text(encoding="utf-8")
    )
    assert em_disco["LiveEventDetail"]["Name"] == "UFC 331: Van vs. Pantoja 2"


# --------------------------------------------------------------------------- #
# O alinhamento: escreve, nomeia no log e não repete
# --------------------------------------------------------------------------- #


def test_alinha_o_nome_ao_oficial_e_nomeia_a_mudanca_no_log(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """O nome persistido passa a ser o da autoridade, e a mudança aparece com antes e depois.

    Renomear 38 eventos em silêncio confundiria quem olhasse o acervo depois -- cada mudança é
    nomeada, como já acontece com os avisos de casamento por data UTC.

    ``source`` da linha **não muda**: é a origem da LINHA, não do campo (CLAUDE.md). A
    procedência do enriquecimento fica nas tabelas que ele popula.
    """
    evento = _semeia(db_session, "UFC 320", date(2022, 12, 10))
    roster = _semeia_card(db_session, evento)

    with caplog.at_level(logging.INFO, logger="ingestion.ufc_official.discovery"):
        relatorio = map_official_event_ids(
            db_session, _scan(_item("UFC 320: Ankalaev vs. Pereira 2", roster=roster))
        )

    assert evento.name == "UFC 320: Ankalaev vs. Pereira 2"
    assert evento.source == "cito"
    assert [(r.event_id, r.before, r.after) for r in relatorio.renamed] == [
        (evento.id, "UFC 320", "UFC 320: Ankalaev vs. Pereira 2")
    ]
    assert relatorio.rename_refused == ()
    assert "UFC 320" in caplog.text
    assert "UFC 320: Ankalaev vs. Pereira 2" in caplog.text


def test_nome_ja_igual_nao_entra_no_relatorio_nem_escreve(
    db_session: Session, updates_de_eventos: list[str]
) -> None:
    """Nome que já coincide não é mudança: nada no relatório, nenhum ``UPDATE``."""
    evento = _semeia(db_session, "UFC 282: Blachowicz vs. Ankalaev", date(2022, 12, 10))
    evento.ufc_event_id = "1124"  # já mapeado: o UPDATE do identificador não entra na conta
    db_session.flush()
    updates_de_eventos.clear()

    relatorio = map_official_event_ids(db_session, _scan(_item("UFC 282: Blachowicz vs. Ankalaev")))
    db_session.flush()

    assert relatorio.renamed == ()
    assert updates_de_eventos == []


def test_rerun_do_alinhamento_nao_emite_update(
    db_session: Session, updates_de_eventos: list[str]
) -> None:
    """A segunda execução reencontra o nome já alinhado e **não** escreve de novo.

    Idempotência por estado, como o resto da ingestão -- o precedente é ``_assign_if_changed``:
    atribui só quando o valor muda. Sem isso, cada varredura sujaria o log de replicação com
    UPDATEs que não mudam nada.
    """
    evento = _semeia(db_session, "UFC 320", date(2022, 12, 10))
    catalogo = _scan(
        _item("UFC 320: Ankalaev vs. Pereira 2", roster=_semeia_card(db_session, evento))
    )
    primeiro = map_official_event_ids(db_session, catalogo)
    db_session.flush()
    updates_de_eventos.clear()

    segundo = map_official_event_ids(db_session, catalogo)
    db_session.flush()

    assert len(primeiro.renamed) == 1
    assert segundo.renamed == ()
    assert updates_de_eventos == []
    assert evento.name == "UFC 320: Ankalaev vs. Pereira 2"


# --------------------------------------------------------------------------- #
# Os três portões -- cada recusa nomeada, com o motivo separado
# --------------------------------------------------------------------------- #


def test_recusa_alinhar_a_partir_de_retrato_congelado(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """O nome de retrato congelado não é escrito: ele é mais pobre **e** mais colidível.

    Reprodução do caso medido do evento 810: ``'UFC Fight Night: TBD vs TBD'`` perderia o
    confronto para ``'UFC Fight Night'`` genérico, que casa por nome normalizado com qualquer
    Fight Night na janela de ±1 dia. Quando a fonte publicar o nome final, uma execução seguinte
    o alinha sozinha -- porque o predicado de durabilidade rebusca o provisório.

    O casamento aqui é pelo **tier de roster**, como o do 810 real: o nome genérico da fonte não
    casa com o placeholder persistido, e é a interseção do card que corrobora. Isso também prova
    que o portão é do **nome** -- o ``ufc_event_id`` continua sendo escrito.
    """
    evento = _semeia(db_session, "UFC Fight Night: TBD vs TBD", date(2022, 12, 10))
    roster = _semeia_card(db_session, evento)

    with caplog.at_level(logging.WARNING, logger="ingestion.ufc_official.discovery"):
        relatorio = map_official_event_ids(
            db_session,
            _scan(_item(_NOME_GENERICO, roster=roster, from_frozen_snapshot=True)),
        )

    assert evento.name == "UFC Fight Night: TBD vs TBD"
    assert relatorio.renamed == ()
    assert [(r.event_id, r.after, r.refusal) for r in relatorio.rename_refused] == [
        (evento.id, _NOME_GENERICO, NameAlignRefusal.FROZEN_SNAPSHOT)
    ]
    assert "UFC Fight Night: TBD vs TBD" in caplog.text
    # O identificador, esse sim, é escrito: o portão é do NOME, não do casamento.
    assert evento.ufc_event_id == "1124"


def test_recusa_alinhar_linha_semeada_do_kaggle(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """Linha do seed do Kaggle não é realinhada: o nome é a única chave que o criador dela tem.

    ``seed_events.load_events`` chaveia em ``(name, date)`` **exata** e o CSV não traz
    identificador de reserva, então um re-seed inseriria duplicata do evento e de todas as lutas
    dele. Irrecuperável contra cosmético: a mesma régua que decidiu as outras guardas desta SPEC.

    Medido no acervo: **1 dos 38** eventos divergentes é ``source='kaggle'`` (o evento 84,
    ``'UFC Fight Night: Grasso vs. Shevchenko 2'`` contra ``'Noche UFC: ...'`` da oficial).
    """
    evento = _semeia(
        db_session,
        "UFC Fight Night: Grasso vs. Shevchenko 2",
        date(2022, 12, 10),
        source="kaggle",
        cito_id=None,
    )
    roster = _semeia_card(db_session, evento)

    with caplog.at_level(logging.WARNING, logger="ingestion.ufc_official.discovery"):
        relatorio = map_official_event_ids(
            db_session, _scan(_item("Noche UFC: Grasso vs. Shevchenko 2", roster=roster))
        )

    assert evento.name == "UFC Fight Night: Grasso vs. Shevchenko 2"
    assert relatorio.renamed == ()
    assert [(r.event_id, r.refusal) for r in relatorio.rename_refused] == [
        (evento.id, NameAlignRefusal.SEEDED_FROM_KAGGLE)
    ]
    assert "Noche UFC: Grasso vs. Shevchenko 2" in caplog.text


def test_recusa_alinhar_quando_o_nome_colidiria_com_outro_evento_da_mesma_data(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """Colisão com ``UniqueConstraint("name", "date")`` vira recusa nomeada, não ``IntegrityError``.

    Sem a guarda, a violação apareceria no ``flush``/commit e derrubaria a execução **inteira**,
    levando consigo os ``ufc_event_id`` que a mesma transação acabou de escrever. Medido hoje:
    zero colisões entre as 38 renomeações -- a guarda protege de um defeito que mata a execução,
    por isso ela existe antes de o caso aparecer.
    """
    # Sem o ponto: normaliza igual ao nome do item, então casa pelo tier 1 e seria realinhado.
    candidato = _semeia(db_session, "UFC 320: Ankalaev vs Pereira 2", date(2022, 12, 10))
    # Já ocupa exatamente a chave ``(nome oficial, data)`` que o realinhamento pediria.
    ocupante = _semeia(
        db_session, "UFC 320: Ankalaev vs. Pereira 2", date(2022, 12, 10), cito_id="c2"
    )

    with caplog.at_level(logging.WARNING, logger="ingestion.ufc_official.discovery"):
        relatorio = map_official_event_ids(
            db_session, _scan(_item("UFC 320: Ankalaev vs. Pereira 2"))
        )
    db_session.flush()

    assert candidato.name == "UFC 320: Ankalaev vs Pereira 2"
    assert ocupante.name == "UFC 320: Ankalaev vs. Pereira 2"
    assert [(r.event_id, r.refusal) for r in relatorio.rename_refused] == [
        (candidato.id, NameAlignRefusal.NAME_COLLISION)
    ]
    assert "UFC 320: Ankalaev vs. Pereira 2" in caplog.text
