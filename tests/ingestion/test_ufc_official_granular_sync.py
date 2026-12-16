"""O granular da fonte oficial ganha **escritor** (correção da SPEC 012).

Terceiro defeito que o humano relatou usando a feature: "tem esse evento e o do dia 10/10 que
não foram ingeridos". Medido no acervo inteiro em 2026-10-16: **seis** eventos (802 a 807) têm
luta realizada, desfecho promovido e **zero** estatística -- nenhuma linha de ``bout_fighters``
com total, nenhuma linha de ``bout_fighter_rounds``. O evento 801 é o único que foi ingerido de
verdade (24 cantos com total, 52 rounds), e veio pela Cito.

A causa é um leitor sem escritor: ``UfcOfficialClient.fetch_fight_granular`` existe desde a SPEC
008 e ``ingestion.ufc_official.granular_measurement`` **mede** o granular sem nunca escrevê-lo
(o docstring dele o declara). A ADR 0007 já decidiu que a fonte oficial é a **autoridade** do
round-a-round na janela de 2010-03-21 em diante -- concordância total, de graça, sem quota --, e
o que faltava era quem gravasse.

O que estes testes fixam
------------------------
1. **O conserto**: evento com luta realizada e zero estatística passa a ter os 22 totais por
   canto e o round-a-round, com os valores **da captura verbatim**.
2. **Idempotência**: rodar duas vezes não duplica round nem soma total.
3. **O gate está chaveado em completude, não em existência** -- a lição do padrão de três desta
   sessão (``get_or_fetch``, ``promote_event_bouts``, ``select_gap_events``). Canto com total e
   **sem** round-a-round continua sendo consultado.
4. **``source`` é a origem da LINHA**: o backfill dos totais mantém o ``source`` que a linha
   tinha; as linhas novas de ``bout_fighter_rounds`` nascem com o da fonte oficial.
5. **Nunca escrever no escuro**: luta sem contraparte no card, luta sem granular publicado e
   canto fora dos cantos persistidos não escrevem **nada**.

Nenhum teste toca a rede e nenhum importa ``ingestion.cito`` -- este caminho é gratuito e não
consome um único pedido do free tier. Os payloads são capturas verbatim de
``fixtures/ufc_official/``; onde uma luta sem captura própria precisa de granular, a captura real
de ``fight_live_10214.json`` é **re-apontada** para os identificadores daquela luta (``deepcopy``
+ troca de id, o padrão já estabelecido em ``test_ufc_official_contract_real_payload.py``), com
os 22 valores preservados.
"""

from __future__ import annotations

import ast
import inspect
import json
from collections.abc import Callable
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
from typing import cast

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutMethod, BoutStatus, Corner
from apps.bouts.models import Bout, BoutFighter, BoutFighterRound
from apps.events.models import Event
from apps.fighters.models import Fighter
from ingestion.normalize import normalize_name
from ingestion.ufc_official import OFFICIAL_WINDOW_START, granular_sync
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.client import UfcOfficialClient
from ingestion.ufc_official.dto import (
    UfcOfficialEvent,
    UfcOfficialFightGranular,
    parse_event,
    parse_fight_granular,
)
from ingestion.ufc_official.granular_measurement import MEASURED_FIELDS
from ingestion.ufc_official.granular_sync import (
    SOURCE,
    GranularSkipReason,
    incomplete_bouts,
    run_granular_sync,
    select_events_missing_granular,
    sync_event_granular,
)

_FIXTURES = Path(__file__).parent / "fixtures" / "ufc_official"

# UFC 282: Blachowicz vs. Ankalaev -- ``Status`` ``Final``, 12 lutas, dentro da janela da ADR
# 0007. Escolhido porque é o **único** par de capturas versionadas em que o endpoint de luta e o
# card do evento descrevem o MESMO evento: ``fight_live_10214.json`` é a luta 10214 deste card.
_EVENT_ID = 1124
_EVENT_NAME = "UFC 282: Blachowicz vs. Ankalaev"
_EVENT_DATE = date(2022, 12, 10)
_CARD_FIGHTS = 12

# Till x Du Plessis: captura de luta verbatim, ``Status`` ``Final``, granular completo nos dois
# cantos e três rounds cada. É daqui que saem os valores asseridos -- nada inventado.
_REAL_FIGHT_ID = 10214
_RED_NAME = "Darren Till"
_BLUE_NAME = "Dricus Du Plessis"
_RED_FIGHTER_ID = 2544
_BLUE_FIGHTER_ID = 3599
_REAL_ROUNDS = 3

# Captura real de luta **sem** granular publicado: ``FightStats`` e ``RoundStats`` presentes e
# vazios (luta do UFC 331 que ainda não havia acontecido). É a prova de que ausência de conteúdo
# não vira linha zerada.
_EMPTY_FIGHT_ID = 13017

# ``source`` das linhas pré-existentes. A linhagem real dos seis eventos defasados é a Cito (e,
# nas lutas que a inserção de card criou, ``ufc_official``), e é sobre ela que morde a asserção
# "o backfill não reescreve o ``source`` de quem já existia".
_SOURCE_PREEXISTENTE = "cito"


# --------------------------------------------------------------------------- #
# Capturas verbatim e o granular por luta.
# --------------------------------------------------------------------------- #


def _raw(nome: str) -> dict[str, object]:
    """Lê uma captura verbatim, exatamente como o CDN a devolveu."""
    return cast("dict[str, object]", json.loads((_FIXTURES / nome).read_text(encoding="utf-8")))


def _oficial() -> UfcOfficialEvent:
    """O card do evento de referência, validado pelo DTO da borda."""
    return parse_event(_raw(f"event_live_{_EVENT_ID}.json"), event_id=_EVENT_ID)


