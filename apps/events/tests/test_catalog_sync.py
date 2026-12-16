"""A sincronização automática do catálogo oficial (correção da SPEC 012, 2026-12-10).

O humano relatou: "não tá buscando os Fight Night, alguns eventos estão com problema e o cache
está desatualizado -- era pra fazer isso automático". Medido no mesmo dia:

- o ``discover`` só carimbava ``ufc_event_id`` em evento que já existia;
- o criador de eventos existia só como CLI e só olhava o futuro, então os Fight Nights 1348
  (21/11) e 1352 (05/12) já tinham acontecido e nunca entraram;
- completar o card e promover dependiam de um clique por evento.

``sync_official_catalog`` junta tudo num passo **só com a fonte oficial**, sem quota: varre,
carimba, cria o que falta no recorte de 365 dias, completa o card (cancelando trocas de
adversário) e promove. A Cito **nunca** entra aqui -- o gate humano de quota continua no clique.

Sem rede: o modo offline lê um diretório com a captura verbatim do UFC 282 (id 1124), e o
"hoje" é injetado.
"""

from __future__ import annotations

import ast
import inspect
import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutStatus
from apps.bouts.models import Bout, BoutFighter
from apps.events import services
from apps.events.models import Event
from apps.events.services import sync_official_catalog
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.dto import UfcOfficialError
from tests.ingestion.test_ufc_official_granular_sync import _granular

_CATALOGO = Path(__file__).resolve().parents[3] / "tests" / "ingestion" / "fixtures"
_CATALOGO = _CATALOGO / "ufc_official_catalog"
_UFC_EVENT_ID = "1124"
_DATA = date(2022, 12, 10)
# A captura do catálogo é recortada: o card dela tem duas lutas.
_LUTAS_NO_CARD = 2
_DEPOIS_DO_EVENTO = _DATA + timedelta(days=10)


def _cache(tmp_path: Path) -> OfficialEventCache:
    shutil.copy(_CATALOGO / f"event_live_{_UFC_EVENT_ID}.json", tmp_path)
    return OfficialEventCache(tmp_path)


def _evento(session: Session) -> Event | None:
    return session.scalars(select(Event).where(Event.ufc_event_id == _UFC_EVENT_ID)).one_or_none()


def _lutas(session: Session, event_id: int, status: BoutStatus) -> int:
    return int(
        session.scalar(select(func.count()).where(Bout.event_id == event_id, Bout.status == status))
        or 0
    )


def test_evento_recente_que_falta_e_criado_com_card_e_resultado(
    db_session: Session, tmp_path: Path
) -> None:
    """O Fight Night que passou sem ninguém clicar entra inteiro, num passo só."""
    relatorio = sync_official_catalog(
        db_session, client=None, cache=_cache(tmp_path), today=_DEPOIS_DO_EVENTO
    )

    evento = _evento(db_session)
    assert evento is not None and evento.date == _DATA
    assert relatorio.events_created == 1
    assert relatorio.bouts_inserted == _LUTAS_NO_CARD
    assert relatorio.bouts_promoted == _lutas(db_session, evento.id, BoutStatus.COMPLETED)
    assert relatorio.bouts_promoted > 0
    assert relatorio.events_failed == 0
    assert relatorio.requests_spent == 0


def test_segunda_execucao_nao_escreve_nada(db_session: Session, tmp_path: Path) -> None:
    """Idempotente por estado: a segunda passada reencontra tudo e não cria, insere nem promove."""
    cache = _cache(tmp_path)
    sync_official_catalog(db_session, client=None, cache=cache, today=_DEPOIS_DO_EVENTO)

    segundo = sync_official_catalog(db_session, client=None, cache=cache, today=_DEPOIS_DO_EVENTO)

    assert (segundo.events_created, segundo.bouts_inserted, segundo.bouts_promoted) == (0, 0, 0)
    assert segundo.bouts_cancelled == 0


def test_evento_fora_do_recorte_de_365_dias_nao_e_criado(
    db_session: Session, tmp_path: Path
) -> None:
    """Medido: a janela inteira desde 2010 criaria nove eventos antigos indevidos."""
    relatorio = sync_official_catalog(
        db_session, client=None, cache=_cache(tmp_path), today=_DATA + timedelta(days=400)
    )

    assert relatorio.events_created == 0
    assert _evento(db_session) is None


