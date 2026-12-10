"""Promoção de luta agendada a realizada com o desfecho da fonte oficial (SPEC 012, Sprint 01).

Testes de serviço contra o **Postgres de teste real** na sessão transacional (`db_session`), como
manda a skill ``testes-python``: o que esta slice entrega é escrita no banco, e a idempotência só
é demonstrável inspecionando o estado das tabelas depois de rodar duas vezes.

Nenhum teste sobe a API -- endpoint é escopo da Sprint 02. É isso que torna a slice de ingestão
demonstrável sem atravessar router: semeia o evento com lutas ``scheduled`` espelhando uma
captura crua, promove, e asserta ``bouts``.

O payload é **sempre captura verbatim** de ``fixtures/ufc_official/``, mutada quando o caso
exige (``deepcopy`` + troca de valor que a fonte comprovadamente publica). Nenhum teste lê
``.cache/ufc_official/``: um teste apoiado no cache real fica frágil e silenciosamente
desatualizado -- é a cicatriz do ``bout_features``.
"""

from __future__ import annotations

import json
import shutil
from copy import deepcopy
from datetime import date
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutMethod, BoutStatus, Corner
from apps.bouts.models import Bout, BoutFighter
from apps.events.models import Event
from apps.fighters.models import Fighter
from ingestion.normalize import normalize_name
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.client import UfcOfficialClient
from ingestion.ufc_official.dto import (
    UfcOfficialError,
    UfcOfficialEvent,
    UfcOfficialFighter,
    parse_event,
)
from ingestion.ufc_official.outcome import UfcOfficialOutcomeError
from ingestion.ufc_official.promotion import load_official_event, promote_event_bouts

_FIXTURES = Path(__file__).parent / "fixtures" / "ufc_official"

# UFC 282: 12 lutas, com o empate real (``FightId`` 10211) e o vencedor no canto azul (10214).
_EVENT_ID = 1124
_FIGHTS_IN_CARD = 12
# Till (vermelho, ``Loss``) x Du Plessis (azul, ``Win``), ``Submission`` no round 3, ``"2:43"``.
_BLUE_WINNER_FIGHT_ID = 10214
_DRAW_FIGHT_ID = 10211
# UFC 184: a 7ª luta é ``Could Not Continue`` com ``No Contest`` nos dois cantos.
_NO_CONTEST_EVENT_ID = 700
_NO_CONTEST_FIGHT_ID = 5176
# UFC 331, ``Upcoming``: card inteiro sem desfecho publicado.
_UPCOMING_EVENT_ID = 1335

# ``source`` da linha semeada. A promoção **não** o altera: ``source`` é a origem da LINHA, não
# de cada campo (convenção do CLAUDE.md). Semeado como ``"cito"`` de propósito -- é a linhagem
# real dos eventos defasados que esta SPEC vai sincronizar, e é nela que a asserção morde.
_SOURCE = "cito"