def _card_cru() -> list[dict[str, object]]:
    """As lutas do card, **cruas** -- é de ``Fighters[]`` daqui que o re-apontamento parte."""
    detalhe = cast("dict[str, object]", _raw(f"event_live_{_EVENT_ID}.json")["LiveEventDetail"])
    return cast("list[dict[str, object]]", detalhe["FightCard"])


def _granular_payload(fight_id: int) -> dict[str, object]:
    """O payload de granular desta luta: captura própria quando existe, re-apontada quando não.

    A luta 10214 tem captura verbatim e é servida como está. As outras onze lutas do card não
    têm captura própria (seriam onze arquivos a mais), então recebem a **mesma** captura com
    ``FightId``, ``Fighters[]`` e os ``FighterId`` de ``FightStats``/``RoundStats`` trocados
    pelos daquela luta -- ``Fighters[]`` vem verbatim do card do próprio evento, cujo conjunto
    de chaves é idêntico ao do endpoint de luta (medido, ver o README das fixtures).

    Os 22 valores de estatística **não** são tocados: trocar identificador numa captura crua é o
    padrão de mutação já estabelecido no projeto; inventar o payload inteiro é o que escondeu a
    divergência ``sigStrikes`` do M5 por meses.
    """
    bruto = deepcopy(_raw(f"fight_live_{_REAL_FIGHT_ID}.json"))
    detalhe = cast("dict[str, object]", bruto["LiveFightDetail"])
    if fight_id == _REAL_FIGHT_ID:
        return bruto

    do_card = next(luta for luta in _card_cru() if luta["FightId"] == fight_id)
    cantos = cast("list[dict[str, object]]", do_card["Fighters"])
    detalhe["FightId"] = fight_id
    detalhe["Fighters"] = deepcopy(cantos)
    ids = [canto["FighterId"] for canto in cantos]
    for indice, linha in enumerate(cast("list[dict[str, object]]", detalhe["FightStats"])):
        linha["FighterId"] = ids[indice]
    for indice, entrada in enumerate(cast("list[dict[str, object]]", detalhe["RoundStats"])):
        entrada["FighterId"] = ids[indice]
    return bruto


def _granular(fight_id: int) -> UfcOfficialFightGranular:
    """O granular desta luta, validado pelo DTO da borda."""
    return parse_fight_granular(_granular_payload(fight_id), fight_id=fight_id)


def _vazio(fight_id: int) -> UfcOfficialFightGranular:
    """O granular da captura real **sem** estatística, re-apontado para esta luta.

    ``FightStats``/``RoundStats`` vazios são a forma legítima da fonte dizer "esta luta não tem
    estatística publicada"; os cantos vêm do card para que o casamento por nome ainda aconteça.
    """
    bruto = deepcopy(_raw(f"fight_live_{_EMPTY_FIGHT_ID}.json"))
    detalhe = cast("dict[str, object]", bruto["LiveFightDetail"])
    do_card = next(luta for luta in _card_cru() if luta["FightId"] == fight_id)
    detalhe["FightId"] = fight_id
    detalhe["Fighters"] = deepcopy(do_card["Fighters"])
    return parse_fight_granular(bruto, fight_id=fight_id)


class _Buscador:
    """``fetch_granular`` de teste que **conta** as consultas -- é assim que o gate é observável.

    Sem a contagem, "a segunda execução não busca nada" ficaria afirmada e não demonstrada: o
    efeito no banco é o mesmo com ou sem a busca.
    """

    def __init__(self, granular: Callable[[int], UfcOfficialFightGranular] = _granular) -> None:
        self._granular = granular
        self.fight_ids: list[int] = []

    def __call__(self, fight_id: int) -> UfcOfficialFightGranular:
        self.fight_ids.append(fight_id)
        return self._granular(fight_id)

    @property
    def chamadas(self) -> int:
        return len(self.fight_ids)


# --------------------------------------------------------------------------- #
# Estado persistido: o retrato dos seis eventos defasados.
# --------------------------------------------------------------------------- #


def _seed_evento(
    session: Session, *, event_date: date = _EVENT_DATE, nome: str = _EVENT_NAME
) -> Event:
    """Persiste o evento com o ``ufc_event_id`` carimbado e nenhuma luta.

    ``nome`` existe porque ``uq_event_name_date`` impede dois eventos com o mesmo par -- os
    testes de escopo precisam de vizinhos, e todos apontam para o mesmo card da fonte, que é o
    único com captura de luta versionada.
    """
    evento = Event(
        name=nome,
        date=event_date,
        location=None,
        source=_SOURCE_PREEXISTENTE,
        ufc_event_id=str(_EVENT_ID),
    )
    session.add(evento)
    session.flush()
    return evento


def _seed_lutas(
    session: Session,
    evento: Event,
    *,
    fight_ids: list[int],
    status: BoutStatus = BoutStatus.COMPLETED,
) -> dict[int, int]:
    """Persiste as lutas do card indicadas, com desfecho e **zero** estatística.

    É o retrato medido dos eventos 802 a 807: luta realizada, método/round/vencedor gravados
    pela promoção, e todos os 22 campos de ``bout_fighters`` nulos. Devolve
    ``{FightId da fonte -> bouts.id}``.
    """
    oficial = _oficial()
    por_fight_id = {fight.fight_id: fight for fight in oficial.fight_card}
    bout_ids: dict[int, int] = {}
    for fight_id in fight_ids:
        fight = por_fight_id[fight_id]
        luta = Bout(
            event_id=evento.id,
            method=BoutMethod.KO_TKO if status is BoutStatus.COMPLETED else None,
            round=3 if status is BoutStatus.COMPLETED else None,
            ending_time_seconds=163 if status is BoutStatus.COMPLETED else None,
            status=status,
            source=_SOURCE_PREEXISTENTE,
        )
        session.add(luta)
        session.flush()
        bout_ids[fight_id] = luta.id
        for canto in fight.fighters:
            nome = f"{canto.name.first_name} {canto.name.last_name}".strip()
            session.add(
                BoutFighter(
                    bout_id=luta.id,
                    fighter_id=_get_or_create_fighter(session, nome),
                    corner=canto.corner,
                    source=_SOURCE_PREEXISTENTE,
                )
            )
    session.flush()
    return bout_ids


