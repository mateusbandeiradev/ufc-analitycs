"""O estado e o agendador da sincronização automática (correção da SPEC 012, 2026-12-10).

O humano decidiu que o passo roda **nos dois lugares**: agendado na API (ao subir e a cada 6
horas) e pela SPA quando a última execução for antiga. Os dois caminhos passam por
``run_catalog_sync``, que serializa as execuções e guarda o estado que a SPA consulta.
"""

from __future__ import annotations

import threading

import pytest

from apps.events import auto_sync
from apps.events.auto_sync import AutoSyncScheduler, run_catalog_sync, sync_status
from apps.events.services import CatalogSyncReport

_VAZIO = CatalogSyncReport(
    mapped=0,
    still_unmapped=0,
    requests_spent=0,
    events_created=0,
    bouts_inserted=0,
    bouts_promoted=0,
    bouts_cancelled=0,
    events_failed=0,
    bouts_stats_filled=0,
)


@pytest.fixture(autouse=True)
def _estado_limpo() -> None:
    auto_sync.reset_state_for_tests()


def test_execucao_bem_sucedida_registra_inicio_e_fim() -> None:
    assert sync_status().last_finished_at is None

    relatorio = run_catalog_sync(lambda: _VAZIO)

    estado = sync_status()
    assert relatorio is _VAZIO
    assert estado.running is False
    assert estado.last_started_at is not None
    assert estado.last_finished_at is not None
    assert estado.last_finished_at >= estado.last_started_at
    assert estado.last_error is None


def test_falha_registra_o_erro_e_sobe() -> None:
    def _quebra() -> CatalogSyncReport:
        raise RuntimeError("origem com contrato novo")

    with pytest.raises(RuntimeError):
        run_catalog_sync(_quebra)

    estado = sync_status()
    assert estado.running is False
    assert estado.last_error == "origem com contrato novo"
    # O fim é o da última execução **bem-sucedida**: falha não conta como "sincronizado".
    assert estado.last_finished_at is None


def test_execucoes_sao_serializadas() -> None:
    """O agendador e o botão nunca varrem ao mesmo tempo: duas varreduras dobrariam as
    requisições e disputariam as mesmas linhas."""
    dentro = threading.Event()
    libera = threading.Event()
    simultaneas: list[int] = []
    ativas = [0]

    def _lenta() -> CatalogSyncReport:
        ativas[0] += 1
        simultaneas.append(ativas[0])
        dentro.set()
        libera.wait(timeout=5)
        ativas[0] -= 1
        return _VAZIO

    primeira = threading.Thread(target=run_catalog_sync, args=(_lenta,))
    primeira.start()
    assert dentro.wait(timeout=5)
    assert sync_status().running is True
    segunda = threading.Thread(target=run_catalog_sync, args=(_lenta,))
    segunda.start()
    libera.set()
    primeira.join(timeout=5)
    segunda.join(timeout=5)

    assert max(simultaneas) == 1


def test_agendador_roda_ao_subir_e_para_limpo() -> None:
    rodou = threading.Event()

    def _uma() -> CatalogSyncReport:
        rodou.set()
        return _VAZIO

    agendador = AutoSyncScheduler(run=_uma, interval_seconds=3600, initial_delay_seconds=0)
    agendador.start()
    try:
        assert rodou.wait(timeout=5)
    finally:
        agendador.stop()
    assert not agendador.is_alive()


def test_falha_no_agendador_nao_mata_o_laco() -> None:
    """Uma execução que quebra é registrada e a próxima ainda acontece."""
    chamadas: list[int] = []
    segunda = threading.Event()

    def _quebra_na_primeira() -> CatalogSyncReport:
        chamadas.append(1)
        if len(chamadas) == 1:
            raise RuntimeError("fora do ar")
        segunda.set()
        return _VAZIO

    agendador = AutoSyncScheduler(
        run=_quebra_na_primeira, interval_seconds=0.05, initial_delay_seconds=0
    )
    agendador.start()
    try:
        assert segunda.wait(timeout=5)
    finally:
        agendador.stop()
