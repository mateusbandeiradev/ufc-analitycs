"""Sincronização automática do catálogo oficial: estado, serialização e agendador.

Decisão do humano (2026-12-10): o passo ``services.sync_official_catalog`` roda **nos dois
lugares** -- agendado na API (ao subir e a cada ``auto_sync_interval_hours``) e pela SPA quando a
última execução for antiga. Este módulo é o ponto comum dos dois:

- ``run_catalog_sync`` **serializa**: o agendador e o botão nunca varrem ao mesmo tempo (duas
  varreduras dobrariam as requisições à origem e disputariam as mesmas linhas);
- ``sync_status`` expõe o estado que a SPA consulta para decidir se dispara;
- ``AutoSyncScheduler`` é a thread do agendamento, ligada ao ``lifespan`` da app.

O estado vive **em memória**, por processo. Isso basta: a API sobe com um worker, e reiniciar
o processo dispara uma execução na subida -- o estado perdido é recriado em segundos.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from apps.events.services import CatalogSyncReport

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AutoSyncState:
    """O que a SPA precisa para decidir se dispara.

    ``last_finished_at`` é o fim da última execução **bem-sucedida**: uma falha não conta como
    "sincronizado", senão a SPA deixaria de disparar justamente quando precisa.
    """

    running: bool = False
    last_started_at: datetime | None = None
    last_finished_at: datetime | None = None
    last_error: str | None = None
    last_report: CatalogSyncReport | None = None


_execucao = threading.Lock()
_estado_lock = threading.Lock()
_estado = AutoSyncState()


def _atualiza(**campos: object) -> None:
    global _estado
    with _estado_lock:
        _estado = replace(_estado, **campos)  # type: ignore[arg-type]


def sync_status() -> AutoSyncState:
    """O estado atual, imutável."""
    with _estado_lock:
        return _estado


def reset_state_for_tests() -> None:
    """Zera o estado do processo. Só para isolar testes."""
    global _estado
    with _estado_lock:
        _estado = AutoSyncState()


def run_catalog_sync(run: Callable[[], CatalogSyncReport]) -> CatalogSyncReport:
    """Roda o passo com exclusão mútua, registrando início, fim, erro e relatório."""
    with _execucao:
        _atualiza(running=True, last_started_at=datetime.now(UTC))
        try:
            relatorio = run()
        except Exception as exc:
            _atualiza(running=False, last_error=str(exc))
            raise
        _atualiza(
            running=False,
            last_finished_at=datetime.now(UTC),
            last_error=None,
            last_report=relatorio,
        )
        return relatorio


class AutoSyncScheduler(threading.Thread):
    """Thread daemon que roda o passo ao subir e depois a cada ``interval_seconds``.

    Uma execução que falha é registrada e logada, e o laço segue: a origem fora do ar às 3h não
    pode desligar a sincronização das 9h.
    """

    def __init__(
        self,
        *,
        run: Callable[[], CatalogSyncReport],
        interval_seconds: float,
        initial_delay_seconds: float,
    ) -> None:
        super().__init__(name="auto-sync-catalogo-oficial", daemon=True)
        self._run = run
        self._interval = interval_seconds
        self._initial_delay = initial_delay_seconds
        self._parar = threading.Event()

    def run(self) -> None:
        if self._parar.wait(self._initial_delay):
            return
        while True:
            try:
                run_catalog_sync(self._run)
            except Exception:
                logger.exception(
                    "Sincronização automática falhou; a próxima execução tenta de novo."
                )
            if self._parar.wait(self._interval):
                return

    def stop(self) -> None:
        """Pede a parada e espera a thread sair (no máximo o fim da execução corrente)."""
        self._parar.set()
        self.join(timeout=30)