def _get_or_create_fighter(session: Session, nome: str) -> int:
    """Lutador persistido de ``source="cito"``, como os eventos defasados o têm."""
    normalizado = normalize_name(nome)
    existente = session.scalars(
        select(Fighter).where(Fighter.name_normalized == normalizado)
    ).first()
    if existente is not None:
        return existente.id
    lutador = Fighter(
        name=nome,
        name_normalized=normalizado,
        nickname=None,
        date_of_birth=None,
        wins=0,
        losses=0,
        draws=0,
        source=_SOURCE_PREEXISTENTE,
    )
    session.add(lutador)
    session.flush()
    return lutador.id


def _cantos(session: Session, bout_id: int) -> dict[str, BoutFighter]:
    """Os cantos persistidos da luta, indexados pelo nome normalizado do lutador."""
    session.flush()
    session.expire_all()
    rows = session.execute(
        select(BoutFighter, Fighter.name_normalized)
        .join(Fighter, Fighter.id == BoutFighter.fighter_id)
        .where(BoutFighter.bout_id == bout_id)
    ).all()
    return {nome: canto for canto, nome in rows}


def _rounds(session: Session, bout_fighter_id: int) -> list[BoutFighterRound]:
    """As linhas de round-a-round de um canto, em ordem de round."""
    session.flush()
    session.expire_all()
    return list(
        session.scalars(
            select(BoutFighterRound)
            .where(BoutFighterRound.bout_fighter_id == bout_fighter_id)
            .order_by(BoutFighterRound.round)
        )
    )


def _contagens(session: Session) -> tuple[int, int]:
    """``COUNT(*)`` das duas tabelas do granular -- o que a idempotência compara."""
    session.flush()
    return (
        session.scalar(select(func.count()).select_from(BoutFighter)) or 0,
        session.scalar(select(func.count()).select_from(BoutFighterRound)) or 0,
    )


# --------------------------------------------------------------------------- #
# O conserto: o evento com desfecho e zero estatística passa a ter granular.
# --------------------------------------------------------------------------- #


def test_preenche_os_totais_e_insere_o_round_a_round(db_session: Session) -> None:
    """O defeito relatado: luta realizada sem uma única estatística ganha o granular da fonte.

    Os valores asseridos são os da captura verbatim ``fight_live_10214.json`` -- Till com 35 de
    70 golpes significativos e ``0:23`` de controle, Du Plessis com 86 de 147 e ``5:33`` --, e
    os três rounds de cada canto entram um por linha. Nenhuma média, nenhuma pré-agregação: é o
    princípio inegociável do CLAUDE.md levado ao nível do round.
    """
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])
    buscador = _Buscador()

    report = sync_event_granular(db_session, evento.id, _oficial(), buscador)

    assert report.bouts_filled == (bout_ids[_REAL_FIGHT_ID],)
    assert report.skipped == ()
    assert report.fights_consulted == 1
    assert report.rounds_inserted == 2 * _REAL_ROUNDS
    # 22 campos x 2 cantos, todos nulos antes.
    assert report.totals_filled == 44

    cantos = _cantos(db_session, bout_ids[_REAL_FIGHT_ID])
    till = cantos[normalize_name(_RED_NAME)]
    du_plessis = cantos[normalize_name(_BLUE_NAME)]
    assert (till.sig_strikes_landed, till.sig_strikes_attempted) == (35, 70)
    assert till.control_time_seconds == 23
    assert till.reversals == 1
    assert till.takedowns_landed == 1
    assert (du_plessis.sig_strikes_landed, du_plessis.sig_strikes_attempted) == (86, 147)
    assert du_plessis.control_time_seconds == 5 * 60 + 33

    rounds_till = _rounds(db_session, till.id)
    assert [linha.round for linha in rounds_till] == [1, 2, 3]
    assert [linha.sig_strikes_landed for linha in rounds_till] == [6, 18, 11]
    assert [linha.control_time_seconds for linha in rounds_till] == [23, 0, 0]
    rounds_du_plessis = _rounds(db_session, du_plessis.id)
    assert [linha.sig_strikes_landed for linha in rounds_du_plessis] == [60, 10, 16]
    assert [linha.control_time_seconds for linha in rounds_du_plessis] == [236, 87, 10]


def test_o_card_inteiro_recebe_granular_em_uma_execucao(db_session: Session) -> None:
    """Os seis eventos defasados têm 12 a 14 lutas cada: o escritor fecha o card, não uma luta.

    Uma consulta por luta, todas gratuitas -- a fonte oficial não tem quota, ao contrário da
    Cito, cujo portão (``select_gap_events``) é justamente o que deixou estes eventos sem rota
    de volta.
    """
    evento = _seed_evento(db_session)
    oficial = _oficial()
    bout_ids = _seed_lutas(
        db_session, evento, fight_ids=[fight.fight_id for fight in oficial.fight_card]
    )
    buscador = _Buscador()

    report = sync_event_granular(db_session, evento.id, oficial, buscador)

    assert len(bout_ids) == _CARD_FIGHTS
    assert len(report.bouts_filled) == _CARD_FIGHTS
    assert report.fights_consulted == _CARD_FIGHTS
    assert report.skipped == ()
    assert report.rounds_inserted == _CARD_FIGHTS * 2 * _REAL_ROUNDS
    assert report.totals_filled == _CARD_FIGHTS * 2 * 22


