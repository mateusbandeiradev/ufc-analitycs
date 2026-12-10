"""Testes de API do ``POST /api/v1/catalog/discover`` (SPEC 012, Sprint 02).

Expõe como endpoint de manutenção a varredura de catálogo que resolve ``events.ufc_event_id`` --
até o M10 só existia na CLI. É o endpoint que desbloqueia os onze eventos agendados sem
identificador (os seis defasados entre eles), para os quais o ``sync`` responde 409 hoje.

**Sem gate de quota** (D-05): a fonte oficial é gratuita, sem autenticação e sem rate limit
observado, e o cliente dela foi escrito sem ``CallBudget`` deliberadamente.

Nenhum teste toca a rede: o modo offline lê um diretório de fixtures como cache, e o caminho
online usa ``httpx.MockTransport`` que responde a id desconhecido exatamente como a fonte real --
**200 com ``{"LiveEventDetail": {}}``**, nunca 404.
"""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from apps.events.api import get_official_cache, get_official_client
from apps.events.models import Event
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.client import UfcOfficialClient
from ingestion.ufc_official.discovery import FRONTIER_MISS_STREAK
from mma_analytics.app import create_app
from mma_analytics.db import get_session

_FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "ingestion" / "fixtures"
_CATALOGO = _FIXTURES / "ufc_official_catalog"
_BASE_URL = "https://d29dxerjsp82wz.cloudfront.net"

# UFC 282, id 1124: o evento da captura, dentro da janela da RF-03 (2010-03-21 em diante).
_UFC_EVENT_ID = "1124"
_NOME = "UFC 282: Blachowicz vs. Ankalaev"
_DATA = date(2022, 12, 10)

# Ausência na fonte: HTTP 200 com o envelope vazio (medido; a fonte nunca devolve 404).
_ENVELOPE_VAZIO: dict[str, dict[str, object]] = {"LiveEventDetail": {}}


class _TransporteContador:
    """``MockTransport`` que **conta** requisições e responde ausência a todo id.

    É o contador deste objeto que o teste compara com ``requests_spent``: sem a comparação, o
    campo poderia subdeclarar o custo (contar só os ids que trouxeram payload) e ninguém notaria.
    """

    def __init__(self) -> None:
        self.requisicoes = 0

    def _handler(self, request: httpx.Request) -> httpx.Response:
        self.requisicoes += 1
        return httpx.Response(200, json=_ENVELOPE_VAZIO)

    @property
    def client(self) -> UfcOfficialClient:
        return UfcOfficialClient(base_url=_BASE_URL, transport=httpx.MockTransport(self._handler))


@contextmanager
def _client(
    db_session: Session, *, cache_dir: Path, client: UfcOfficialClient | None
) -> Iterator[TestClient]:
    """``TestClient`` com sessão, cache e cliente da fonte oficial sobrepostos.

    ``client=None`` é o **modo offline**: nada é buscado e o catálogo passa a ser exatamente o
    que o diretório já contém -- o mesmo modo que a CLI oferece por ``--fixture-dir``.
    """
    app = create_app()
    app.dependency_overrides[get_session] = lambda: db_session
    app.dependency_overrides[get_official_cache] = lambda: OfficialEventCache(cache_dir)
    app.dependency_overrides[get_official_client] = lambda: client
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


def _semeia_evento_sem_identificador(session: Session) -> Event:
    """O evento persistido da janela, com nome e data concordantes e ``ufc_event_id`` nulo."""
    evento = Event(name=_NOME, date=_DATA, location=None, source="kaggle")
    session.add(evento)
    session.flush()
    return evento


def _cache_com_a_captura(tmp_path: Path) -> Path:
    """Diretório de cache contendo a captura verbatim do id 1124."""
    shutil.copy(_CATALOGO / f"event_live_{_UFC_EVENT_ID}.json", tmp_path)
    return tmp_path


# --------------------------------------------------------------------------- #
# CA-09 -- o discover mapeia os pendentes e reporta
# --------------------------------------------------------------------------- #


