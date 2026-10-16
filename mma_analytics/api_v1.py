"""Router agregador da API v1.

Ponto único onde os routers de cada app de domínio são montados sob ``/api/v1``.
As slices da SPEC acrescentam aqui seus routers (fighters, events, bouts, os
cruzamentos, o serving de predições e a manutenção de catálogo), reusando este
agregador.

``catalog_router`` vem do **mesmo módulo** que ``events_router``
(``apps.events.api``): o que o ``discover`` escreve é ``events.ufc_event_id``, e um
app novo para um endpoint só seria elemento sem conteúdo. O precedente é
``apps.bouts.api``, que declara ``router`` e ``head_to_head_router`` juntos.
"""

from __future__ import annotations

from fastapi import APIRouter

from apps.bouts.api import head_to_head_router
from apps.bouts.api import router as bouts_router
from apps.events.api import catalog_router
from apps.events.api import router as events_router
from apps.fighters.api import router as fighters_router
from apps.predictions.api import router as predictions_router

api_v1_router = APIRouter()
api_v1_router.include_router(fighters_router)
api_v1_router.include_router(events_router)
api_v1_router.include_router(catalog_router)
api_v1_router.include_router(bouts_router)
api_v1_router.include_router(head_to_head_router)
api_v1_router.include_router(predictions_router)