def test_rodar_duas_vezes_nao_duplica_round_nem_soma_total(db_session: Session) -> None:
    """Idempotência é lei: a segunda execução insere zero, preenche zero e não muda valor.

    A chave natural é ``(bout_fighter_id, round)``, a mesma que ``uq_bout_fighter_round``
    sustenta no banco e que o backfill da Cito já usava -- restrição 2 da ADR 0007.
    """
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])
    sync_event_granular(db_session, evento.id, _oficial(), _Buscador())
    antes = _contagens(db_session)
    till_antes = _cantos(db_session, bout_ids[_REAL_FIGHT_ID])[normalize_name(_RED_NAME)]
    valor_antes = till_antes.sig_strikes_landed

    report = sync_event_granular(db_session, evento.id, _oficial(), _Buscador())

    assert report.rounds_inserted == 0
    assert report.totals_filled == 0
    assert report.bouts_filled == ()
    assert _contagens(db_session) == antes
    till_depois = _cantos(db_session, bout_ids[_REAL_FIGHT_ID])[normalize_name(_RED_NAME)]
    assert till_depois.sig_strikes_landed == valor_antes == 35


def test_segunda_execucao_nao_consulta_a_fonte(db_session: Session) -> None:
    """O gate age **antes** da busca: card completo, zero consultas.

    É o mesmo princípio que tornou o rerun do M6 gratuito, aplicado onde ele funciona. Aqui a
    busca não custa quota, mas custa tempo e expõe a execução a um soluço da origem sem ter nada
    a ganhar.
    """
    evento = _seed_evento(db_session)
    _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])
    sync_event_granular(db_session, evento.id, _oficial(), _Buscador())

    buscador = _Buscador()
    report = sync_event_granular(db_session, evento.id, _oficial(), buscador)

    assert buscador.chamadas == 0
    assert report.fights_consulted == 0


def test_o_gate_esta_chaveado_em_completude_nao_em_existencia(db_session: Session) -> None:
    """Canto com os 22 totais e **sem** round-a-round continua sendo consultado.

    É a pergunta que importa. O padrão de três desta sessão -- ``get_or_fetch`` perguntando
    "tenho arquivo?", ``promote_event_bouts`` perguntando "a linha existe?" e
    ``select_gap_events`` perguntando "conheço o evento?" -- é sempre um portão chaveado em
    **existência** quando a necessidade é **completude**. Um gate que perguntasse "esta luta tem
    alguma estatística?" veria os totais preenchidos e deixaria o round-a-round de fora para
    sempre, que é exatamente o grão que alimenta as features do M5.
    """
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])
    # Totais completos (o granular da própria fonte), round-a-round ausente.
    primeiro = sync_event_granular(db_session, evento.id, _oficial(), _Buscador())
    assert primeiro.rounds_inserted == 2 * _REAL_ROUNDS
    for canto in _cantos(db_session, bout_ids[_REAL_FIGHT_ID]).values():
        for linha in _rounds(db_session, canto.id):
            db_session.delete(linha)
    db_session.flush()

    buscador = _Buscador()
    report = sync_event_granular(db_session, evento.id, _oficial(), buscador)

    assert buscador.chamadas == 1
    assert report.rounds_inserted == 2 * _REAL_ROUNDS
    assert report.totals_filled == 0  # os totais já estavam lá e não foram tocados


def test_luta_com_um_campo_nulo_nos_totais_e_reconsultada(db_session: Session) -> None:
    """Completude é dos 22 campos, não de um campo-sentinela.

    Um gate que olhasse só ``sig_strikes_landed`` daria o canto por completo e deixaria
    ``reversals`` -- ou qualquer um dos splits do M5 -- nulo para sempre.
    """
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])
    sync_event_granular(db_session, evento.id, _oficial(), _Buscador())
    till = _cantos(db_session, bout_ids[_REAL_FIGHT_ID])[normalize_name(_RED_NAME)]
    till.reversals = None
    db_session.flush()

    buscador = _Buscador()
    report = sync_event_granular(db_session, evento.id, _oficial(), buscador)

    assert buscador.chamadas == 1
    assert report.totals_filled == 1
    assert _cantos(db_session, bout_ids[_REAL_FIGHT_ID])[normalize_name(_RED_NAME)].reversals == 1


def test_gate_reporta_a_luta_incompleta_sem_tocar_a_fonte(db_session: Session) -> None:
    """``incomplete_bouts`` é consulta pura: diz quais lutas precisam do granular, e nada mais."""
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])

    incompletas = incomplete_bouts(db_session, evento.id)

    assert [luta.bout_id for luta in incompletas] == [bout_ids[_REAL_FIGHT_ID]]
    assert set(incompletas[0].corners) == {
        normalize_name(_RED_NAME),
        normalize_name(_BLUE_NAME),
    }


# --------------------------------------------------------------------------- #
# ``source``: origem da LINHA, nunca do campo.
# --------------------------------------------------------------------------- #


def test_backfill_mantem_o_source_da_linha_e_o_round_nasce_da_fonte(db_session: Session) -> None:
    """A linha de ``bout_fighters`` já existe, então preenchê-la é backfill: ``source`` não muda.

    Convenção do CLAUDE.md, decidida pelo humano em 2026-09-01: ``source`` é a origem da LINHA
    (quem a criou), não de cada campo. A procedência do enriquecimento fica rastreável nas linhas
    de ``bout_fighter_rounds``, que são **novas** e nascem ``"ufc_official"``. Valor composto
    (``"cito+ufc"``) é proibido: consumidores reais comparam por igualdade -- o backfill de peso
    filtra ``source="kaggle"``.
    """
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])

    sync_event_granular(db_session, evento.id, _oficial(), _Buscador())

    cantos = _cantos(db_session, bout_ids[_REAL_FIGHT_ID])
    assert {canto.source for canto in cantos.values()} == {_SOURCE_PREEXISTENTE}
    rounds = [linha for canto in cantos.values() for linha in _rounds(db_session, canto.id)]
    assert len(rounds) == 2 * _REAL_ROUNDS
    assert {linha.source for linha in rounds} == {SOURCE}
    assert SOURCE == "ufc_official"


