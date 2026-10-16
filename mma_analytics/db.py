"""Base declarativa, engine e sessão síncronos do SQLAlchemy.

A sessão é síncrona por decisão de arquitetura (casa com Alembic e com o Pandas
da camada de análise). ``Base.metadata`` é a fonte da verdade do schema,
consumida pela migration inicial do Alembic.
"""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from mma_analytics.settings import settings


class Base(DeclarativeBase):
    """Base declarativa comum a todos os models do domínio."""


engine = create_engine(settings.database_url, future=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def get_session() -> Iterator[Session]:
    """Dependência FastAPI: sessão síncrona por request, fechada no teardown.

    A sessão **não commita**: a API v1 nasceu somente-leitura e a dependência
    apenas abre e fecha. As exceções são os endpoints que escrevem, e em todos eles
    o commit é **explícito no service**, porque sem ele a gravação se perderia no
    teardown:

    - ``GET /predict/event/{event_id}`` (M6) -- registra cada predição do card
      (``apps.predictions.services.predict_event_card``).
    - ``POST /events/{event_id}/sync`` (M10) -- promove as lutas agendadas
      (``apps.events.services.sync_event_outcomes``).
    - ``POST /catalog/discover`` (M10) -- grava ``events.ufc_event_id``
      (``apps.events.services.discover_official_event_ids``).

    Nos testes, esta dependência é sobreposta (``dependency_overrides``) pela sessão
    transacional da fixture, e o commit dentro dela não encerra a transação externa
    do teste.
    """
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