def test_evento_persistido_com_luta_agendada_e_promovido(
    db_session: Session, tmp_path: Path
) -> None:
    """Evento que já existia, com card agendado, é promovido sem clique."""
    evento = Event(
        name="UFC 282: Blachowicz vs. Ankalaev",
        date=_DATA,
        location=None,
        source="cito",
        ufc_event_id=_UFC_EVENT_ID,
    )
    db_session.add(evento)
    db_session.flush()

    relatorio = sync_official_catalog(
        db_session, client=None, cache=_cache(tmp_path), today=_DEPOIS_DO_EVENTO
    )

    assert relatorio.events_created == 0
    assert relatorio.bouts_inserted == _LUTAS_NO_CARD
    assert _lutas(db_session, evento.id, BoutStatus.SCHEDULED) == (
        _LUTAS_NO_CARD - relatorio.bouts_promoted
    )


def test_falha_num_evento_nao_derruba_os_outros(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fonte fora do ar para um evento é contada e o passo segue; nada meio-escrito fica."""

    def _fora_do_ar(*_args: object, **_kwargs: object) -> object:
        raise UfcOfficialError("origem fora do ar")

    monkeypatch.setattr(services, "_load_official_for_sync", _fora_do_ar)

    relatorio = sync_official_catalog(
        db_session, client=None, cache=_cache(tmp_path), today=_DEPOIS_DO_EVENTO
    )

    assert relatorio.events_created == 1
    assert relatorio.events_failed == 1
    evento = _evento(db_session)
    assert evento is not None
    assert _lutas(db_session, evento.id, BoutStatus.SCHEDULED) == 0


def test_o_passo_automatico_nunca_toca_a_cito() -> None:
    """Estrutural: nenhum nome da Cito no corpo de ``sync_official_catalog``.

    O gate humano de quota (CLAUDE.md) vale para toda execução que toque a Cito real; um passo
    que roda sozinho a cada 6 horas não pode ser uma delas.
    """
    arvore = ast.parse(inspect.getsource(sync_official_catalog).lstrip())
    nomes = {no.id for no in ast.walk(arvore) if isinstance(no, ast.Name)}
    nomes |= {no.attr for no in ast.walk(arvore) if isinstance(no, ast.Attribute)}
    assert not {nome for nome in nomes if "cito" in nome.lower()}


# --------------------------------------------------------------------------- #
# As estatísticas vêm junto (2026-12-10: "as lutas estão sem os stats")
# --------------------------------------------------------------------------- #
#
# Medido: do evento 808 em diante, 92 lutas realizadas sem box-score nem round a round. O
# escritor do granular oficial existia só como CLI e nunca rodava depois da promoção.


def _sem_stats(session: Session, event_id: int) -> int:
    return int(
        session.scalar(
            select(func.count(func.distinct(Bout.id)))
            .join(BoutFighter, BoutFighter.bout_id == Bout.id)
            .where(
                Bout.event_id == event_id,
                Bout.status == BoutStatus.COMPLETED,
                BoutFighter.sig_strikes_landed.is_(None),
            )
        )
        or 0
    )


def test_lutas_promovidas_recebem_as_estatisticas_no_mesmo_passo(
    db_session: Session, tmp_path: Path
) -> None:
    consultas: list[int] = []

    def _fetch(fight_id: int):  # type: ignore[no-untyped-def]
        consultas.append(fight_id)
        return _granular(fight_id)

    relatorio = sync_official_catalog(
        db_session,
        client=None,
        cache=_cache(tmp_path),
        today=_DEPOIS_DO_EVENTO,
        fetch_granular=_fetch,
    )

    evento = _evento(db_session)
    assert evento is not None
    assert relatorio.bouts_stats_filled == relatorio.bouts_promoted > 0
    assert _sem_stats(db_session, evento.id) == 0
    assert len(consultas) == relatorio.bouts_promoted


def test_evento_antigo_sem_estatisticas_e_revisitado(db_session: Session, tmp_path: Path) -> None:
    """O 808 já tinha passado dos 21 dias e não tinha luta agendada: ficava fora para sempre."""
    cache = _cache(tmp_path)
    sync_official_catalog(db_session, client=None, cache=cache, today=_DEPOIS_DO_EVENTO)
    evento = _evento(db_session)
    assert evento is not None and _sem_stats(db_session, evento.id) > 0

    relatorio = sync_official_catalog(
        db_session,
        client=None,
        cache=cache,
        today=_DATA + timedelta(days=60),
        fetch_granular=_granular,
    )

    assert relatorio.bouts_stats_filled > 0
    assert _sem_stats(db_session, evento.id) == 0


def test_sem_fonte_de_granular_nada_e_buscado(db_session: Session, tmp_path: Path) -> None:
    """Modo offline sem buscador: as estatísticas ficam para a próxima execução com rede."""
    relatorio = sync_official_catalog(
        db_session, client=None, cache=_cache(tmp_path), today=_DEPOIS_DO_EVENTO
    )

    assert relatorio.bouts_stats_filled == 0