def test_nao_sobrescreve_total_ja_preenchido(db_session: Session) -> None:
    """Valor presente é preservado, mesmo divergindo da fonte -- e os nulos ao lado dele enchem.

    A ADR 0007 deu à fonte oficial a autoridade do round-a-round, não licença para reescrever o
    que outra linhagem já gravou em ``bout_fighters``: reescrever é a **migração**, explicitamente
    fora do escopo da ADR. A política é a de ``cito.backfill_rounds.fill_bout_fighter_totals`` e
    de ``ufc_official.anthropometry`` -- preenche o nulo, nunca sobrescreve.
    """
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])
    till = _cantos(db_session, bout_ids[_REAL_FIGHT_ID])[normalize_name(_RED_NAME)]
    till.sig_strikes_landed = 999
    db_session.flush()

    report = sync_event_granular(db_session, evento.id, _oficial(), _Buscador())

    assert report.totals_filled == 43  # 44 campos nulos menos o que já estava preenchido
    depois = _cantos(db_session, bout_ids[_REAL_FIGHT_ID])[normalize_name(_RED_NAME)]
    assert depois.sig_strikes_landed == 999
    assert depois.sig_strikes_attempted == 70


# --------------------------------------------------------------------------- #
# Nunca escrever no escuro: as quatro recusas, cada uma nomeada.
# --------------------------------------------------------------------------- #


def test_luta_sem_contraparte_no_card_nao_escreve_nada(db_session: Session) -> None:
    """Par de nomes que o card da fonte não tem: recusa nomeada, zero escrita.

    Grafia divergente é real e medida nos eventos-alvo -- ``'Michael Venom Page'`` persistido
    contra ``'michael page'`` da fonte, apóstrofo curvo que ``normalize_name`` apaga. Casar às
    cegas gravaria a estatística de uma luta em outra.
    """
    evento = _seed_evento(db_session)
    luta = Bout(
        event_id=evento.id,
        method=BoutMethod.KO_TKO,
        round=1,
        status=BoutStatus.COMPLETED,
        source=_SOURCE_PREEXISTENTE,
    )
    db_session.add(luta)
    db_session.flush()
    for nome, canto in (("Ze Colmeia", Corner.RED), ("Catatau Silva", Corner.BLUE)):
        db_session.add(
            BoutFighter(
                bout_id=luta.id,
                fighter_id=_get_or_create_fighter(db_session, nome),
                corner=canto,
                source=_SOURCE_PREEXISTENTE,
            )
        )
    db_session.flush()
    antes = _contagens(db_session)
    buscador = _Buscador()

    report = sync_event_granular(db_session, evento.id, _oficial(), buscador)

    assert report.skipped == ((luta.id, GranularSkipReason.UNMATCHED_BOUT),)
    assert report.bouts_filled == ()
    assert buscador.chamadas == 0  # a recusa acontece ANTES da consulta
    assert _contagens(db_session) == antes


def test_luta_sem_granular_publicado_nao_escreve_nada(db_session: Session) -> None:
    """``FightStats``/``RoundStats`` presentes e **vazios**: ausência permanece ausência.

    A captura real ``fight_live_13017.json`` é a prova versionada dessa forma. Escrever zero no
    lugar da ausência entraria como valor plausível em qualquer média calculada depois.
    """
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])
    antes = _contagens(db_session)
    buscador = _Buscador(_vazio)

    report = sync_event_granular(db_session, evento.id, _oficial(), buscador)

    assert report.skipped == ((bout_ids[_REAL_FIGHT_ID], GranularSkipReason.NO_OFFICIAL_STATS),)
    assert report.rounds_inserted == 0
    assert report.totals_filled == 0
    assert buscador.chamadas == 1  # aqui a fonte FOI consultada; o vazio é resposta dela
    assert _contagens(db_session) == antes
    canto = _cantos(db_session, bout_ids[_REAL_FIGHT_ID])[normalize_name(_RED_NAME)]
    assert canto.sig_strikes_landed is None


def test_canto_da_fonte_fora_dos_cantos_persistidos_nao_escreve_nada(db_session: Session) -> None:
    """Um canto que não casa descarta a luta inteira -- nem o canto que casou recebe algo.

    Gravar só o lado que casou deixaria metade da luta com estatística e metade sem, e o meio
    preenchido é indistinguível de "a fonte não tinha o outro canto". A decisão e a escrita são
    separadas por luta justamente para isso.
    """
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])
    antes = _contagens(db_session)

    def com_canto_renomeado(fight_id: int) -> UfcOfficialFightGranular:
        bruto = _granular_payload(fight_id)
        detalhe = cast("dict[str, object]", bruto["LiveFightDetail"])
        cantos = cast("list[dict[str, object]]", detalhe["Fighters"])
        cast("dict[str, object]", cantos[0]["Name"])["LastName"] = "Tillenson"
        return parse_fight_granular(bruto, fight_id=fight_id)

    report = sync_event_granular(db_session, evento.id, _oficial(), _Buscador(com_canto_renomeado))

    assert report.skipped == ((bout_ids[_REAL_FIGHT_ID], GranularSkipReason.UNMATCHED_CORNER),)
    assert report.bouts_filled == ()
    assert _contagens(db_session) == antes
    cantos = _cantos(db_session, bout_ids[_REAL_FIGHT_ID])
    assert cantos[normalize_name(_BLUE_NAME)].sig_strikes_landed is None