def _raw(filename: str) -> dict[str, object]:
    """Lê uma captura verbatim do disco, exatamente como o CDN a devolveu."""
    return json.loads((_FIXTURES / filename).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _dicionario(valor: object) -> dict[str, object]:
    """Navegação tipada no payload cru -- mantém o teste fora de ``Any``."""
    assert isinstance(valor, dict)
    return valor


def _lista(valor: object) -> list[object]:
    """Navegação tipada no payload cru -- mantém o teste fora de ``Any``."""
    assert isinstance(valor, list)
    return valor


def _oficial(event_id: int = _EVENT_ID) -> UfcOfficialEvent:
    """O evento da captura crua, validado pelo DTO da borda."""
    return parse_event(_raw(f"event_live_{event_id}.json"), event_id=event_id)


class _Espiao:
    """Carregador que conta chamadas -- é ele que prova "não buscou" (CA-06).

    O carregador é ``Callable`` **lazy** de propósito: é isso que põe o gate de estado antes da
    busca e torna "zero chamada no segundo passe" observável em vez de afirmada.
    """

    def __init__(self, event: UfcOfficialEvent) -> None:
        self._event = event
        self.chamadas = 0

    def __call__(self) -> UfcOfficialEvent:
        self.chamadas += 1
        return self._event


def _semeia_card(
    session: Session,
    official: UfcOfficialEvent,
    *,
    status: BoutStatus = BoutStatus.SCHEDULED,
) -> dict[int, int]:
    """Semeia evento, lutadores e uma luta por luta da fonte. Devolve ``FightId -> bout_id``.

    Os nomes são os **reais** da captura (é por eles que o casamento acontece) e o canto
    persistido é o da própria fonte -- o que torna a asserção "a promoção não mexe em
    ``bout_fighters.corner``" significativa em vez de trivial.
    """
    evento = Event(
        name=official.name,
        date=official.local_date,
        source=_SOURCE,
        ufc_event_id=str(official.event_id),
    )
    session.add(evento)
    session.flush()

    por_nome: dict[str, Fighter] = {}
    bout_ids: dict[int, int] = {}
    for fight in official.fight_card:
        luta = Bout(event_id=evento.id, status=status, source=_SOURCE)
        session.add(luta)
        session.flush()
        bout_ids[fight.fight_id] = luta.id
        for canto in fight.fighters:
            nome = f"{canto.name.first_name} {canto.name.last_name}".strip()
            lutador = por_nome.get(normalize_name(nome))
            if lutador is None:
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
                por_nome[normalize_name(nome)] = lutador
            session.add(
                BoutFighter(
                    bout_id=luta.id,
                    fighter_id=lutador.id,
                    corner=canto.corner,
                    source=_SOURCE,
                )
            )
    session.flush()
    return bout_ids


def _luta_persistida(session: Session, bout_id: int) -> Bout:
    """Relê a luta **do banco**, sem confiar no objeto já carregado na sessão.

    O ``flush`` antes do ``expire_all`` é load-bearing: o serviço não comita (commit é do
    chamador, e aqui o chamador é o teste), então sem o ``flush`` o ``expire_all`` descartaria
    as atribuições pendentes e a asserção leria o estado semeado. Com ele, a asserção prova que
    o ``UPDATE`` chegou ao Postgres.
    """
    session.flush()
    session.expire_all()
    return session.get(Bout, bout_id) or pytest.fail(f"luta {bout_id} desapareceu")


def _instantaneo(session: Session, event_id: int) -> list[tuple[object, ...]]:
    """Os campos do desfecho de todas as lutas do evento -- a base das asserções de no-op."""
    session.flush()
    session.expire_all()
    statement = (
        select(
            Bout.id,
            Bout.status,
            Bout.method,
            Bout.round,
            Bout.ending_time_seconds,
            Bout.winner_id,
            Bout.source,
        )
        .where(Bout.event_id == event_id)
        .order_by(Bout.id)
    )
    return [tuple(linha) for linha in session.execute(statement)]


def _fighter_id(session: Session, nome: str) -> int:
    """O ``fighters.id`` persistido de um nome real da captura."""
    statement = select(Fighter.id).where(Fighter.name_normalized == normalize_name(nome))
    return session.execute(statement).scalar_one()


# --------------------------------------------------------------------------- #
# CA-01 -- a promoção grava os quatro campos e muda o status
# --------------------------------------------------------------------------- #


def test_promove_as_lutas_agendadas_gravando_desfecho_e_status(db_session: Session) -> None:
    """CA-01: as 12 lutas viram ``completed`` com método, round e tempo do desfecho.

    O tempo é gravado em **segundos** (``"2:43"`` -> 163): a conversão aconteceu na borda da
    ingestão (D-04), e nenhum consumidor precisa saber o formato da fonte.
    """
    official = _oficial()
    bout_ids = _semeia_card(db_session, official)
    evento_id = db_session.get(Bout, bout_ids[_BLUE_WINNER_FIGHT_ID]).event_id  # type: ignore[union-attr]

    relatorio = promote_event_bouts(db_session, evento_id, _Espiao(official))

    assert len(relatorio.promoted) == _FIGHTS_IN_CARD
    assert relatorio.without_outcome == ()
    assert relatorio.unmatched == ()
    assert relatorio.official_consulted
    for bout_id in bout_ids.values():
        luta = _luta_persistida(db_session, bout_id)
        assert luta.status is BoutStatus.COMPLETED
        assert luta.method is not None
        assert luta.round is not None
        assert luta.ending_time_seconds is not None
    submissao = _luta_persistida(db_session, bout_ids[_BLUE_WINNER_FIGHT_ID])
    assert submissao.method is BoutMethod.SUBMISSION
    assert submissao.round == 3
    assert submissao.ending_time_seconds == 163


def test_promocao_nao_altera_o_source_da_linha(db_session: Session) -> None:
    """CA-01: ``source`` é a origem da **linha**, não do campo -- continua ``"cito"``.

    Convenção do CLAUDE.md, decidida pelo humano em 2026-09-01: um backfill que preenche campos
    vindos de outra fonte **mantém** o ``source`` da linha. Nada de compor valor
    (``"cito+ufc"``) -- o ``source`` é comparado por igualdade por consumidores reais.
    """
    official = _oficial()
    bout_ids = _semeia_card(db_session, official)
    evento_id = db_session.get(Bout, bout_ids[_BLUE_WINNER_FIGHT_ID]).event_id  # type: ignore[union-attr]

    promote_event_bouts(db_session, evento_id, _Espiao(official))

    assert {luta.source for luta in db_session.scalars(select(Bout))} == {_SOURCE}


# --------------------------------------------------------------------------- #
# CA-03 -- o vencedor sai do desfecho, nunca do canto (RF-06)
# --------------------------------------------------------------------------- #


def test_winner_id_e_o_lutador_do_canto_azul_que_venceu(db_session: Session) -> None:
    """CA-03: Du Plessis vence no canto **azul** e é ele que vai para ``winner_id``.

    Se o vencedor saísse do ``Corner``, o gravado seria Till. É o vazamento que a ADR 0007
    existe para impedir.
    """
    official = _oficial()
    bout_ids = _semeia_card(db_session, official)
    evento_id = db_session.get(Bout, bout_ids[_BLUE_WINNER_FIGHT_ID]).event_id  # type: ignore[union-attr]

    promote_event_bouts(db_session, evento_id, _Espiao(official))

    luta = _luta_persistida(db_session, bout_ids[_BLUE_WINNER_FIGHT_ID])
    assert luta.winner_id == _fighter_id(db_session, "Dricus Du Plessis")
    assert luta.winner_id != _fighter_id(db_session, "Darren Till")


def test_inverter_o_canto_no_payload_nao_muda_o_winner_id(db_session: Session) -> None:
    """CA-03 / RF-06: teste-guarda -- trocar ``Corner`` no payload não move o ``winner_id``.

    Par do teste anterior: aquele pega a implementação que derivasse do canto **vermelho**, este
    a que derivasse do **azul** (a tentação natural, já que nesta captura o azul venceu).
    Verificado por mutação: as duas direções quebram um dos dois.
    """
    bruto = deepcopy(_raw(f"event_live_{_EVENT_ID}.json"))
    detalhe = _dicionario(bruto["LiveEventDetail"])
    for item in _lista(detalhe["FightCard"]):
        luta_crua = _dicionario(item)
        for canto in (_dicionario(c) for c in _lista(luta_crua["Fighters"])):
            canto["Corner"] = "Blue" if canto["Corner"] == "Red" else "Red"
    invertido = parse_event(bruto, event_id=_EVENT_ID)

    bout_ids = _semeia_card(db_session, _oficial())
    evento_id = db_session.get(Bout, bout_ids[_BLUE_WINNER_FIGHT_ID]).event_id  # type: ignore[union-attr]

    promote_event_bouts(db_session, evento_id, _Espiao(invertido))

    luta = _luta_persistida(db_session, bout_ids[_BLUE_WINNER_FIGHT_ID])
    assert luta.winner_id == _fighter_id(db_session, "Dricus Du Plessis")


def test_promocao_nao_toca_o_canto_persistido(db_session: Session) -> None:
    """D-P8: ``bout_fighters`` não é tocada -- nem canto, nem estatística, nem ``source``.

    O granular round-a-round é domínio da ADR 0007 e está fora desta slice. A promoção escreve
    exclusivamente em ``bouts``.
    """
    official = _oficial()
    bout_ids = _semeia_card(db_session, official)
    evento_id = db_session.get(Bout, bout_ids[_BLUE_WINNER_FIGHT_ID]).event_id  # type: ignore[union-attr]
    antes = sorted(
        (bf.bout_id, bf.fighter_id, bf.corner, bf.source)
        for bf in db_session.scalars(select(BoutFighter))
    )

    promote_event_bouts(db_session, evento_id, _Espiao(official))

    db_session.expire_all()
    depois = sorted(
        (bf.bout_id, bf.fighter_id, bf.corner, bf.source)
        for bf in db_session.scalars(select(BoutFighter))
    )
    assert depois == antes


# --------------------------------------------------------------------------- #
# CA-04 -- sem nenhum "Win", o vencedor é nulo e o método carrega a informação
# --------------------------------------------------------------------------- #


def test_empate_grava_decisao_com_vencedor_nulo(db_session: Session) -> None:
    """CA-04 / D-P3: ``Draw``/``Draw`` -> ``DECISION`` com ``winner_id`` nulo.

    ``BoutMethod`` não tem ``DRAW``; a Sprint 07 da SPEC 011 já calculava ``draws`` de
    ``winner_id IS NULL``.
    """
    official = _oficial()
    bout_ids = _semeia_card(db_session, official)
    evento_id = db_session.get(Bout, bout_ids[_DRAW_FIGHT_ID]).event_id  # type: ignore[union-attr]

    promote_event_bouts(db_session, evento_id, _Espiao(official))

    luta = _luta_persistida(db_session, bout_ids[_DRAW_FIGHT_ID])
    assert luta.method is BoutMethod.DECISION
    assert luta.winner_id is None
    assert luta.status is BoutStatus.COMPLETED


def test_no_contest_real_grava_no_contest_com_vencedor_nulo(db_session: Session) -> None:
    """CA-04: a 7ª luta do UFC 184 (``Could Not Continue``) -> ``NO_CONTEST``, vencedor nulo."""
    official = _oficial(_NO_CONTEST_EVENT_ID)
    bout_ids = _semeia_card(db_session, official)
    evento_id = db_session.get(Bout, bout_ids[_NO_CONTEST_FIGHT_ID]).event_id  # type: ignore[union-attr]

    promote_event_bouts(db_session, evento_id, _Espiao(official))

    luta = _luta_persistida(db_session, bout_ids[_NO_CONTEST_FIGHT_ID])
    assert luta.method is BoutMethod.NO_CONTEST
    assert luta.winner_id is None
    assert luta.ending_time_seconds == 157


# --------------------------------------------------------------------------- #
# CA-06 -- idempotência POR ESTADO: o segundo passe não escreve e não busca
# --------------------------------------------------------------------------- #


def test_segundo_passe_nao_promove_nao_escreve_e_nao_busca(db_session: Session) -> None:
    """CA-06 / RF-04: o segundo passe custa **zero** -- inclusive zero busca.

    Idempotência **por estado, não por flag**: não há coluna "já sincronizado". Depois da
    primeira execução nenhuma luta está ``scheduled``, e é o gate de estado -- antes da busca --
    que devolve o relatório vazio sem chamar o carregador. É o mesmo princípio do descarte de
    ``select_gap_events``, aplicado onde ele funciona em vez de onde ele bloqueia.
    """
    official = _oficial()
    bout_ids = _semeia_card(db_session, official)
    evento_id = db_session.get(Bout, bout_ids[_BLUE_WINNER_FIGHT_ID]).event_id  # type: ignore[union-attr]
    espiao = _Espiao(official)

    primeiro = promote_event_bouts(db_session, evento_id, espiao)
    depois_do_primeiro = _instantaneo(db_session, evento_id)
    segundo = promote_event_bouts(db_session, evento_id, espiao)

    assert len(primeiro.promoted) == _FIGHTS_IN_CARD
    assert espiao.chamadas == 1
    assert segundo.promoted == ()
    assert segundo.without_outcome == ()
    assert segundo.unmatched == ()
    assert segundo.official_consulted is False
    assert espiao.chamadas == 1
    assert _instantaneo(db_session, evento_id) == depois_do_primeiro


def test_evento_sem_luta_agendada_nao_busca_nada(db_session: Session) -> None:
    """RF-04: evento cujas lutas já estão ``completed`` devolve relatório vazio sem buscar."""
    official = _oficial()
    bout_ids = _semeia_card(db_session, official, status=BoutStatus.COMPLETED)
    evento_id = db_session.get(Bout, bout_ids[_BLUE_WINNER_FIGHT_ID]).event_id  # type: ignore[union-attr]
    espiao = _Espiao(official)

    relatorio = promote_event_bouts(db_session, evento_id, espiao)

    assert relatorio.promoted == ()
    assert relatorio.official_consulted is False
    assert espiao.chamadas == 0


def test_evento_inexistente_nao_busca_nada(db_session: Session) -> None:
    """Gate de estado antes da busca: id que não tem luta agendada nenhuma não gasta nada.

    O serviço **não** modela "evento inexistente" como erro: quem traduz isso em 404 é a Sprint
    02, que tem o request. Aqui o que importa é que nada foi buscado nem escrito.
    """
    espiao = _Espiao(_oficial())

    relatorio = promote_event_bouts(db_session, 987654, espiao)

    assert relatorio.promoted == ()
    assert relatorio.official_consulted is False
    assert espiao.chamadas == 0


# --------------------------------------------------------------------------- #
# CA-02 no serviço -- nenhuma promoção parcial (D-P7)
# --------------------------------------------------------------------------- #


def test_rotulo_desconhecido_em_uma_luta_nao_promove_nenhuma(db_session: Session) -> None:
    """CA-02 / D-P7: um rótulo desconhecido no meio do card não deixa promoção parcial.

    O serviço traduz **todas** as lutas casadas antes de atribuir qualquer campo. É isso que
    torna "nenhuma luta promovida com método errado" uma propriedade **estrutural**, em vez de
    depender de o chamador não comitar depois de capturar a exceção.

    O rótulo inventado vai na **última** luta do card, e isso é load-bearing: mutar a primeira
    deixaria o teste sem dentes, porque uma implementação de fase única também levantaria antes
    de escrever a primeira linha. Verificado por mutação -- com o rótulo na última, a versão de
    fase única deixa 11 lutas promovidas e este teste pega.
    """
    bruto = deepcopy(_raw(f"event_live_{_EVENT_ID}.json"))
    detalhe = _dicionario(bruto["LiveEventDetail"])
    ultima = _dicionario(_lista(detalhe["FightCard"])[-1])
    _dicionario(ultima["Result"])["Method"] = "Teleportation"
    mutado = parse_event(bruto, event_id=_EVENT_ID)

    bout_ids = _semeia_card(db_session, _oficial())
    evento_id = db_session.get(Bout, bout_ids[_BLUE_WINNER_FIGHT_ID]).event_id  # type: ignore[union-attr]

    with pytest.raises(UfcOfficialOutcomeError):
        promote_event_bouts(db_session, evento_id, _Espiao(mutado))

    # Nenhum ``rollback`` aqui, de propósito: a prova é justamente que **não havia nada** para
    # desfazer. A exceção subiu na fase de tradução, antes da primeira atribuição (D-P7).
    for bout_id in bout_ids.values():
        luta = _luta_persistida(db_session, bout_id)
        assert luta.status is BoutStatus.SCHEDULED
        assert luta.method is None
        assert luta.round is None
        assert luta.ending_time_seconds is None


# --------------------------------------------------------------------------- #
# Diagnósticos SEPARADOS -- "não promovi" tem duas causas diferentes (D-P10)
# --------------------------------------------------------------------------- #


def test_luta_sem_desfecho_na_fonte_entra_em_without_outcome(db_session: Session) -> None:
    """A fonte ainda não publicou o desfecho: a luta é casada e fica em ``without_outcome``.

    Card inteiro de evento ``Upcoming`` -- é o caso de sincronizar antes de o evento acontecer.
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    bout_ids = _semeia_card(db_session, official)
    evento_id = db_session.get(Bout, next(iter(bout_ids.values()))).event_id  # type: ignore[union-attr]

    relatorio = promote_event_bouts(db_session, evento_id, _Espiao(official))

    assert relatorio.promoted == ()
    assert set(relatorio.without_outcome) == set(bout_ids.values())
    assert relatorio.unmatched == ()
    assert relatorio.official_consulted
    for bout_id in bout_ids.values():
        assert _luta_persistida(db_session, bout_id).status is BoutStatus.SCHEDULED


def test_luta_que_nao_existe_no_card_entra_em_unmatched(db_session: Session) -> None:
    """D-P10: ``unmatched`` e ``without_outcome`` são causas **diferentes** de "não promovi".

    ``unmatched`` é luta agendada que não existe no card da fonte (grafia divergente ou card
    remontado); ``without_outcome`` é luta casada cujo ``Result`` a fonte ainda não publicou.
    Colapsá-las esconderia qual dos dois problemas o evento tem -- a mesma razão pela qual
    ``FighterIdBackfillReport`` mantém quatro listas em vez de um balde.
    """
    official = _oficial()
    bout_ids = _semeia_card(db_session, official)
    evento_id = db_session.get(Bout, bout_ids[_BLUE_WINNER_FIGHT_ID]).event_id  # type: ignore[union-attr]
    intrusa = Bout(event_id=evento_id, status=BoutStatus.SCHEDULED, source=_SOURCE)
    db_session.add(intrusa)
    db_session.flush()
    for nome, canto in (("Nick Klein", Corner.RED), ("Jose Delgado", Corner.BLUE)):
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
        db_session.add(lutador)
        db_session.flush()
        db_session.add(
            BoutFighter(bout_id=intrusa.id, fighter_id=lutador.id, corner=canto, source=_SOURCE)
        )
    db_session.flush()

    relatorio = promote_event_bouts(db_session, evento_id, _Espiao(official))

    assert relatorio.unmatched == (intrusa.id,)
    assert intrusa.id not in relatorio.without_outcome
    assert len(relatorio.promoted) == _FIGHTS_IN_CARD
    assert _luta_persistida(db_session, intrusa.id).status is BoutStatus.SCHEDULED


def test_chave_de_nomes_duplicada_no_card_falha_alto(db_session: Session) -> None:
    """Nunca casar no escuro (ADR 0005): par de nomes repetido no card da fonte levanta.

    Com duas lutas da fonte respondendo pela mesma chave, qualquer escolha gravaria o desfecho
    de uma luta na outra -- e o erro seria invisível, porque as duas "casaram".
    """
    bruto = deepcopy(_raw(f"event_live_{_EVENT_ID}.json"))
    detalhe = _dicionario(bruto["LiveEventDetail"])
    card = [_dicionario(item) for item in _lista(detalhe["FightCard"])]
    card[1]["Fighters"] = deepcopy(card[0]["Fighters"])
    detalhe["FightCard"] = list(card)
    duplicado = parse_event(bruto, event_id=_EVENT_ID)

    bout_ids = _semeia_card(db_session, _oficial())
    evento_id = db_session.get(Bout, bout_ids[_BLUE_WINNER_FIGHT_ID]).event_id  # type: ignore[union-attr]

    with pytest.raises(UfcOfficialOutcomeError):
        promote_event_bouts(db_session, evento_id, _Espiao(duplicado))


def test_promocao_so_toca_o_evento_pedido(db_session: Session) -> None:
    """O filtro é por ``event_id``: luta agendada de outro evento não é promovida.

    Sem o filtro explícito, sincronizar um evento promoveria o card inteiro do banco com o
    desfecho do evento errado -- e os nomes casariam em quem lutou nos dois.
    """
    official = _oficial()
    bout_ids = _semeia_card(db_session, official)
    evento_id = db_session.get(Bout, bout_ids[_BLUE_WINNER_FIGHT_ID]).event_id  # type: ignore[union-attr]
    outro = Event(name="UFC Fight Night: Outro", date=date(2026, 11, 7), source=_SOURCE)
    db_session.add(outro)
    db_session.flush()
    vizinha = Bout(event_id=outro.id, status=BoutStatus.SCHEDULED, source=_SOURCE)
    db_session.add(vizinha)
    db_session.flush()

    promote_event_bouts(db_session, evento_id, _Espiao(official))

    assert _luta_persistida(db_session, vizinha.id).status is BoutStatus.SCHEDULED
    assert _luta_persistida(db_session, vizinha.id).method is None


# --------------------------------------------------------------------------- #
# O carregador real: cache em disco, rede quando preciso, e nenhum erro engolido
# --------------------------------------------------------------------------- #

# Ausência na fonte: HTTP **200** com o envelope vazio -- nunca 404 (medido nos ids 0, 1344,
# 1345, 1350, 1400, 2000, 5000 e 99999).
_ENVELOPE_VAZIO: dict[str, dict[str, object]] = {"LiveEventDetail": {}}
_BASE_URL = "https://d29dxerjsp82wz.cloudfront.net"


class _TransporteEspiao:
    """``httpx.MockTransport`` que **conta** requisições e serve o corpo combinado."""

    def __init__(self, corpo: object, status: int = 200) -> None:
        self._corpo = corpo
        self._status = status
        self.requisicoes = 0

    def _handler(self, request: httpx.Request) -> httpx.Response:
        self.requisicoes += 1
        return httpx.Response(self._status, json=self._corpo)

    @property
    def client(self) -> UfcOfficialClient:
        return UfcOfficialClient(base_url=_BASE_URL, transport=httpx.MockTransport(self._handler))


def test_carregador_oficial_serve_do_cache_sem_tocar_a_rede(tmp_path: Path) -> None:
    """Cache hit custa **zero** requisição -- é o que torna o clique barato (RF não-funcional)."""
    shutil.copy(_FIXTURES / f"event_live_{_EVENT_ID}.json", tmp_path)
    transporte = _TransporteEspiao(_ENVELOPE_VAZIO)

    evento = load_official_event(
        _EVENT_ID, cache=OfficialEventCache(tmp_path), client=transporte.client
    )

    assert evento.event_id == _EVENT_ID
    assert len(evento.fight_card) == _FIGHTS_IN_CARD
    assert transporte.requisicoes == 0


def test_carregador_oficial_baixa_e_materializa_o_payload_cru(tmp_path: Path) -> None:
    """Cache miss busca uma vez e grava o JSON **cru** -- o próximo clique não repete a rede."""
    bruto = _raw(f"event_live_{_EVENT_ID}.json")
    transporte = _TransporteEspiao(bruto)
    cache = OfficialEventCache(tmp_path)

    evento = load_official_event(_EVENT_ID, cache=cache, client=transporte.client)

    assert evento.event_id == _EVENT_ID
    assert transporte.requisicoes == 1
    em_disco = json.loads((tmp_path / f"event_live_{_EVENT_ID}.json").read_text(encoding="utf-8"))
    assert em_disco == bruto


def test_carregador_oficial_recusa_envelope_vazio_sem_congelar_o_id(tmp_path: Path) -> None:
    """Envelope vazio levanta e **nada** vai para o disco: gravá-lo congelaria o id para sempre.

    A fonte responde 200 com ``{"LiveEventDetail": {}}`` para id inexistente. Aqui há **um** id
    só, então "não existe" não é um buraco a pular: é a resposta do endpoint, e ela tem de ser
    ruidosa.
    """
    transporte = _TransporteEspiao(_ENVELOPE_VAZIO)

    with pytest.raises(UfcOfficialError):
        load_official_event(_EVENT_ID, cache=OfficialEventCache(tmp_path), client=transporte.client)

    assert not (tmp_path / f"event_live_{_EVENT_ID}.json").exists()


def test_carregador_oficial_propaga_falha_de_transporte(tmp_path: Path) -> None:
    """``UfcOfficialError`` **não** é engolido aqui -- diferente de ``discovery._fetch_payload``.

    Aquele engole de propósito, para a varredura de mais de mil ids não morrer no primeiro
    soluço da origem. Aqui há um id só, e engolir transformaria "a fonte está fora do ar" em "o
    evento não existe": o 502 do endpoint viraria um 200 mentindo.
    """
    transporte = _TransporteEspiao(_ENVELOPE_VAZIO, status=503)

    with pytest.raises(UfcOfficialError):
        load_official_event(_EVENT_ID, cache=OfficialEventCache(tmp_path), client=transporte.client)


# --------------------------------------------------------------------------- #
# Casamento por identificador quando o nome diverge (2026-12-10)
# --------------------------------------------------------------------------- #
#
# Casos reais que sobraram agendados depois da sincronização automática:
# - 9142 (evento 830): persistida "Matthieu Duclos", fonte "Matthieu Letho-Duclos" -- os dois
#   cantos têm ``ufc_fighter_id``, e ele é o mesmo da fonte;
# - 9024 (evento 810): persistida "Joseph Kropschot" (sem id), fonte "Joe Kropschot" -- o outro
#   canto (Nick Klein) tem id.


def _evento_da_luta(session: Session, bout_id: int) -> int:
    luta = session.get(Bout, bout_id)
    assert luta is not None
    return luta.event_id


def _renomeia(session: Session, fighter_id: int, nome: str, ufc_fighter_id: str | None) -> None:
    lutador = session.get(Fighter, fighter_id)
    assert lutador is not None
    lutador.name = nome
    lutador.name_normalized = normalize_name(nome)
    lutador.ufc_fighter_id = ufc_fighter_id
    session.flush()


def _cantos_da_fonte(official: UfcOfficialEvent, fight_id: int) -> dict[Corner, UfcOfficialFighter]:
    fight = next(f for f in official.fight_card if f.fight_id == fight_id)
    return {canto.corner: canto for canto in fight.fighters}


def _carimba(session: Session, nome: str, ufc_fighter_id: str) -> int:
    fighter_id = _fighter_id(session, nome)
    lutador = session.get(Fighter, fighter_id)
    assert lutador is not None
    lutador.ufc_fighter_id = ufc_fighter_id
    session.flush()
    return fighter_id


def _nome_do(canto: UfcOfficialFighter) -> str:
    return f"{canto.name.first_name} {canto.name.last_name}".strip()


def test_nome_divergente_casa_pelo_par_de_identificadores(db_session: Session) -> None:
    """Os dois cantos com ``ufc_fighter_id`` igual ao da fonte: é a mesma luta, promove."""
    official = _oficial()
    bout_ids = _semeia_card(db_session, official)
    cantos = _cantos_da_fonte(official, _BLUE_WINNER_FIGHT_ID)
    vermelho, azul = cantos[Corner.RED], cantos[Corner.BLUE]
    _carimba(db_session, _nome_do(azul), str(azul.fighter_id))
    vermelho_id = _carimba(db_session, _nome_do(vermelho), str(vermelho.fighter_id))
    _renomeia(
        db_session, vermelho_id, f"{_nome_do(vermelho)} Grafia Antiga", str(vermelho.fighter_id)
    )

    relatorio = promote_event_bouts(
        db_session, _evento_da_luta(db_session, bout_ids[_BLUE_WINNER_FIGHT_ID]), lambda: official
    )

    luta = _luta_persistida(db_session, bout_ids[_BLUE_WINNER_FIGHT_ID])
    assert bout_ids[_BLUE_WINNER_FIGHT_ID] in relatorio.promoted
    assert luta.status is BoutStatus.COMPLETED
    assert luta.winner_id == _fighter_id(db_session, _nome_do(azul))


def test_canto_sem_id_casa_pela_ancora_e_pelo_sobrenome(db_session: Session) -> None:
    """Um canto casa por id; o outro, sem id, tem o mesmo sobrenome do adversário da fonte."""
    official = _oficial()
    bout_ids = _semeia_card(db_session, official)
    cantos = _cantos_da_fonte(official, _BLUE_WINNER_FIGHT_ID)
    vermelho, azul = cantos[Corner.RED], cantos[Corner.BLUE]
    _carimba(db_session, _nome_do(vermelho), str(vermelho.fighter_id))
    azul_id = _fighter_id(db_session, _nome_do(azul))
    sobrenome = azul.name.last_name
    _renomeia(db_session, azul_id, f"Apelido {sobrenome}", None)

    relatorio = promote_event_bouts(
        db_session, _evento_da_luta(db_session, bout_ids[_BLUE_WINNER_FIGHT_ID]), lambda: official
    )

    luta = _luta_persistida(db_session, bout_ids[_BLUE_WINNER_FIGHT_ID])
    assert bout_ids[_BLUE_WINNER_FIGHT_ID] in relatorio.promoted
    assert luta.winner_id == azul_id


def test_canto_sem_id_de_sobrenome_diferente_nao_casa(db_session: Session) -> None:
    """Sem sobrenome igual, o canto sem id pode ser outra pessoa (troca): nunca casar no escuro."""
    official = _oficial()
    bout_ids = _semeia_card(db_session, official)
    cantos = _cantos_da_fonte(official, _BLUE_WINNER_FIGHT_ID)
    vermelho, azul = cantos[Corner.RED], cantos[Corner.BLUE]
    _carimba(db_session, _nome_do(vermelho), str(vermelho.fighter_id))
    _renomeia(db_session, _fighter_id(db_session, _nome_do(azul)), "Outra Pessoa", None)

    relatorio = promote_event_bouts(
        db_session, _evento_da_luta(db_session, bout_ids[_BLUE_WINNER_FIGHT_ID]), lambda: official
    )

    assert bout_ids[_BLUE_WINNER_FIGHT_ID] in relatorio.unmatched