def test_discover_offline_mapeia_o_evento_pendente_sem_gastar_requisicao(
    db_session: Session, tmp_path: Path
) -> None:
    """CA-09: 200 com ``mapped=1``, e o identificador de fato gravado no banco.

    ``requests_spent`` é **0** no modo offline: sem cliente nada é requisitado, e os ids ausentes
    do disco são buracos, não requisições.
    """
    evento = _semeia_evento_sem_identificador(db_session)

    with _client(db_session, cache_dir=_cache_com_a_captura(tmp_path), client=None) as client:
        resposta = client.post("/api/v1/catalog/discover")

    assert resposta.status_code == 200
    # O evento é de 2022: fora do recorte de 365 dias da sincronização automática, então o
    # passo só carimba -- não cria, não insere, não promove.
    assert resposta.json() == {
        "mapped": 1,
        "still_unmapped": 0,
        "requests_spent": 0,
        "events_created": 0,
        "bouts_inserted": 0,
        "bouts_promoted": 0,
        "bouts_cancelled": 0,
        "events_failed": 0,
        "bouts_stats_filled": 0,
    }
    db_session.flush()
    db_session.expire_all()
    recarregado = db_session.get(Event, evento.id)
    assert recarregado is not None
    assert recarregado.ufc_event_id == _UFC_EVENT_ID


def test_discover_mede_o_estado_e_nao_a_narracao_do_relatorio(
    db_session: Session, tmp_path: Path
) -> None:
    """CA-09 / DP-11: no rerun, ``mapped`` é **0** -- nada ganhou identificador.

    É a asserção que distingue "medi o estado" de "repeti a narração": ``report.matched`` conta
    "corroborado pela fonte" e num rerun devolveria o total inteiro de novo, fazendo a interface
    ler "mapeei 638" quando nada mudou. É a lição do cache ``bout_features`` -- a narração dizia
    uma coisa, o estado dizia outra. Com ``mapped = report.matched``, este teste falha.
    """
    _semeia_evento_sem_identificador(db_session)
    cache_dir = _cache_com_a_captura(tmp_path)

    with _client(db_session, cache_dir=cache_dir, client=None) as client:
        primeira = client.post("/api/v1/catalog/discover")
        segunda = client.post("/api/v1/catalog/discover")

    assert primeira.json()["mapped"] == 1
    assert segunda.json() == {
        "mapped": 0,
        "still_unmapped": 0,
        "requests_spent": 0,
        "events_created": 0,
        "bouts_inserted": 0,
        "bouts_promoted": 0,
        "bouts_cancelled": 0,
        "events_failed": 0,
        "bouts_stats_filled": 0,
    }


def test_discover_online_declara_todas_as_requisicoes_inclusive_as_ausencias(
    db_session: Session, tmp_path: Path
) -> None:
    """CA-09 / DP-10: ``requests_spent`` conta busca que trouxe payload **e** busca que não.

    Cada id ausente sondado **foi** uma requisição (fronteira e buracos), e contar só os que
    trouxeram payload subdeclararia o custo. A igualdade com o contador do próprio
    ``MockTransport`` é o que prova isso -- um número inventado passaria por qualquer asserção
    de "maior que zero".

    Cache vazio e fonte que responde ausência a tudo: a varredura fria para na sequência de
    ``FRONTIER_MISS_STREAK`` ausências, que é o único critério de parada possível (a fonte
    responde 200 com envelope vazio para qualquer id, inclusive 99999).
    """
    _semeia_evento_sem_identificador(db_session)
    transporte = _TransporteContador()

    with _client(db_session, cache_dir=tmp_path, client=transporte.client) as client:
        resposta = client.post("/api/v1/catalog/discover")

    assert resposta.status_code == 200
    assert resposta.json() == {
        "mapped": 0,
        "still_unmapped": 1,
        "requests_spent": FRONTIER_MISS_STREAK,
        "events_created": 0,
        "bouts_inserted": 0,
        "bouts_promoted": 0,
        "bouts_cancelled": 0,
        "events_failed": 0,
        "bouts_stats_filled": 0,
    }
    assert transporte.requisicoes == FRONTIER_MISS_STREAK