def test_dois_cantos_com_o_mesmo_nome_normalizado_nao_recebem_nada(db_session: Session) -> None:
    """Luta cujos dois cantos colapsam na mesma chave de nome: recusa, nunca palpite.

    É a forma que o acervo de fato produz -- ``Jan Blachowicz`` existiu em duas linhas de
    ``fighters`` (596 do Kaggle e 2668 da Cito) antes da mesclagem, e ``name_normalized`` não é
    único no schema. Sem saber qual linha é qual canto, escrever trocaria os números dos dois
    lutadores.
    """
    evento = _seed_evento(db_session)
    luta = Bout(
        event_id=evento.id,
        method=BoutMethod.KO_TKO,
        round=1,
        status=BoutStatus.COMPLETED,
        source=_SOURCE_PREEXISTENTE,
    )
    db_session.add(luta)
    db_session.flush()
    for canto in (Corner.RED, Corner.BLUE):
        duplicado = Fighter(
            name=_RED_NAME,
            name_normalized=normalize_name(_RED_NAME),
            nickname=None,
            date_of_birth=None,
            wins=0,
            losses=0,
            draws=0,
            source=_SOURCE_PREEXISTENTE,
        )
        db_session.add(duplicado)
        db_session.flush()
        db_session.add(
            BoutFighter(
                bout_id=luta.id,
                fighter_id=duplicado.id,
                corner=canto,
                source=_SOURCE_PREEXISTENTE,
            )
        )
    db_session.flush()
    antes = _contagens(db_session)
    buscador = _Buscador()

    report = sync_event_granular(db_session, evento.id, _oficial(), buscador)

    assert report.skipped == ((luta.id, GranularSkipReason.AMBIGUOUS_CORNER),)
    assert buscador.chamadas == 0
    assert _contagens(db_session) == antes


def test_luta_agendada_nao_e_consultada_nem_recebe_estatistica(db_session: Session) -> None:
    """Estatística é de luta **realizada** (M9, RF-07): a agendada fica de fora do gate.

    O evento 805 é o caso real -- 12 lutas, 11 realizadas. Quem promove a 12ª quando a fonte
    publicar o desfecho é ``promotion.promote_event_bouts``, que roda antes deste escritor; aqui
    ela nem é consultada.
    """
    evento = _seed_evento(db_session)
    _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID], status=BoutStatus.SCHEDULED)
    antes = _contagens(db_session)
    buscador = _Buscador()

    report = sync_event_granular(db_session, evento.id, _oficial(), buscador)

    assert report.bouts_filled == ()
    assert report.skipped == ()
    assert buscador.chamadas == 0
    assert _contagens(db_session) == antes
    assert incomplete_bouts(db_session, evento.id) == []


# --------------------------------------------------------------------------- #
# O escopo: quais eventos a execução sem argumento toca.
# --------------------------------------------------------------------------- #


def test_escopo_e_o_evento_com_luta_realizada_e_zero_estatistica(db_session: Session) -> None:
    """O escopo default é o defeito **medido**: luta realizada e nenhuma estatística.

    Seis eventos no acervo inteiro, medidos em 2026-10-16. O escopo **não** é "todo evento sem
    round-a-round": isso seria o acervo de trinta anos e é a **migração** da ADR 0007,
    explicitamente fora dela ("a migração dos dados já persistidos está fora do escopo"). O
    evento já ingerido pela Cito e o evento só com luta agendada ficam de fora.
    """
    defasado = _seed_evento(db_session)
    _seed_lutas(db_session, defasado, fight_ids=[_REAL_FIGHT_ID])
    ingerido = _seed_evento(db_session, nome="UFC 282 (vizinho ja ingerido)")
    _seed_lutas(db_session, ingerido, fight_ids=[_REAL_FIGHT_ID])
    sync_event_granular(db_session, ingerido.id, _oficial(), _Buscador())
    agendado = _seed_evento(db_session, nome="UFC 282 (vizinho so agendado)")
    _seed_lutas(db_session, agendado, fight_ids=[_REAL_FIGHT_ID], status=BoutStatus.SCHEDULED)

    escopo = select_events_missing_granular(db_session)

    assert [evento.id for evento in escopo] == [defasado.id]


def test_escopo_ignora_evento_sem_ufc_event_id(db_session: Session) -> None:
    """Sem ``ufc_event_id`` não há como localizar o evento na fonte -- nada a fazer.

    É o estado de dois dos eventos futuros persistidos (810 e 812, medidos): o backfill de
    identificadores nunca passou por eles. Inventar o id seria casar no escuro.
    """
    evento = _seed_evento(db_session)
    evento.ufc_event_id = None
    _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])

    assert select_events_missing_granular(db_session) == []


def test_escopo_pega_evento_parcialmente_preenchido(db_session: Session) -> None:
    """O defeito que o escopo tinha e o gate não tinha: UMA luta vazia entre lutas cheias.

    Encontrado rodando, em dado real, depois da primeira execução: no evento 805 o humano alinhou
    a identidade de um lutador (``Valesca Machado`` é ``Tina Black``, nome de ringue nas duas
    fontes), a luta 8982 foi promovida a ``completed`` e ficou com **zero** estatística num evento
    que já tinha as outras onze preenchidas -- e a execução seguinte reportou "eventos
    processados=0".

    A pergunta velha era *"este **evento** tem nenhum total?"*: existência, no grão do evento. A
    que importa é *"este evento tem alguma **luta** realizada sem nenhum total?"*. É o **quarto**
    portão desta linhagem, e o primeiro que nasceu de uma correção dos três anteriores.

    O vermelho tem de vir de um evento **parcialmente** preenchido: um evento totalmente vazio
    já passava pelo predicado antigo, e usá-lo não distinguiria os dois.
    """
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID, 10212])
    # Enche só a 10214: a outra luta recebe a captura real de granular vazio e fica intacta.
    sync_event_granular(
        db_session,
        evento.id,
        _oficial(),
        _Buscador(
            lambda fight_id: _granular(fight_id) if fight_id == _REAL_FIGHT_ID else _vazio(fight_id)
        ),
    )
    cheia = _cantos(db_session, bout_ids[_REAL_FIGHT_ID])[normalize_name(_RED_NAME)]
    vazia = _cantos(db_session, bout_ids[10212])
    assert cheia.sig_strikes_landed == 35
    assert all(canto.sig_strikes_landed is None for canto in vazia.values())

    assert [alvo.id for alvo in select_events_missing_granular(db_session)] == [evento.id]


