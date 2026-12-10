"""Testes de service da sincronização de evento (SPEC 012, Sprint 02).

O que vive aqui é a **aritmética do relatório** -- a derivação de ``source_used`` nas três
saídas, a soma de ``without_outcome`` e o evento sem ``cito_slug`` --, exercitada sem subir a
API: é regra de orquestração, e o caminho HTTP já é coberto por ``test_api_sync.py``.

Reusa o espião e o semeador de ``test_api_sync`` (mesmo pacote). O espião vive no nível do
**carregador**, nunca do HTTP -- ver a docstring daquele módulo.
"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutStatus, Corner
from apps.bouts.models import Bout, BoutFighter
from apps.events.models import Event
from apps.events.services import sync_event_outcomes
from apps.events.tests.test_api_sync import (
    _ROTULO_INVENTADO,
    _ULTIMA_FIGHT_ID,
    CITO_SLUG,
    _card_oficial_sem_desfecho_na_ultima_luta,
    _desfechos_da_cito_com_token_de_metodo_inventado,
    _desfechos_da_cito_para_a_ultima_luta,
    _FonteEspia,
    _semeia_evento_agendado,
)
from apps.fighters.models import Fighter
from ingestion.cito.outcome_fallback import CITO_CALLS_PER_EVENT, CitoOutcomeError
from ingestion.normalize import normalize_name
from tests.ingestion.test_ufc_official_promotion import _FIGHTS_IN_CARD, _SOURCE, _oficial


def _com_cito_slug(session: Session, event_id: int, slug: str | None) -> Event:
    """Ajusta o ``cito_slug`` do evento semeado (o semeador da Sprint 01 não o grava)."""
    evento = session.get(Event, event_id)
    assert evento is not None
    evento.cito_slug = slug
    session.flush()
    return evento


def _luta_agendada_fora_do_card(session: Session, event_id: int) -> int:
    """Uma luta ``scheduled`` extra no evento, com lutadores que a fonte **não** lista.

    É o que produz o diagnóstico ``unmatched``: luta agendada que não existe no card da fonte
    (grafia divergente ou card remontado). Distinta de "a fonte não tinha o desfecho".
    """
    luta = Bout(event_id=event_id, status=BoutStatus.SCHEDULED, source=_SOURCE)
    session.add(luta)
    session.flush()
    for nome, lado in (("Lutador Fantasma", Corner.RED), ("Adversario Fantasma", Corner.BLUE)):
        lutador = Fighter(
            name=nome,
            name_normalized=normalize_name(nome),
            nickname=None,
            date_of_birth=None,
            wins=0,
            losses=0,
            draws=0,
            source=_SOURCE,
        )
        session.add(lutador)
        session.flush()
        session.add(
            BoutFighter(bout_id=luta.id, fighter_id=lutador.id, corner=lado, source=_SOURCE)
        )
    session.flush()
    return luta.id


# --------------------------------------------------------------------------- #
# DP-04 -- a derivação de ``source_used`` (significado: SOURCE_USED_DESCRIPTION)
# --------------------------------------------------------------------------- #


def test_source_used_e_none_quando_nenhuma_fonte_foi_acionada(db_session: Session) -> None:
    """Card completo e nada agendado: ``"none"`` distingue isso de "a fonte não tinha nada".

    Nenhuma fonte foi **acionada** -- não havia luta agendada que alguma delas tentaria resolver
    --, e isso não é "nenhuma requisição aconteceu": a autoridade é lida em toda execução para
    comparar o card persistido com o dela, e o ``consultas_oficial == 1`` abaixo é essa leitura.
    A **quota** é que continua zerada, e é ela que o gate protege. Definição única em
    ``services.SOURCE_USED_DESCRIPTION``.
    """
    official = _oficial()
    event_id, bout_ids = _semeia_evento_agendado(db_session, official)
    for bout_id in bout_ids.values():
        luta = db_session.get(Bout, bout_id)
        assert luta is not None
        luta.status = BoutStatus.COMPLETED
    evento = _com_cito_slug(db_session, event_id, CITO_SLUG)
    fonte = _FonteEspia(official=official)

    relatorio = sync_event_outcomes(db_session, evento, fonte.sources)

    assert relatorio.source_used == "none"
    assert relatorio.promoted == 0
    assert relatorio.quota_calls_spent == 0
    assert fonte.consultas_cito == 0
    assert fonte.consultas_oficial == 1  # o card é comparado com o da autoridade, de graça


def test_source_used_e_ufc_official_quando_a_autoridade_resolve_tudo(
    db_session: Session,
) -> None:
    """A Cito **não** é consultada quando a autoridade tem o desfecho de tudo: zero quota."""
    official = _oficial()
    event_id, _ = _semeia_evento_agendado(db_session, official)
    evento = _com_cito_slug(db_session, event_id, CITO_SLUG)
    fonte = _FonteEspia(official=official)

    relatorio = sync_event_outcomes(db_session, evento, fonte.sources)

    assert relatorio.source_used == "ufc_official"
    assert relatorio.promoted == _FIGHTS_IN_CARD
    assert relatorio.quota_calls_spent == 0
    assert fonte.consultas_cito == 0


def test_source_used_e_cito_quando_a_substituta_foi_necessaria(db_session: Session) -> None:
    """``"cito"`` significa "este evento precisou de dado de menor precedência" (DP-04).

    O valor colapsa as duas fontes num rótulo só -- é a forma que a SPEC fixou --, e o par
    ``(source_used, quota_calls_spent)`` é o que a interface usa para avisar do custo: este campo
    é sobre precedência, o outro sobre custo (``services.SOURCE_USED_DESCRIPTION``).
    """
    event_id, _ = _semeia_evento_agendado(db_session, _oficial())
    evento = _com_cito_slug(db_session, event_id, CITO_SLUG)
    fonte = _FonteEspia(
        official=_card_oficial_sem_desfecho_na_ultima_luta(),
        cito=_desfechos_da_cito_para_a_ultima_luta(),
    )

    relatorio = sync_event_outcomes(db_session, evento, fonte.sources)

    assert relatorio.source_used == "cito"
    assert relatorio.promoted == _FIGHTS_IN_CARD
    assert relatorio.quota_calls_spent == CITO_CALLS_PER_EVENT


def test_troca_de_adversario_e_resolvida_pela_autoridade_sem_acionar_a_cito(
    db_session: Session,
) -> None:
    """O recibo do evento 808: "Nenhuma luta foi promovida: 2 lutas seguem agendadas. A Cito foi
    acionada".

    A luta persistida tinha um adversário que saiu do card. A inserção recusava a luta real, a
    autoridade não tinha linha para promover, e a sincronização caía na Cito. Agora a antiga vira
    ``cancelled``, a real entra e é promovida pela autoridade no mesmo clique, e a Cito nem é
    acionada.
    """
    official = _oficial()
    event_id, bout_ids = _semeia_evento_agendado(db_session, official)
    trocada = db_session.get(Bout, bout_ids[_ULTIMA_FIGHT_ID])
    assert trocada is not None
    # O canto azul persistido vira quem saiu do card; o azul da fonte chega como estreante,
    # como Stiller e Galanti no evento 808.
    azul = next(canto for canto in trocada.bout_fighters if canto.corner is Corner.BLUE)
    saiu = db_session.get(Fighter, azul.fighter_id)
    assert saiu is not None
    saiu.name = "Fulana Que Saiu"
    saiu.name_normalized = normalize_name(saiu.name)
    saiu.ufc_fighter_id = "999999999"
    # Quem fica tem o identificador da fonte, como no acervo depois de ``fighter_ids`` -- sem
    # ele, o lutador semeado sem data de nascimento cai na guarda de ambiguidade.
    fica = next(canto for canto in trocada.bout_fighters if canto.corner is Corner.RED)
    fonte_vermelho = next(
        canto
        for fight in official.fight_card
        if fight.fight_id == _ULTIMA_FIGHT_ID
        for canto in fight.fighters
        if canto.corner is Corner.RED
    )
    lutador_que_fica = db_session.get(Fighter, fica.fighter_id)
    assert lutador_que_fica is not None
    lutador_que_fica.ufc_fighter_id = str(fonte_vermelho.fighter_id)
    db_session.flush()
    evento = _com_cito_slug(db_session, event_id, CITO_SLUG)
    fonte = _FonteEspia(official=official)

    relatorio = sync_event_outcomes(db_session, evento, fonte.sources)

    assert relatorio.source_used == "ufc_official"
    assert relatorio.promoted == _FIGHTS_IN_CARD
    assert relatorio.without_outcome == 0
    assert relatorio.quota_calls_spent == 0
    assert fonte.consultas_cito == 0
    db_session.refresh(trocada)
    assert trocada.status is BoutStatus.CANCELLED


# --------------------------------------------------------------------------- #
# DP-05 / DP-09 -- a soma de ``without_outcome`` e o evento sem ``cito_slug``
# --------------------------------------------------------------------------- #


def test_without_outcome_soma_sem_desfecho_e_nao_casada(db_session: Session) -> None:
    """DP-05: o contrato HTTP pede um número só, e ele soma os **dois** diagnósticos.

    A luta sem desfecho (a fonte não publicou) e a luta não casada (não existe no card da fonte)
    são causas diferentes de "não promovi", mantidas separadas no domínio de propósito. O log
    continua nomeando cada uma; a resposta soma.
    """
    event_id, _ = _semeia_evento_agendado(db_session, _oficial())
    _luta_agendada_fora_do_card(db_session, event_id)
    evento = _com_cito_slug(db_session, event_id, None)
    fonte = _FonteEspia(official=_card_oficial_sem_desfecho_na_ultima_luta())

    relatorio = sync_event_outcomes(db_session, evento, fonte.sources)

    assert relatorio.promoted == _FIGHTS_IN_CARD - 1
    assert relatorio.without_outcome == 2  # uma sem desfecho + uma não casada


def test_evento_sem_cito_slug_pula_o_fallback_sem_409(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """DP-09: sem ``cito_slug`` o fallback é pulado com aviso -- e isso **não** é 409.

    O 409 é exclusivamente sobre ``ufc_event_id`` (RF-02). Sem ``cito_slug`` não há como pedir as
    stats à Cito, então a resposta sai com ``source_used="ufc_official"`` e zero quota, e a luta
    sem desfecho é contada -- nunca uma chamada disparada no escuro.
    """
    event_id, _ = _semeia_evento_agendado(db_session, _oficial())
    evento = _com_cito_slug(db_session, event_id, None)
    fonte = _FonteEspia(official=_card_oficial_sem_desfecho_na_ultima_luta())

    with caplog.at_level(logging.WARNING, logger="apps.events.services"):
        relatorio = sync_event_outcomes(db_session, evento, fonte.sources)

    assert relatorio.source_used == "ufc_official"
    assert relatorio.quota_calls_spent == 0
    assert relatorio.without_outcome == 1
    assert fonte.consultas_cito == 0
    assert "cito_slug" in caplog.text


# --------------------------------------------------------------------------- #
# R-06 -- conteúdo recusado da Cito: levanta alto E preserva o que a autoridade fez
# --------------------------------------------------------------------------- #


def test_conteudo_recusado_da_cito_commita_o_trabalho_da_autoridade_antes_de_levantar(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """R-06: ``CitoOutcomeError`` **sobe** (DP-07), mas não leva a escrita da autoridade com ela.

    As duas metades do princípio, que só pareciam em conflito: *não calar o erro* (a exceção
    segue subindo, e a rota a traduz em 500) e *não jogar fora escrita correta* (o ``commit``
    acontece antes). Degradar para 200 era a saída que fechava a primeira metade quebrando a
    segunda -- viraria "sem desfecho" em silêncio.

    É seguro commitar porque os **três** pontos que levantam ``CitoOutcomeError`` ficam na FASE 1
    de ``promote_event_bouts_from_cito``, antes da única passagem de escrita: quando a exceção
    chega aqui, a transação contém só ``insert_missing_bouts`` + ``promote_event_bouts`` -- isto
    é, exatamente o que uma sincronização bem-sucedida da autoridade teria gravado.

    O espião do ``commit`` é o que torna a asserção não-vazia: a sessão do teste é transacional,
    então reler o banco mostraria as promoções com ou sem ``commit``. Ele **delega** ao original
    (precedente: a fachada de ``tests/features/test_cli.py``, que registra a intenção) para que
    o comportamento de produção siga exercitado.
    """
    event_id, bout_ids = _semeia_evento_agendado(db_session, _oficial())
    evento = _com_cito_slug(db_session, event_id, CITO_SLUG)
    fonte = _FonteEspia(
        official=_card_oficial_sem_desfecho_na_ultima_luta(),
        cito=_desfechos_da_cito_com_token_de_metodo_inventado(),
    )
    commits: list[str] = []
    commit_original = db_session.commit

    def registra_commit() -> None:
        commits.append("commit")
        commit_original()

    monkeypatch.setattr(db_session, "commit", registra_commit)

    with (
        caplog.at_level(logging.WARNING, logger="apps.events.services"),
        pytest.raises(CitoOutcomeError, match=_ROTULO_INVENTADO),
    ):
        sync_event_outcomes(db_session, evento, fonte.sources)

    assert commits == ["commit"]
    # O custo já pago aparece no log: a Cito cobra ANTES do fetch, e o corpo de erro não tem
    # onde declarar quota -- subdeclarar custo é o defeito oposto do silêncio.
    assert str(CITO_CALLS_PER_EVENT) in caplog.text
    for fight_id, bout_id in bout_ids.items():
        luta = db_session.get(Bout, bout_id)
        assert luta is not None
        esperado = BoutStatus.SCHEDULED if fight_id == _ULTIMA_FIGHT_ID else BoutStatus.COMPLETED
        assert luta.status is esperado


# --------------------------------------------------------------------------- #
# A guarda de evento que ainda não aconteceu: só o fallback da Cito é gateado
# --------------------------------------------------------------------------- #


def _com_data_a_partir_do_relogio_do_banco(session: Session, event_id: int, dias: int) -> Event:
    """Move a data do evento ``dias`` dias a partir do **hoje do Postgres**; devolve o evento.

    A data sai de ``func.current_date()``, o mesmo relógio que a guarda consulta -- nunca de
    ``date.today()`` em Python, porque dois relógios na mesma comparação é defeito silencioso
    (o precedente é ``apps.events.selectors._upcoming_predicate``).

    Data literal também não serviria, e por uma razão que é específica desta guarda: a resposta
    dela **muda com o tempo**. A captura ``event_live_1335`` foi gravada como ``Upcoming`` em
    2026-09-19 e hoje já é passado -- um teste ancorado na data da fixture viraria o seu próprio
    oposto sozinho, sem ninguém editar nada.
    """
    data = session.scalar(select(func.current_date() + dias))
    assert data is not None  # ``current_date`` nunca é NULL
    evento = session.get(Event, event_id)
    assert evento is not None
    evento.date = data
    session.flush()
    return evento


def test_evento_que_ainda_nao_aconteceu_nao_aciona_a_cito(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """A guarda: luta que não ocorreu não tem desfecho para a substituta buscar -- zero quota.

    Diferencial exato de ``test_source_used_e_cito_quando_a_substituta_foi_necessaria``: mesmo
    card, mesma ausência de desfecho na última luta, mesma Cito preparada. **Só a data muda** --
    e é por isso que a Cito preparada importa aqui: o vermelho é o contador do carregador
    acusando a consulta, não um dublê faltante levantando.

    A guarda é estreita de propósito. Sincronizar evento por vir **é útil**: a autoridade é lida
    de graça e ``insert_missing_bouts`` completa o card no mesmo clique. Quem não tem o que fazer
    ali é só a substituta paga.
    """
    event_id, _ = _semeia_evento_agendado(db_session, _oficial())
    _com_cito_slug(db_session, event_id, CITO_SLUG)
    evento = _com_data_a_partir_do_relogio_do_banco(db_session, event_id, 1)
    fonte = _FonteEspia(
        official=_card_oficial_sem_desfecho_na_ultima_luta(),
        cito=_desfechos_da_cito_para_a_ultima_luta(),
    )

    with caplog.at_level(logging.WARNING, logger="apps.events.services"):
        relatorio = sync_event_outcomes(db_session, evento, fonte.sources)

    assert fonte.consultas_cito == 0
    assert relatorio.quota_calls_spent == 0
    # A substituta não foi **acionada**, e o relatório diz o que diz a definição única de
    # ``source_used``: a fonte de menor precedência acionada foi a autoridade.
    assert relatorio.source_used == "ufc_official"
    assert relatorio.promoted == _FIGHTS_IN_CARD - 1
    assert relatorio.without_outcome == 1  # a luta segue agendada, e isso é contado
    assert "ainda não aconteceu" in caplog.text
    assert str(evento.date) in caplog.text


def test_evento_de_hoje_tambem_nao_aciona_a_cito(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """A fronteira escolhida: o **dia do próprio evento** conta como "ainda não aconteceu".

    O desfecho publica horas depois do card começar, então nenhuma régua acerta as duas pontas:
    aqui a escolha é a conservadora, e a razão é a assimetria dos dois erros. Gatear de menos
    gasta quota num desfecho que não existe, e quota gasta não volta; gatear de mais atrasa a
    substituta por algumas horas num evento cujo card a autoridade já promove de graça, e o
    clique do dia seguinte resolve.

    A régua é a mesma de ``selectors.get_latest_completed_event`` (``date < current_date``) e a
    mesma que a tela usa em ``web/src/features/events/syncStatus.ts`` -- três lugares com uma
    fronteira só, em vez de uma quarta inventada aqui.
    """
    event_id, _ = _semeia_evento_agendado(db_session, _oficial())
    _com_cito_slug(db_session, event_id, CITO_SLUG)
    evento = _com_data_a_partir_do_relogio_do_banco(db_session, event_id, 0)
    fonte = _FonteEspia(
        official=_card_oficial_sem_desfecho_na_ultima_luta(),
        cito=_desfechos_da_cito_para_a_ultima_luta(),
    )

    with caplog.at_level(logging.WARNING, logger="apps.events.services"):
        relatorio = sync_event_outcomes(db_session, evento, fonte.sources)

    assert fonte.consultas_cito == 0
    assert relatorio.quota_calls_spent == 0
    assert relatorio.source_used == "ufc_official"
    assert "ainda não aconteceu" in caplog.text


def test_evento_de_ontem_aciona_a_cito_normalmente(db_session: Session) -> None:
    """A guarda não é larga: um dia depois do evento a substituta volta a ser acionada.

    Sem este caso, uma guarda que desligasse o fallback para **sempre** passaria nos dois testes
    acima -- e o defeito seria "a Cito nunca é consultada", calado do mesmo jeito. A data vem do
    relógio do banco, não da fixture, para que a asserção seja sobre a guarda e não sobre a
    idade da captura.
    """
    event_id, _ = _semeia_evento_agendado(db_session, _oficial())
    _com_cito_slug(db_session, event_id, CITO_SLUG)
    evento = _com_data_a_partir_do_relogio_do_banco(db_session, event_id, -1)
    fonte = _FonteEspia(
        official=_card_oficial_sem_desfecho_na_ultima_luta(),
        cito=_desfechos_da_cito_para_a_ultima_luta(),
    )

    relatorio = sync_event_outcomes(db_session, evento, fonte.sources)

    assert fonte.consultas_cito == 1
    assert relatorio.source_used == "cito"
    assert relatorio.promoted == _FIGHTS_IN_CARD
    assert relatorio.quota_calls_spent == CITO_CALLS_PER_EVENT