def test_discover_nao_exige_gate_de_quota(
    db_session: Session, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """CA-09 / D-05: nenhuma confirmação de gasto é exigida, e nada é registrado como autorizado.

    O teste passa sem confirmação alguma -- se alguém acrescentasse
    ``enforce_human_gate(fixture=False, confirmed=False)`` ao caminho do ``discover``, ele
    levantaria e este teste quebraria. A segunda asserção é o discriminante: a terceira porta do
    gate registra quem autorizou, e esse registro **não** pode aparecer aqui, porque a fonte
    oficial não tem quota a proteger.
    """
    _semeia_evento_sem_identificador(db_session)
    transporte = _TransporteContador()

    with (
        caplog.at_level(logging.INFO),
        _client(db_session, cache_dir=tmp_path, client=transporte.client) as client,
    ):
        resposta = client.post("/api/v1/catalog/discover")

    assert resposta.status_code == 200
    assert "autorizado pela interface" not in caplog.text
    assert "confirmar-gasto-de-quota" not in caplog.text


# --------------------------------------------------------------------------- #
# CA-P2 -- o contrato servido inclui os dois endpoints de escrita
# --------------------------------------------------------------------------- #


def test_openapi_servido_declara_os_dois_endpoints_de_escrita(db_session: Session) -> None:
    """CA-P2: o OpenAPI da app traz os dois paths e os dois schemas novos.

    É a guarda contra a dívida que reincidiu duas vezes na SPEC 011: sprint backend-only que não
    regenera o contrato falha em silêncio até a sprint de frontend tentar consumi-lo. Aqui a
    asserção é sobre o contrato **servido**; a regeneração de ``web/openapi.json`` é passo do
    gate, verificada por ``make openapi`` + o gate do frontend.
    """
    with _client(db_session, cache_dir=Path(), client=None) as client:
        contrato = client.get("/openapi.json").json()

    assert "post" in contrato["paths"]["/api/v1/events/{event_id}/sync"]
    assert "post" in contrato["paths"]["/api/v1/catalog/discover"]
    assert "EventSyncReportOut" in contrato["components"]["schemas"]
    assert "CatalogDiscoverReportOut" in contrato["components"]["schemas"]
    # O relatório de sincronização declara a fonte usada como enum fechado, nunca string livre.
    fonte = contrato["components"]["schemas"]["EventSyncReportOut"]["properties"]["source_used"]
    assert sorted(fonte["enum"]) == ["cito", "none", "ufc_official"]


def test_fixtures_de_catalogo_continuam_legiveis_como_cache(tmp_path: Path) -> None:
    """Guarda do insumo: a captura copiada é JSON válido e tem o id que o teste afirma.

    Sem isso, um arquivo corrompido ou renomeado faria os testes acima falharem com uma mensagem
    sobre contagem de eventos, longe da causa real.
    """
    caminho = _cache_com_a_captura(tmp_path) / f"event_live_{_UFC_EVENT_ID}.json"
    bruto = json.loads(caminho.read_text(encoding="utf-8"))

    assert str(bruto["LiveEventDetail"]["EventId"]) == _UFC_EVENT_ID
    assert bruto["LiveEventDetail"]["Name"] == _NOME


def test_status_da_sincronizacao_reflete_a_ultima_execucao(
    db_session: Session, tmp_path: Path
) -> None:
    """A SPA dispara o passo quando a última execução é antiga; é este GET que ela consulta."""
    from apps.events import auto_sync

    auto_sync.reset_state_for_tests()
    with _client(db_session, cache_dir=_cache_com_a_captura(tmp_path), client=None) as client:
        antes = client.get("/api/v1/catalog/sync-status").json()
        client.post("/api/v1/catalog/discover")
        depois = client.get("/api/v1/catalog/sync-status").json()

    assert antes["last_finished_at"] is None
    assert antes["running"] is False
    assert depois["last_finished_at"] is not None
    assert depois["last_error"] is None
    assert depois["interval_hours"] > 0