def test_escopo_ignora_luta_com_totais_e_sem_round_a_round(db_session: Session) -> None:
    """A população da **migração** fica fora, e é ela que mantém o escopo fechado.

    Medido no acervo em 2026-10-16: **6.911** lutas realizadas têm os totais e **zero** linhas de
    ``bout_fighter_rounds`` -- é o acervo de trinta anos da era Kaggle/Cito. Elas **têm** total,
    então o predicado novo não as alcança, e isso é deliberado: encher o round-a-round delas é a
    migração que a ADR 0007 põe fora do escopo, decisão do humano e não efeito colateral de uma
    correção.

    É esta guarda que distingue o conserto certo do conserto largo. "Evento com alguma luta que o
    gate considera incompleta" pareceria a correção natural e abriria as 6.911 de uma vez.
    """
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])
    sync_event_granular(db_session, evento.id, _oficial(), _Buscador())
    for canto in _cantos(db_session, bout_ids[_REAL_FIGHT_ID]).values():
        for linha in _rounds(db_session, canto.id):
            db_session.delete(linha)
    db_session.flush()
    # O estado da migração: 22 totais presentes, zero round-a-round.
    assert incomplete_bouts(db_session, evento.id)  # o GATE a vê, e é o certo

    assert select_events_missing_granular(db_session) == []  # o ESCOPO não, e é o certo


def test_escopo_ignora_evento_anterior_a_janela_da_fonte(db_session: Session) -> None:
    """A janela de 2010-03-21 vale aqui como em todo o M7 (RF-03), e é limitação de fonte.

    Antes dela as três linhagens trazem o mesmo canto fabricado (ADR 0006) e a concordância do
    granular nunca foi medida linha a linha (consequência declarada da ADR 0007). A constante é
    importada, nunca redeclarada.
    """
    evento = _seed_evento(db_session, event_date=OFFICIAL_WINDOW_START - timedelta(days=1))
    _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])

    assert select_events_missing_granular(db_session) == []


# --------------------------------------------------------------------------- #
# A execução ponta a ponta: pelo cliente HTTP real, sobre captura verbatim.
# --------------------------------------------------------------------------- #


class _Transporte:
    """``httpx.MockTransport`` que serve as capturas e **conta** requisições por endpoint.

    Exercita o caminho HTTP de verdade (cliente -> cache -> DTO), em vez de desviá-lo: é como o
    pacote inteiro testa a fonte oficial, porque não há quota a economizar com um modo fixture.
    """

    def __init__(self) -> None:
        self.eventos = 0
        self.lutas = 0

    def _handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/v3/event/live/{_EVENT_ID}.json":
            self.eventos += 1
            return httpx.Response(200, json=_raw(f"event_live_{_EVENT_ID}.json"))
        prefixo, _, sufixo = request.url.path.rpartition("/")
        assert prefixo == "/api/v3/fight/live"
        self.lutas += 1
        return httpx.Response(200, json=_granular_payload(int(sufixo.removesuffix(".json"))))

    @property
    def client(self) -> UfcOfficialClient:
        return UfcOfficialClient(
            base_url="https://d29dxerjsp82wz.cloudfront.net",
            transport=httpx.MockTransport(self._handler),
        )

    @property
    def requisicoes(self) -> int:
        return self.eventos + self.lutas


def test_execucao_escreve_o_granular_do_evento_defasado(
    db_session: Session, tmp_path: Path
) -> None:
    """A execução sem argumento acha o evento defasado, baixa o card e enche o granular dele.

    Uma requisição de evento mais uma por luta, **todas gratuitas**: a fonte oficial não tem
    quota e este caminho não importa nada de ``ingestion.cito``.
    """
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID, 10212])
    transporte = _Transporte()

    summary = run_granular_sync(
        db_session, cache=OfficialEventCache(tmp_path), client=transporte.client
    )

    assert summary.events_processed == 1
    assert summary.events_skipped == 0
    assert summary.rounds_inserted == 2 * 2 * _REAL_ROUNDS
    assert summary.totals_filled == 2 * 2 * 22
    assert summary.fights_consulted == 2
    assert summary.skipped == ()
    assert (transporte.eventos, transporte.lutas) == (1, 2)
    till = _cantos(db_session, bout_ids[_REAL_FIGHT_ID])[normalize_name(_RED_NAME)]
    assert till.sig_strikes_landed == 35
    assert [linha.round for linha in _rounds(db_session, till.id)] == [1, 2, 3]


def test_execucao_repetida_nao_escreve_nem_busca(db_session: Session, tmp_path: Path) -> None:
    """Rerun é no-op: zero escrita, zero requisição -- nem a de evento.

    O gate de completude dispensa a busca de luta; o cache de evento (com o predicado de
    durabilidade desta SPEC) dispensa a de evento, porque o payload é ``Final``.
    """
    evento = _seed_evento(db_session)
    _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])
    cache = OfficialEventCache(tmp_path)
    run_granular_sync(db_session, cache=cache, client=_Transporte().client)
    antes = _contagens(db_session)
    transporte = _Transporte()

    summary = run_granular_sync(db_session, cache=cache, client=transporte.client)

    assert summary.events_processed == 0  # o escopo nem enxerga o evento já completo
    assert summary.rounds_inserted == 0
    assert summary.totals_filled == 0
    assert transporte.requisicoes == 0
    assert _contagens(db_session) == antes


