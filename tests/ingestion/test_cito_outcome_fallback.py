"""Fallback para o desfecho da Cito quando a fonte oficial não o tem (SPEC 012, Sprint 02).

Dois blocos:

1. **O carregador real** (``load_cito_outcomes``) -- o gate humano **antes** de qualquer fetch, o
   teto de uma chamada por evento e o cache hit custando zero quota.
2. **A promoção pelo desfecho da Cito** (``promote_event_bouts_from_cito``) -- casamento pelo
   **nome de exibição** normalizado, as duas fases (traduzir tudo, depois escrever) e as três
   recusas que impedem desfecho inventado.

Testes de serviço contra o **Postgres de teste real** na sessão transacional, como manda a skill
``testes-python``. Nenhum teste toca a Cito real: o cliente roda em modo fixture (``fixture_dir``),
que não consome quota, e o payload é captura verbatim de ``tests/ingestion/fixtures/``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutMethod, BoutStatus, Corner
from apps.bouts.models import Bout, BoutFighter
from apps.events.models import Event
from apps.fighters.models import Fighter
from ingestion.cito.cache import EventStatsCache
from ingestion.cito.client import CallBudget, CitoClient, QuotaExceededError
from ingestion.cito.dto import CitoEvent, CitoStatsEnvelope
from ingestion.cito.gap_sync import map_stats_to_event
from ingestion.cito.gate import HumanGateNotConfirmedError
from ingestion.cito.outcome_fallback import (
    CITO_CALLS_PER_EVENT,
    CitoEventOutcomes,
    CitoOutcomeError,
    load_cito_outcomes,
    promote_event_bouts_from_cito,
)
from ingestion.normalize import normalize_name

_FIXTURES = Path(__file__).parent / "fixtures"
_BASE_URL = "https://api.citoapi.com"

# UFC 319: uma luta, ``Decision - Unanimous`` no round 5, vencedor Khamzat Chimaev (canto
# **vermelho** nesta captura -- o que torna a asserção de vencedor significativa).
_SLUG = "ufc-319"
# Segundo slug com captura verbatim disponível: é ele que prova que o teto é real.
_OUTRO_SLUG = "ufc-320"

_AUTORIZADOR = "clique humano na interface (POST /api/v1/events/{event_id}/sync)"


def _cliente(budget: CallBudget | None = None) -> CitoClient:
    """Cliente em modo fixture: lê o JSON local, sem tocar a rede (e sem gastar quota real)."""
    return CitoClient(token="", base_url=_BASE_URL, fixture_dir=_FIXTURES, budget=budget)


# --------------------------------------------------------------------------- #
# CA-08 / CA-10 -- o carregador real: gate, teto e cache
# --------------------------------------------------------------------------- #


def test_carregador_da_cito_registra_autorizacao_e_cobra_uma_chamada(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """CA-08: um cache miss custa exatamente **uma** chamada, e o gate registra quem autorizou.

    O teto é ``CITO_CALLS_PER_EVENT`` -- uma chamada de stats por **evento**, nunca por luta: o
    caminho luta-a-luta custaria ~12 chamadas pelo mesmo dado.
    """
    budget = CallBudget(limit=CITO_CALLS_PER_EVENT)

    with caplog.at_level(logging.INFO, logger="ingestion.cito.gate"):
        desfechos = load_cito_outcomes(
            _SLUG,
            cache=EventStatsCache(tmp_path),
            client=_cliente(budget),
            authorized_by=_AUTORIZADOR,
        )

    assert desfechos.quota_calls_spent == CITO_CALLS_PER_EVENT
    assert budget.used == CITO_CALLS_PER_EVENT
    assert desfechos.event.event_id
    assert len(desfechos.event.bouts) == 1
    assert _AUTORIZADOR in caplog.text


def test_carregador_da_cito_em_cache_hit_custa_zero_quota(tmp_path: Path) -> None:
    """CA-08: segundo clique sobre o mesmo evento lê o disco -- zero quota.

    O discriminante é o ``CallBudget(limit=0)``: se o carregador tocasse o cliente, ``charge``
    levantaria ``QuotaExceededError`` antes de servir o payload. O teste passa **só** se o
    caminho do cache de fato não chama o fetch.
    """
    cache = EventStatsCache(tmp_path)
    cache.get_or_fetch(_SLUG, _cliente().fetch_event_stats)

    desfechos = load_cito_outcomes(
        _SLUG,
        cache=cache,
        client=_cliente(CallBudget(limit=0)),
        authorized_by=_AUTORIZADOR,
    )

    assert desfechos.quota_calls_spent == 0


def test_teto_de_uma_chamada_por_evento_e_real(tmp_path: Path) -> None:
    """CA-08: com o teto consumido, a segunda busca **levanta** -- não é comentário, é guarda."""
    cache = EventStatsCache(tmp_path)
    client = _cliente(CallBudget(limit=CITO_CALLS_PER_EVENT))
    load_cito_outcomes(_SLUG, cache=cache, client=client, authorized_by=_AUTORIZADOR)

    with pytest.raises(QuotaExceededError):
        load_cito_outcomes(_OUTRO_SLUG, cache=cache, client=client, authorized_by=_AUTORIZADOR)


@pytest.mark.parametrize("identificacao", ["", "   "])
def test_carregador_sem_identificacao_de_autorizacao_aborta_antes_do_fetch(
    tmp_path: Path, identificacao: str
) -> None:
    """CA-10: o gate roda **antes** do fetch -- nada é baixado nem gravado em disco.

    O gate é aplicado no carregador, e não no router, porque é aqui que a primeira unidade de
    quota poderia ser gasta.
    """
    budget = CallBudget(limit=CITO_CALLS_PER_EVENT)

    with pytest.raises(HumanGateNotConfirmedError):
        load_cito_outcomes(
            _SLUG,
            cache=EventStatsCache(tmp_path),
            client=_cliente(budget),
            authorized_by=identificacao,
        )

    assert budget.used == 0
    assert not list(tmp_path.iterdir())


# --------------------------------------------------------------------------- #
# CA-08 -- a promoção pelo desfecho da Cito
# --------------------------------------------------------------------------- #

# Fight Night de 2026-08-22: **13** lutas. O card grande é necessário para que "o token inválido
# na ÚLTIMA luta" seja um discriminante de verdade -- num card de uma luta, "última" é "primeira"
# e uma implementação de fase única passaria.
_SLUG_CARD_GRANDE = "ufc-fight-night-august-22-2026"
# ``source`` da linha semeada. A promoção **não** o altera: ``source`` é a origem da LINHA, não
# de cada campo. Semeado como ``"kaggle"`` de propósito -- um valor que a Cito nunca escreveria,
# então a asserção morde tanto a sobrescrita quanto o valor composto (``"kaggle+cito"``).
_SOURCE = "kaggle"
_TOKEN_INVENTADO = "Golpe Mortal Inventado"


def _bruto(slug: str) -> dict[str, object]:
    """A captura verbatim das stats de um evento, exatamente como a Cito a devolveu."""
    caminho = _FIXTURES / f"event_stats_{slug}.json"
    return json.loads(caminho.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _bloco(valor: object) -> dict[str, object]:
    """Navegação tipada no payload cru -- mantém o teste fora de ``Any``."""
    assert isinstance(valor, dict)
    return valor


def _blocos(valor: object) -> list[object]:
    """Navegação tipada no payload cru -- mantém o teste fora de ``Any``."""
    assert isinstance(valor, list)
    return valor


def _evento_cito(slug: str, bruto: dict[str, object] | None = None) -> CitoEvent:
    """O card da Cito desembrulhado pelo mesmo caminho da produção (borda -> DTO -> domínio)."""
    envelope = CitoStatsEnvelope.model_validate(bruto if bruto is not None else _bruto(slug))
    return map_stats_to_event(envelope.data)


class _EspiaoCito:
    """Carregador lazy que **conta** chamadas -- é ele que prova "não buscou" (RF-04)."""

    def __init__(self, event: CitoEvent, quota: int = CITO_CALLS_PER_EVENT) -> None:
        self._desfechos = CitoEventOutcomes(event=event, quota_calls_spent=quota)
        self.chamadas = 0

    def __call__(self) -> CitoEventOutcomes:
        self.chamadas += 1
        return self._desfechos


def _semeia_card_cito(session: Session, event: CitoEvent) -> tuple[int, dict[str, int]]:
    """Semeia evento, lutadores e uma luta ``scheduled`` por luta do card da Cito.

    Os lutadores são persistidos pelo **nome de exibição** normalizado -- que é como o
    ``corner_profile_to_fighter`` do M6 os criou nos eventos defasados reais, e é por isso que o
    casamento por nome de exibição faz round-trip exato (DP-06).

    Devolve ``(event_id, {bout_id da Cito -> bouts.id})``.
    """
    evento = Event(
        name=event.name,
        date=event.date,
        location=None,
        source=_SOURCE,
        cito_slug=_SLUG_CARD_GRANDE,
    )
    session.add(evento)
    session.flush()

    por_nome: dict[str, Fighter] = {}
    bout_ids: dict[str, int] = {}
    for bout in event.bouts:
        luta = Bout(event_id=evento.id, status=BoutStatus.SCHEDULED, source=_SOURCE)
        session.add(luta)
        session.flush()
        bout_ids[bout.bout_id] = luta.id
        for canto, lado in zip(bout.corners, (Corner.RED, Corner.BLUE), strict=True):
            chave = normalize_name(canto.name)
            lutador = por_nome.get(chave)
            if lutador is None:
                lutador = Fighter(
                    name=canto.name,
                    name_normalized=chave,
                    nickname=None,
                    date_of_birth=None,
                    wins=0,
                    losses=0,
                    draws=0,
                    source=_SOURCE,
                )
                session.add(lutador)
                session.flush()
                por_nome[chave] = lutador
            session.add(
                BoutFighter(bout_id=luta.id, fighter_id=lutador.id, corner=lado, source=_SOURCE)
            )
    session.flush()
    return evento.id, bout_ids


def _relida(session: Session, bout_id: int) -> Bout:
    """Relê a luta **do banco**; o ``flush`` antes do ``expire_all`` é load-bearing."""
    session.flush()
    session.expire_all()
    luta = session.get(Bout, bout_id)
    assert luta is not None
    return luta


def test_promocao_pela_cito_casa_pelo_nome_de_exibicao_e_grava_o_desfecho(
    db_session: Session,
) -> None:
    """CA-08: as 13 lutas viram ``completed`` com método, round, tempo e vencedor da Cito.

    O casamento é pelo **nome de exibição** normalizado, nunca pelo slug (DP-06): os dois
    normalizadores do projeto divergem na pontuação -- ``normalize_name("T.J. Dillashaw")``
    preserva os pontos (``"t.j. dillashaw"``) enquanto o slug ``"t-j-dillashaw"`` com hífen
    virando espaço daria ``"t j dillashaw"``. Como o ``name_normalized`` persistido nos eventos
    defasados **nasceu** do nome de exibição da Cito, é ele que faz round-trip exato; o slug é
    suposição.

    O ``corner`` da Cito **não é lido** em ponto nenhum: o vencedor sai do ``winner_slug``
    (ADR 0007 -- na Cito o canto é o desfecho renomeado, com 99,7% de vitórias do vermelho).
    """
    card = _evento_cito(_SLUG_CARD_GRANDE)
    event_id, bout_ids = _semeia_card_cito(db_session, card)
    cantos_antes = sorted(
        (bf.bout_id, bf.fighter_id, bf.corner, bf.source)
        for bf in db_session.scalars(select(BoutFighter))
    )
    espiao = _EspiaoCito(card)

    relatorio = promote_event_bouts_from_cito(db_session, event_id, espiao)

    assert espiao.chamadas == 1
    assert len(relatorio.promoted) == len(card.bouts) == 13
    assert relatorio.without_outcome == ()
    assert relatorio.unmatched == ()
    assert relatorio.cito_consulted
    assert relatorio.quota_calls_spent == CITO_CALLS_PER_EVENT
    for luta_cito in card.bouts:
        luta = _relida(db_session, bout_ids[luta_cito.bout_id])
        assert luta.status is BoutStatus.COMPLETED
        assert luta.method is not None
        assert luta.round == luta_cito.finish_round
        assert luta.ending_time_seconds == luta_cito.finish_time_seconds
        assert luta.source == _SOURCE
    # A última luta: Shanelle Dyer vence por KO/TKO no round 3 a 1:42 (102s).
    ultima = _relida(db_session, bout_ids[card.bouts[-1].bout_id])
    assert ultima.method is BoutMethod.KO_TKO
    assert ultima.ending_time_seconds == 102
    vencedora = db_session.execute(
        select(Fighter.id).where(Fighter.name_normalized == normalize_name("Shanelle Dyer"))
    ).scalar_one()
    assert ultima.winner_id == vencedora
    # ``bout_fighters`` não é tocada: nem canto, nem estatística, nem ``source`` (ADR 0007).
    assert cantos_antes == sorted(
        (bf.bout_id, bf.fighter_id, bf.corner, bf.source)
        for bf in db_session.scalars(select(BoutFighter))
    )


def test_sem_luta_agendada_o_carregador_da_cito_nao_e_chamado(db_session: Session) -> None:
    """CA-08 / RF-04: o gate de estado da Sprint 01, aplicado à **segunda** fonte.

    Sem luta agendada sobrando não há o que promover -- e, portanto, nada a buscar. É esta
    ordem que torna o segundo clique gratuito em quota.
    """
    card = _evento_cito(_SLUG_CARD_GRANDE)
    event_id, bout_ids = _semeia_card_cito(db_session, card)
    for bout_id in bout_ids.values():
        luta = db_session.get(Bout, bout_id)
        assert luta is not None
        luta.status = BoutStatus.COMPLETED
    db_session.flush()
    espiao = _EspiaoCito(card)

    relatorio = promote_event_bouts_from_cito(db_session, event_id, espiao)

    assert espiao.chamadas == 0
    assert relatorio.promoted == ()
    assert not relatorio.cito_consulted
    assert relatorio.quota_calls_spent == 0


def test_metodo_nulo_na_cito_conta_como_sem_desfecho_e_nunca_no_contest(
    db_session: Session,
) -> None:
    """CA-08: ``method=None`` é "a Cito não publicou", **nunca** ``NO_CONTEST``.

    É a armadilha medida do projeto: ``map_bout_core`` degrada método nulo para ``NO_CONTEST``
    com um log que ninguém lê. Aqui a guarda vem **antes** dele, então o ramo de degradação é
    inalcançável -- e a luta sai como sem desfecho, que é a verdade.
    """
    bruto = _bruto(_SLUG_CARD_GRANDE)
    ultima = _bloco(_blocos(_bloco(bruto["data"])["bouts"])[-1])
    ultima["method"] = None
    card_sem_metodo = _evento_cito(_SLUG_CARD_GRANDE, bruto)
    event_id, bout_ids = _semeia_card_cito(db_session, _evento_cito(_SLUG_CARD_GRANDE))
    alvo = bout_ids[card_sem_metodo.bouts[-1].bout_id]

    relatorio = promote_event_bouts_from_cito(db_session, event_id, _EspiaoCito(card_sem_metodo))

    assert relatorio.without_outcome == (alvo,)
    assert len(relatorio.promoted) == 12
    luta = _relida(db_session, alvo)
    assert luta.status is BoutStatus.SCHEDULED
    assert luta.method is None


@pytest.mark.parametrize("campo_ausente", ["resultTime", "resultRound"])
def test_desfecho_pela_metade_na_cito_conta_como_sem_desfecho_com_aviso(
    db_session: Session, caplog: pytest.LogCaptureFixture, campo_ausente: str
) -> None:
    """Revisão 012, recomendação nº 1: método publicado com round **ou** tempo nulo não promove.

    A simetria que faltava. A fonte oficial recusa o "desfecho pela metade"
    (``UfcOfficialOutcomeError``), mas o ``BoutCore`` da Cito declara ``round`` e
    ``ending_time_seconds`` como opcionais -- então este caminho podia gravar ``completed`` com
    tempo nulo sem erro, sem log e sem teste. Medido no cache local: de 1.929 lutas com
    ``method`` preenchido, **2** vêm sem ``resultTime`` (duas decisões de round 3 em
    ``event_stats_ufc-fight-night-august-10-2024.json``).

    Aqui a luta é **pulada com aviso**, não levantada: desfecho incompleto é **ausência de
    dado**, a mesma família de ``method=None``, e ``without_outcome`` é o estado de primeira
    classe que existe para isso. Levantar abortaria a transação e descartaria as promoções que a
    **autoridade** já fez nela -- custo que a ausência de dado não justifica. O que não se
    admite é calar: o aviso nomeia a luta e o contador a inclui.
    """
    bruto = _bruto(_SLUG_CARD_GRANDE)
    ultima = _bloco(_blocos(_bloco(bruto["data"])["bouts"])[-1])
    ultima[campo_ausente] = None
    assert ultima["method"] is not None
    card_pela_metade = _evento_cito(_SLUG_CARD_GRANDE, bruto)
    event_id, bout_ids = _semeia_card_cito(db_session, _evento_cito(_SLUG_CARD_GRANDE))
    alvo = bout_ids[card_pela_metade.bouts[-1].bout_id]

    with caplog.at_level(logging.WARNING, logger="ingestion.cito.outcome_fallback"):
        relatorio = promote_event_bouts_from_cito(
            db_session, event_id, _EspiaoCito(card_pela_metade)
        )

    assert relatorio.without_outcome == (alvo,)
    # As outras 12 seguem promovidas: a luta incompleta não contamina o card inteiro.
    assert len(relatorio.promoted) == 12
    luta = _relida(db_session, alvo)
    assert luta.status is BoutStatus.SCHEDULED
    assert luta.method is None
    assert luta.round is None
    assert luta.ending_time_seconds is None
    assert str(alvo) in caplog.text


def test_token_de_metodo_desconhecido_levanta_sem_promover_nada(db_session: Session) -> None:
    """CA-08 / CA-02: token fora do mapa levanta, e **nenhuma** luta do card é promovida.

    O token inválido vai na **última** luta de propósito: na primeira, uma implementação de fase
    única também levantaria antes de escrever e o teste passaria com a produção quebrada. Só o
    desenho de duas fases (traduzir tudo, depois escrever) sobrevive com o token no fim do card.
    """
    bruto = _bruto(_SLUG_CARD_GRANDE)
    ultima = _bloco(_blocos(_bloco(bruto["data"])["bouts"])[-1])
    ultima["method"] = _TOKEN_INVENTADO
    card_invalido = _evento_cito(_SLUG_CARD_GRANDE, bruto)
    event_id, bout_ids = _semeia_card_cito(db_session, _evento_cito(_SLUG_CARD_GRANDE))

    with pytest.raises(CitoOutcomeError, match=_TOKEN_INVENTADO):
        promote_event_bouts_from_cito(db_session, event_id, _EspiaoCito(card_invalido))

    for bout_id in bout_ids.values():
        luta = _relida(db_session, bout_id)
        assert luta.status is BoutStatus.SCHEDULED
        assert luta.method is None


def test_winner_slug_fora_dos_cantos_persistidos_levanta(db_session: Session) -> None:
    """CA-08: vencedor que não é nenhum dos dois cantos levanta -- gravar nulo fabricaria empate.

    A luta casou pelo par de nomes, então o vencedor **tem** de ser um dos dois. ``winner_id``
    nulo é empate ou no contest, e inventá-lo aqui corromperia o rótulo que o modelo treina.
    """
    bruto = _bruto(_SLUG_CARD_GRANDE)
    ultima = _bloco(_blocos(_bloco(bruto["data"])["bouts"])[-1])
    ultima["winnerFighterSlug"] = "ninguem-deste-card"
    card_torto = _evento_cito(_SLUG_CARD_GRANDE, bruto)
    event_id, _ = _semeia_card_cito(db_session, _evento_cito(_SLUG_CARD_GRANDE))

    with pytest.raises(CitoOutcomeError, match="ninguem-deste-card"):
        promote_event_bouts_from_cito(db_session, event_id, _EspiaoCito(card_torto))


def test_canto_sem_nome_de_exibicao_sai_como_nao_casada(db_session: Session) -> None:
    """DP-06: sem nome de exibição, ``map_bout_blocks`` cai no slug -- e a luta **não casa**.

    É o comportamento em divergência, e ele é o correto: a luta sai como **não casada**
    (diagnóstico acionável), nunca casada errado. ADR 0005 -- nunca casar no escuro.
    """
    bruto = _bruto(_SLUG_CARD_GRANDE)
    ultima = _bloco(_blocos(_bloco(bruto["data"])["bouts"])[-1])
    for canto in (_bloco(item) for item in _blocos(ultima["fighters"])):
        canto["fighterName"] = None
    card_sem_nome = _evento_cito(_SLUG_CARD_GRANDE, bruto)
    event_id, bout_ids = _semeia_card_cito(db_session, _evento_cito(_SLUG_CARD_GRANDE))
    alvo = bout_ids[card_sem_nome.bouts[-1].bout_id]

    relatorio = promote_event_bouts_from_cito(db_session, event_id, _EspiaoCito(card_sem_nome))

    assert relatorio.unmatched == (alvo,)
    assert _relida(db_session, alvo).status is BoutStatus.SCHEDULED
