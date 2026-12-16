"""App factory FastAPI da MMA Analytics Platform.

``create_app`` monta a API v1: inclui o agregador ``/api/v1`` e expõe o contrato
OpenAPI em ``/docs`` e ``/openapi.json``. A versão do OpenAPI é ``1``, casando com
o prefixo de versionamento das rotas.

A API nasceu **somente-leitura** e deixou de ser: o M6 trouxe o primeiro endpoint
que escreve (``/predict/event/{id}``, que registra cada predição) e o M10 trouxe os
dois primeiros ``POST`` (``/events/{id}/sync`` e ``/catalog/discover``). Não há
auth no MVP, então quem escreve é quem alcança a rota -- e é por isso que o gasto
de quota da Cito tem gate explícito no caminho que o consome.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from apps.events.api import scheduled_catalog_sync
from apps.events.auto_sync import AutoSyncScheduler
from mma_analytics.api_v1 import api_v1_router
from mma_analytics.settings import settings
from mma_analytics.spa import mount_spa

# Espera antes da primeira execução: deixa a API terminar de subir e responder antes de a
# varredura ocupar a origem com dezenas de requisições sequenciais.
_AUTO_SYNC_INITIAL_DELAY_SECONDS = 15.0


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Liga o agendador da sincronização automática fora de teste (decisão de 2026-12-10)."""
    if settings.app_env == "test" or not settings.auto_sync_enabled:
        yield
        return
    agendador = AutoSyncScheduler(
        run=scheduled_catalog_sync,
        interval_seconds=settings.auto_sync_interval_hours * 3600,
        initial_delay_seconds=_AUTO_SYNC_INITIAL_DELAY_SECONDS,
    )
    agendador.start()
    try:
        yield
    finally:
        agendador.stop()


def create_app() -> FastAPI:
    """Constrói a instância FastAPI com o router ``/api/v1`` montado.

    Se a SPA já estiver buildada em ``web/dist``, ela é servida por este mesmo
    processo (ver ``mount_spa``); sem o build (CI/uso API-only), a app é só a API.
    O mount da SPA vem **depois** do router para a API ter prioridade de rota, e é
    pulado sob ``APP_ENV=test`` para isolar a suíte da presença de um build local.
    """
    app = FastAPI(title="MMA Analytics API", version="1", lifespan=_lifespan)
    app.include_router(api_v1_router, prefix="/api/v1")
    if settings.app_env != "test":
        mount_spa(app)
    return app