def test_execucao_restrita_a_um_evento_ignora_o_escopo(db_session: Session, tmp_path: Path) -> None:
    """``event_ids`` é intenção humana explícita: processa o indicado, e só ele."""
    alvo = _seed_evento(db_session)
    _seed_lutas(db_session, alvo, fight_ids=[_REAL_FIGHT_ID])
    outro = _seed_evento(db_session, nome="UFC 282 (vizinho fora do pedido)")
    outro_bouts = _seed_lutas(db_session, outro, fight_ids=[_REAL_FIGHT_ID])
    transporte = _Transporte()

    summary = run_granular_sync(
        db_session,
        cache=OfficialEventCache(tmp_path),
        client=transporte.client,
        event_ids=[alvo.id],
    )

    assert summary.events_processed == 1
    assert [report.event_id for report in summary.reports] == [alvo.id]
    intocado = _cantos(db_session, outro_bouts[_REAL_FIGHT_ID])[normalize_name(_RED_NAME)]
    assert intocado.sig_strikes_landed is None


def test_execucao_restrita_pula_evento_fora_da_janela(db_session: Session, tmp_path: Path) -> None:
    """Nem por pedido explícito a janela é furada: o evento é pulado, contado e nomeado no log.

    A constante é **limitação de fonte medida** (ADR 0006), nunca parâmetro de tuning -- não
    vira flag nem argumento. Pular e contar é o que o pacote já faz com lutador sem identificador
    em ``anthropometry``; abortar o lote inteiro puniria os eventos que estão dentro.
    """
    antigo = _seed_evento(db_session, event_date=OFFICIAL_WINDOW_START - timedelta(days=1))
    _seed_lutas(db_session, antigo, fight_ids=[_REAL_FIGHT_ID])
    transporte = _Transporte()

    summary = run_granular_sync(
        db_session,
        cache=OfficialEventCache(tmp_path),
        client=transporte.client,
        event_ids=[antigo.id],
    )

    assert summary.events_processed == 0
    assert summary.events_skipped == 1
    assert transporte.requisicoes == 0


# --------------------------------------------------------------------------- #
# Guardas: o contrato entre a lista de campos e as duas tabelas, e o custo zero.
# --------------------------------------------------------------------------- #


def test_os_22_campos_medidos_sao_colunas_das_duas_tabelas() -> None:
    """``MEASURED_FIELDS`` é a lista que o escritor desempacota -- se um nome sair, a escrita cai.

    O acoplamento com ``granular_measurement`` é deliberado (o escritor grava exatamente os
    campos que a medição da ADR 0007 validou em 100%), e esta guarda é o que o torna seguro:
    um campo renomeado no model sem renomear aqui estouraria em tempo de execução, não de teste.
    """
    assert len(MEASURED_FIELDS) == 22
    for modelo in (BoutFighter, BoutFighterRound):
        colunas = {coluna.key for coluna in modelo.__table__.columns}
        assert set(MEASURED_FIELDS) <= colunas, modelo.__tablename__


def test_o_escritor_nao_depende_da_cito() -> None:
    """Zero quota é propriedade **estrutural**: o módulo não importa nada de ``ingestion.cito``.

    O ``granular_measurement`` já registrava a propriedade em prosa; aqui ela fica executável.
    Um import da Cito traria consigo ``CallBudget`` e o gate humano, e o caminho da autoridade
    deixaria de ser gratuito sem ninguém notar.

    A asserção é sobre os **imports**, lidos da árvore sintática, e não sobre o texto do arquivo:
    o docstring do módulo cita a Cito de propósito (é dela que o caminho se distingue), e uma
    busca por substring confundiria a citação com a dependência.
    """
    arvore = ast.parse(inspect.getsource(granular_sync))
    importados = {
        nome.name for no in ast.walk(arvore) if isinstance(no, ast.Import) for nome in no.names
    } | {no.module for no in ast.walk(arvore) if isinstance(no, ast.ImportFrom) and no.module}

    assert importados, "nenhum import encontrado -- a guarda estaria vazia"
    assert not [modulo for modulo in importados if modulo.startswith("ingestion.cito")]


def test_nome_divergente_recebe_o_granular_pelo_identificador(db_session: Session) -> None:
    """Casos reais de 2026-12-10: 9142 ``Matthieu Duclos`` x ``Letho-Duclos`` (830) e 9024
    ``Joseph`` x ``Joe Kropschot`` (810) foram promovidos pelo casamento por identificador, mas
    o granular casava só por nome e os deixava sem estatística. Agora usa o mesmo casamento."""
    evento = _seed_evento(db_session)
    bout_ids = _seed_lutas(db_session, evento, fight_ids=[_REAL_FIGHT_ID])
    for nome, ufc_id in ((_RED_NAME, _RED_FIGHTER_ID), (_BLUE_NAME, _BLUE_FIGHTER_ID)):
        lutador = db_session.scalars(
            select(Fighter).where(Fighter.name_normalized == normalize_name(nome))
        ).one()
        lutador.ufc_fighter_id = str(ufc_id)
    till = db_session.scalars(
        select(Fighter).where(Fighter.name_normalized == normalize_name(_RED_NAME))
    ).one()
    till.name = "Darren Till Grafia Antiga"
    till.name_normalized = normalize_name(till.name)
    db_session.flush()

    report = sync_event_granular(db_session, evento.id, _oficial(), _Buscador())

    assert report.bouts_filled == (bout_ids[_REAL_FIGHT_ID],)
    assert report.skipped == ()
    cantos = _cantos(db_session, bout_ids[_REAL_FIGHT_ID])
    assert cantos[normalize_name("Darren Till Grafia Antiga")].sig_strikes_landed == 35
