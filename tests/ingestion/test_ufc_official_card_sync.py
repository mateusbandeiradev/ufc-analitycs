"""Inserção das lutas que faltam no card, a partir da fonte oficial (correção da SPEC 012).

Segundo defeito que o humano relatou usando a feature: o botão "só traz o card principal". A
promoção (``ingestion.ufc_official.promotion``) **só promove linhas que existem; nunca insere** --
e o banco estava parcial. Medido em 2026-10-15: o evento 806 tem 7 linhas e o card oficial tem
14; o 807 tem 7 e o card tem 12; o UFC 335 (evento 813) está persistido **sem nenhuma luta** e o
payload oficial tem 6.

A ordem dos dois consertos é load-bearing e é a razão de eles serem um conserto só: o payload em
cache do evento 1344 tinha **1** luta em 2026-09-01 e o card real tem 12. Inserir antes de
consertar o cache inseriria o retrato velho (ver
``test_ufc_official_cache_durabilidade.py``).

Nada de desfecho fabricado
--------------------------
A inserção escreve a luta **agendada**, com ``method``/``round``/``ending_time_seconds``/
``winner_id`` nulos, e quem grava o desfecho é a promoção -- que roda logo depois, sobre o mesmo
payload, dentro da mesma transação. Um escritor só para o desfecho é o que impede que a criação
invente o rótulo que o preditivo treina (mesma invariante de
``ingestion.cito.sync_scheduled.upsert_scheduled_bout``).

O payload é sempre captura verbatim de ``fixtures/ufc_official/``.
"""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutStatus, Corner
from apps.bouts.models import Bout, BoutFighter
from apps.events.models import Event
from apps.fighters.models import Fighter
from ingestion.normalize import normalize_name
from ingestion.ufc_official.card_sync import SOURCE, CardSkipReason, insert_missing_bouts
from ingestion.ufc_official.dto import UfcOfficialEvent, parse_event

_FIXTURES = Path(__file__).parent / "fixtures" / "ufc_official"

# UFC 331, ``Upcoming``: 13 lutas, nenhuma com desfecho. É o formato dos eventos-alvo.
_UPCOMING_EVENT_ID = 1335
_UPCOMING_FIGHTS = 13
# UFC 282, ``Final``: 12 lutas, com empate real e vencedor no canto azul.
_FINAL_EVENT_ID = 1124
_FINAL_FIGHTS = 12

# ``source`` das linhas pré-existentes: a linhagem real dos eventos defasados é a Cito, e é
# sobre ela que a asserção "a inserção não reescreve o ``source`` de quem já existia" morde.
_SOURCE_PREEXISTENTE = "cito"


def _raw(event_id: int) -> dict[str, object]:
    """Lê uma captura verbatim, exatamente como o CDN a devolveu."""
    conteudo = (_FIXTURES / f"event_live_{event_id}.json").read_text(encoding="utf-8")
    return json.loads(conteudo)  # type: ignore[no-any-return]


def _oficial(event_id: int) -> UfcOfficialEvent:
    """O evento da captura crua, validado pelo DTO da borda."""
    return parse_event(_raw(event_id), event_id=event_id)


def _nome(fighter_name: object) -> str:
    """O nome de exibição de um canto da fonte (``FirstName`` + ``LastName``)."""
    assert hasattr(fighter_name, "first_name")
    return f"{fighter_name.first_name} {fighter_name.last_name}".strip()  # type: ignore[attr-defined]


def _semeia_evento(session: Session, official: UfcOfficialEvent) -> Event:
    """Persiste o evento com o ``ufc_event_id`` já carimbado, e **nenhuma** luta."""
    evento = Event(
        name=official.name,
        date=official.local_date,
        location=None,
        source=_SOURCE_PREEXISTENTE,
        ufc_event_id=str(official.event_id),
    )
    session.add(evento)
    session.flush()
    return evento


def _semeia_lutas(
    session: Session,
    evento: Event,
    official: UfcOfficialEvent,
    *,
    quantas: int,
    cantos: int = 2,
) -> list[int]:
    """Persiste as ``quantas`` primeiras lutas do card oficial; devolve os ``bout_id``.

    Os nomes e os cantos são os **reais** da captura: é por eles que a inserção tem de
    reconhecer a luta como já persistida em vez de duplicá-la.
    """
    bout_ids: list[int] = []
    for fight in official.fight_card[:quantas]:
        luta = Bout(
            event_id=evento.id,
            status=BoutStatus.SCHEDULED,
            source=_SOURCE_PREEXISTENTE,
            bout_order=1000 + len(bout_ids) + 1,
            card_section="Main Card",
        )
        session.add(luta)
        session.flush()
        bout_ids.append(luta.id)
        for canto in fight.fighters[:cantos]:
            lutador = _get_or_create_fighter(
                session, _nome(canto.name), date_of_birth=canto.date_of_birth
            )
            session.add(
                BoutFighter(
                    bout_id=luta.id,
                    fighter_id=lutador.id,
                    corner=canto.corner,
                    source=_SOURCE_PREEXISTENTE,
                )
            )
    session.flush()
    return bout_ids


def _get_or_create_fighter(
    session: Session, nome: str, *, date_of_birth: date | None = None
) -> Fighter:
    """Lutador persistido de ``source="cito"``, como os eventos defasados o têm."""
    normalizado = normalize_name(nome)
    existente = session.scalars(
        select(Fighter).where(Fighter.name_normalized == normalizado)
    ).first()
    if existente is not None:
        return existente
    lutador = Fighter(
        name=nome,
        name_normalized=normalizado,
        nickname=None,
        date_of_birth=date_of_birth,
        wins=0,
        losses=0,
        draws=0,
        source=_SOURCE_PREEXISTENTE,
    )
    session.add(lutador)
    session.flush()
    return lutador


def _lutas_do_evento(session: Session, event_id: int) -> list[Bout]:
    """As lutas do evento, na ordem do card do selector (``bout_order`` nulos por último)."""
    session.flush()
    session.expire_all()
    statement = (
        select(Bout)
        .where(Bout.event_id == event_id)
        .order_by(Bout.bout_order.asc().nulls_last(), Bout.id.asc())
    )
    return list(session.scalars(statement))


def _pares_persistidos(session: Session, event_id: int) -> set[frozenset[str]]:
    """Os pares de nomes normalizados das lutas do evento -- a chave natural, por nome."""
    session.flush()
    session.expire_all()
    rows = session.execute(
        select(Bout.id, Fighter.name_normalized)
        .join(BoutFighter, BoutFighter.bout_id == Bout.id)
        .join(Fighter, Fighter.id == BoutFighter.fighter_id)
        .where(Bout.event_id == event_id)
    ).all()
    por_luta: dict[int, set[str]] = {}
    for bout_id, nome in rows:
        por_luta.setdefault(bout_id, set()).add(nome)
    return {frozenset(nomes) for nomes in por_luta.values()}


def _pares_da_fonte(official: UfcOfficialEvent) -> set[frozenset[str]]:
    """Os pares de nomes normalizados do card oficial."""
    return {
        frozenset(normalize_name(_nome(canto.name)) for canto in fight.fighters)
        for fight in official.fight_card
    }


# --------------------------------------------------------------------------- #
# A inserção: o card persistido passa a ser o card da fonte
# --------------------------------------------------------------------------- #


def test_insere_as_lutas_que_faltam_no_card(db_session: Session) -> None:
    """O conserto do defeito relatado: 3 lutas persistidas, 13 no card, 10 inseridas.

    Reproduz o estado medido dos eventos-alvo (806: 7 de 14; 807: 7 de 12): o card persistido
    tinha só uma parte, e a promoção nunca inseria -- "o botão só traz o card principal".
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    _semeia_lutas(db_session, evento, official, quantas=3)

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert len(relatorio.inserted) == _UPCOMING_FIGHTS - 3
    assert relatorio.skipped == ()
    assert len(_lutas_do_evento(db_session, evento.id)) == _UPCOMING_FIGHTS
    assert _pares_persistidos(db_session, evento.id) == _pares_da_fonte(official)


def test_insere_o_card_inteiro_em_evento_persistido_sem_nenhuma_luta(db_session: Session) -> None:
    """O caso do UFC 335 (evento 813): persistido, com ``ufc_event_id``, e **zero** lutas."""
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert len(relatorio.inserted) == _UPCOMING_FIGHTS
    assert len(_lutas_do_evento(db_session, evento.id)) == _UPCOMING_FIGHTS


def test_luta_inserida_nasce_agendada_e_sem_desfecho_nenhum(db_session: Session) -> None:
    """Nada de desfecho fabricado: a inserção cria a luta, a promoção grava o resultado.

    Vale **inclusive** quando a fonte já publicou o desfecho (captura ``Final``): um escritor só
    para o desfecho é o que impede que a criação invente o rótulo que o preditivo treina. Mesma
    invariante de ``sync_scheduled.upsert_scheduled_bout``.
    """
    official = _oficial(_FINAL_EVENT_ID)
    evento = _semeia_evento(db_session, official)

    insert_missing_bouts(db_session, evento.id, official)

    for luta in _lutas_do_evento(db_session, evento.id):
        assert luta.status is BoutStatus.SCHEDULED
        assert luta.method is None
        assert luta.round is None
        assert luta.ending_time_seconds is None
        assert luta.winner_id is None


def test_luta_inserida_carrega_o_source_da_fonte_oficial(db_session: Session) -> None:
    """``source`` é a origem da LINHA: a linha que a ingestão oficial criou é dela.

    Nunca valor composto (``"cito+ufc"`` é proibido -- ``source`` é comparado por igualdade por
    consumidores reais), e o ``source`` das linhas que já existiam **não** muda.
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    pre_existentes = set(_semeia_lutas(db_session, evento, official, quantas=2))

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    for luta in _lutas_do_evento(db_session, evento.id):
        esperado = _SOURCE_PREEXISTENTE if luta.id in pre_existentes else SOURCE
        assert luta.source == esperado
    cantos_novos = db_session.scalars(
        select(BoutFighter).where(BoutFighter.bout_id.in_(relatorio.inserted))
    ).all()
    assert {canto.source for canto in cantos_novos} == {SOURCE}


def test_luta_inserida_tem_exatamente_um_red_e_um_blue_da_fonte(db_session: Session) -> None:
    """O canto vem do campo ``Corner`` da **fonte oficial**, que é a autoridade dele (ADR 0007).

    Diferente da Cito, em que ``corner`` é o desfecho renomeado (99,7% de vitórias do vermelho) e
    vazaria o rótulo que o modelo prevê. Aqui o canto é dado de primeira classe do payload, e é
    por isso que ``ingestion.ufc_official.corner`` o usa para **corrigir** o canto persistido.
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    por_luta: dict[int, dict[Corner, str]] = {}
    rows = db_session.execute(
        select(BoutFighter.bout_id, BoutFighter.corner, Fighter.name_normalized)
        .join(Fighter, Fighter.id == BoutFighter.fighter_id)
        .where(BoutFighter.bout_id.in_(relatorio.inserted))
    ).all()
    for bout_id, corner, nome in rows:
        por_luta.setdefault(bout_id, {})[corner] = nome
    assert len(por_luta) == _UPCOMING_FIGHTS
    for cantos in por_luta.values():
        assert set(cantos) == {Corner.RED, Corner.BLUE}

    esperado = {
        frozenset({(canto.corner, normalize_name(_nome(canto.name))) for canto in fight.fighters})
        for fight in official.fight_card
    }
    obtido = {frozenset(cantos.items()) for cantos in por_luta.values()}
    assert obtido == esperado


# --------------------------------------------------------------------------- #
# Idempotência: clicar duas vezes não duplica
# --------------------------------------------------------------------------- #


def test_segunda_execucao_nao_insere_nada(db_session: Session) -> None:
    """Clicar duas vezes não duplica luta: a chave natural é evento + par de lutadores.

    Idempotência por **estado**, como todo o resto da ingestão -- não há flag "já inserido".
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    _semeia_lutas(db_session, evento, official, quantas=4)

    primeira = insert_missing_bouts(db_session, evento.id, official)
    lutas_depois = len(_lutas_do_evento(db_session, evento.id))
    lutadores_depois = db_session.scalar(select(func.count()).select_from(Fighter))

    segunda = insert_missing_bouts(db_session, evento.id, official)

    assert len(primeira.inserted) == _UPCOMING_FIGHTS - 4
    assert segunda.inserted == ()
    assert segunda.fighters_created == 0
    assert len(_lutas_do_evento(db_session, evento.id)) == lutas_depois
    assert db_session.scalar(select(func.count()).select_from(Fighter)) == lutadores_depois


def test_card_ja_completo_nao_insere_nem_cria_lutador(db_session: Session) -> None:
    """Card já completo: zero inserções, zero lutadores criados -- segundo clique custa nada."""
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    _semeia_lutas(db_session, evento, official, quantas=_UPCOMING_FIGHTS)
    lutadores_antes = db_session.scalar(select(func.count()).select_from(Fighter))

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert relatorio.inserted == ()
    assert relatorio.fighters_created == 0
    assert db_session.scalar(select(func.count()).select_from(Fighter)) == lutadores_antes


def test_insercao_so_toca_o_evento_pedido(db_session: Session) -> None:
    """Dois eventos com o mesmo par de lutadores: a chave natural inclui o evento."""
    official = _oficial(_UPCOMING_EVENT_ID)
    alvo = _semeia_evento(db_session, official)
    vizinho = Event(
        name="Outro evento",
        date=official.local_date,
        location=None,
        source=_SOURCE_PREEXISTENTE,
    )
    db_session.add(vizinho)
    db_session.flush()
    _semeia_lutas(db_session, vizinho, official, quantas=_UPCOMING_FIGHTS)

    relatorio = insert_missing_bouts(db_session, alvo.id, official)

    assert len(relatorio.inserted) == _UPCOMING_FIGHTS
    assert len(_lutas_do_evento(db_session, vizinho.id)) == _UPCOMING_FIGHTS


# --------------------------------------------------------------------------- #
# Entity resolution: o estreante e o já persistido
# --------------------------------------------------------------------------- #


def test_lutador_ja_persistido_e_reusado_nunca_duplicado(db_session: Session) -> None:
    """O lutador do acervo é reconciliado pelo nome normalizado -- nenhum "Volkanovski" duplo."""
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    primeiro = official.fight_card[0]
    existentes = {
        normalize_name(_nome(canto.name)): _get_or_create_fighter(db_session, _nome(canto.name)).id
        for canto in primeiro.fighters
    }

    insert_missing_bouts(db_session, evento.id, official)

    for normalizado, fighter_id in existentes.items():
        ids = db_session.scalars(
            select(Fighter.id).where(Fighter.name_normalized == normalizado)
        ).all()
        assert list(ids) == [fighter_id]


def test_estreante_e_criado_com_identidade_da_fonte(db_session: Session) -> None:
    """Luta nova exige os dois cantos, e o estreante ainda não está no acervo: é criado.

    A identidade vem da fonte: nome, apelido, data de nascimento e os dois identificadores
    externos. O cartel nasce ``0/0/0`` porque a fonte **não publica** cartel -- zero é o valor
    honesto para quem estreia, e o cartel é snapshot recalculável (CLAUDE.md). Altura, alcance,
    peso e base **não** são escritos aqui: a antropometria tem dono
    (``ingestion.ufc_official.anthropometry``), que converte a unidade e compara com tolerância.
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    canto = official.fight_card[0].fighters[0]

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert relatorio.fighters_created == _UPCOMING_FIGHTS * 2
    criado = db_session.scalars(
        select(Fighter).where(Fighter.name_normalized == normalize_name(_nome(canto.name)))
    ).one()
    assert criado.name == _nome(canto.name)
    assert criado.ufc_fighter_id == str(canto.fighter_id)
    assert criado.date_of_birth == canto.date_of_birth
    assert criado.source == SOURCE
    assert (criado.wins, criado.losses, criado.draws) == (0, 0, 0)


def test_lutador_casa_pelo_identificador_externo_antes_do_nome(db_session: Session) -> None:
    """``ufc_fighter_id`` é a chave **preferencial** (RF-07 do M7), acima do nome.

    É o que resolve o homônimo e o que impede duplicar alguém cuja grafia persistida divergiu.
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    canto = official.fight_card[0].fighters[0]
    persistido = Fighter(
        name="Grafia Totalmente Diferente",
        name_normalized=normalize_name("Grafia Totalmente Diferente"),
        nickname=None,
        date_of_birth=None,
        wins=3,
        losses=1,
        draws=0,
        ufc_fighter_id=str(canto.fighter_id),
        source=_SOURCE_PREEXISTENTE,
    )
    db_session.add(persistido)
    db_session.flush()

    insert_missing_bouts(db_session, evento.id, official)

    cantos = db_session.scalars(
        select(BoutFighter).where(BoutFighter.fighter_id == persistido.id)
    ).all()
    assert len(cantos) == 1
    db_session.expire_all()
    relido = db_session.get(Fighter, persistido.id)
    assert relido is not None
    # Reusado sem ser tocado: o nome e o cartel da linha são de quem a criou.
    assert relido.name == "Grafia Totalmente Diferente"
    assert relido.wins == 3


def test_ambiguidade_de_lutador_pula_a_luta_e_nunca_escolhe(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """Homônimo sem desempate pula **a luta dele** e entra no relatório -- nunca duplica.

    Zero quota no desempate: a fonte oficial não cobra, mas o perfil por lutador é uma chamada
    por lutador e o desempate aqui é decisão humana, não palpite. As outras 12 lutas entram.
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    canto = official.fight_card[0].fighters[0]
    nome = _nome(canto.name)
    # Dois homônimos sem DOB: ``match_fighter_id`` levanta em vez de escolher.
    _get_or_create_fighter(db_session, nome)
    gemeo = Fighter(
        name=nome,
        name_normalized=normalize_name(nome),
        nickname=None,
        date_of_birth=None,
        wins=0,
        losses=0,
        draws=0,
        source=_SOURCE_PREEXISTENTE,
    )
    db_session.add(gemeo)
    db_session.flush()

    with caplog.at_level(logging.WARNING, logger="ingestion.ufc_official.card_sync"):
        relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert len(relatorio.inserted) == _UPCOMING_FIGHTS - 1
    assert [motivo for _id, motivo in relatorio.skipped] == [CardSkipReason.AMBIGUOUS_FIGHTER]
    assert nome in caplog.text


# --------------------------------------------------------------------------- #
# Recusas: nunca persistir meia luta
# --------------------------------------------------------------------------- #


def test_luta_persistida_com_um_canto_so_e_pulada_sem_duplicar(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """Meia luta persistida não se completa às cegas, e não ganha uma segunda linha.

    O par de nomes da fonte tem dois elementos e o da luta meia tem **um**, então a primeira
    guarda não a vê. Quem a pega é a guarda de colisão de canto: o único lutador persistido está
    no card, logo a luta entra em ``NEEDS_REVIEW``. Sem isso, a inserção criaria uma **segunda**
    luta para o mesmo par e a chave natural de ``bouts`` passaria a ter dois donos.

    No acervo real não há nenhuma hoje (medido: 8.939 lutas, todas com exatamente dois cantos),
    então a guarda é defensiva. A guarda irmã de ``sync_scheduled.reject_half_card``, que era
    inalcançável quando este teste nasceu, foi consertada depois (ver
    ``project/implementations/012-m10-half-persisted.md``).
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    _semeia_lutas(db_session, evento, official, quantas=1, cantos=1)

    with caplog.at_level(logging.WARNING, logger="ingestion.ufc_official.card_sync"):
        relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert len(relatorio.inserted) == _UPCOMING_FIGHTS - 1
    assert [motivo for _id, motivo in relatorio.skipped] == [CardSkipReason.NEEDS_REVIEW]
    assert len(_lutas_do_evento(db_session, evento.id)) == _UPCOMING_FIGHTS


def test_luta_cujos_dois_cantos_resolvem_ao_mesmo_lutador_e_pulada(db_session: Session) -> None:
    """Os dois cantos no mesmo ``fighter_id`` é o furo não óbvio: a luta nasceria com um canto.

    ``uq_bout_fighter`` é ``(bout_id, fighter_id)``, então a segunda linha não entraria -- e a
    luta ficaria meia, em silêncio. A decisão precede a escrita.
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    bruto = deepcopy(_raw(_UPCOMING_EVENT_ID))
    detail = bruto["LiveEventDetail"]
    assert isinstance(detail, dict)
    card = detail["FightCard"]
    assert isinstance(card, list)
    primeira = card[0]
    assert isinstance(primeira, dict)
    cantos = primeira["Fighters"]
    assert isinstance(cantos, list)
    azul = cantos[1]
    vermelho = cantos[0]
    assert isinstance(azul, dict)
    assert isinstance(vermelho, dict)
    azul["Name"] = deepcopy(vermelho["Name"])
    azul["FighterId"] = vermelho["FighterId"]
    mutado = parse_event(bruto, event_id=_UPCOMING_EVENT_ID)

    relatorio = insert_missing_bouts(db_session, evento.id, mutado)

    assert len(relatorio.inserted) == _UPCOMING_FIGHTS - 1
    assert [motivo for _id, motivo in relatorio.skipped] == [CardSkipReason.REPEATED_FIGHTER]


# --------------------------------------------------------------------------- #
# Contexto de card: ausência, nunca posição fabricada
# --------------------------------------------------------------------------- #


def test_luta_inserida_nao_fabrica_posicao_nem_secao_de_card(db_session: Session) -> None:
    """``bout_order``, ``card_section`` e ``weight_class`` ficam **nulos**. Medição, não gosto.

    ``bout_order`` persistido é a fórmula da **Cito** (``1000 x seção + posição``). O equivalente
    derivado da fonte oficial (``CardSegment`` -> índice, posição = ordem de ``FightOrder`` dentro
    do segmento) coincide com o valor persistido em apenas **992 de 1.224** lutas (81%) de 106
    eventos medidos em 2026-10-15 -- as duas fontes discordam de fronteira de segmento e de
    posição. Inserir o derivado misturaria duas escalas dentro do **mesmo** evento, onde a única
    semântica da coluna é a ordem relativa ali, e poderia duplicar um valor.

    Ausência é o estado correto e já tem comportamento definido no único leitor
    (``list_event_bouts`` ordena com ``nulls_last``): a luta inserida aparece no fim do card em
    vez de reivindicar uma posição sobre a qual as fontes divergem. É a mesma tese do porteiro de
    ``fill_bout_context`` -- que é, aliás, quem **tem o dono** dessas colunas e as preenche
    depois, onde estão nulas.

    E isso responde de uma vez o ``CardSegment: None`` (medido: 649 de 8.971 lutas, 152 eventos
    com ao menos uma, 4 eventos com todas): como nada é derivado do segmento, não há ramo a
    escrever para a ausência dele.
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    for bout_id in relatorio.inserted:
        luta = db_session.get(Bout, bout_id)
        assert luta is not None
        assert luta.bout_order is None
        assert luta.card_section is None
        assert luta.weight_class is None


def test_insercao_segue_a_ordem_do_card_para_o_desempate_por_id(db_session: Session) -> None:
    """As lutas entram na ordem de ``FightOrder``, então o desempate por ``id`` dá o card real.

    ``list_event_bouts`` ordena por ``(bout_order nulls_last, id)``. Com ``bout_order`` nulo, é o
    ``id`` que decide -- e inserir na ordem da fonte faz dele a ordem do card, de graça, sem
    fabricar escala nenhuma. ``FightOrder`` é 1..N contíguo e sem repetição em **800 de 800**
    eventos do UFC medidos no cache, com 1 = luta principal.
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)

    insert_missing_bouts(db_session, evento.id, official)

    da_fonte = [
        frozenset(normalize_name(_nome(canto.name)) for canto in fight.fighters)
        for fight in sorted(official.fight_card, key=lambda f: f.fight_order)
    ]
    persistidas: list[frozenset[str]] = []
    for luta in _lutas_do_evento(db_session, evento.id):
        nomes = db_session.scalars(
            select(Fighter.name_normalized)
            .join(BoutFighter, BoutFighter.fighter_id == Fighter.id)
            .where(BoutFighter.bout_id == luta.id)
        ).all()
        persistidas.append(frozenset(nomes))
    assert persistidas == da_fonte


def test_grafia_divergente_no_acervo_nao_duplica_a_luta(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """A guarda que protege o acervo: par de nomes diferente **não** prova que a luta falta.

    Caso real, medido em 2026-10-15 no evento 802: o card oficial traz ``'Michael Page'`` e o
    banco tem a luta persistida com ``'Michael Venom Page'``. Pior, o acervo tem **as duas**
    linhas de lutador -- só uma com ``ufc_fighter_id`` --, então a resolução casa com a linha
    **que não está na luta persistida**, e o par de ``fighter_id`` também divergiria. Sem esta
    guarda, a inserção criaria uma luta duplicada para o mesmo confronto.

    Os outros dois casos medidos têm a mesma forma: ``'Jose Delgado'`` persistido como
    ``'Jose Miguel Delgado'`` (evento 803) e ``'Lone’er Kavanagh'`` com apóstrofo curvo, que
    ``normalize_name`` apaga enquanto preserva o ASCII da fonte (evento 809).
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    fight = official.fight_card[0]
    vermelho, azul = fight.fighters
    # A luta persistida usa uma grafia divergente no canto vermelho...
    divergente = _get_or_create_fighter(db_session, f"{_nome(vermelho.name)} Apelidado")
    outro = _get_or_create_fighter(db_session, _nome(azul.name), date_of_birth=azul.date_of_birth)
    luta = Bout(event_id=evento.id, status=BoutStatus.SCHEDULED, source=_SOURCE_PREEXISTENTE)
    db_session.add(luta)
    db_session.flush()
    for fighter_id, corner in ((divergente.id, Corner.RED), (outro.id, Corner.BLUE)):
        db_session.add(
            BoutFighter(
                bout_id=luta.id,
                fighter_id=fighter_id,
                corner=corner,
                source=_SOURCE_PREEXISTENTE,
            )
        )
    db_session.flush()
    # ...e o acervo também tem a grafia da fonte, em outra linha, com o identificador externo.
    db_session.add(
        Fighter(
            name=_nome(vermelho.name),
            name_normalized=normalize_name(_nome(vermelho.name)),
            nickname=None,
            date_of_birth=vermelho.date_of_birth,
            ufc_fighter_id=str(vermelho.fighter_id),
            wins=0,
            losses=0,
            draws=0,
            source=_SOURCE_PREEXISTENTE,
        )
    )
    db_session.flush()
    lutas_antes = len(_lutas_do_evento(db_session, evento.id))

    with caplog.at_level(logging.WARNING, logger="ingestion.ufc_official.card_sync"):
        relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert (fight.fight_id, CardSkipReason.NEEDS_REVIEW) in relatorio.skipped
    assert len(relatorio.inserted) == _UPCOMING_FIGHTS - 1
    # A luta persistida segue única: nenhuma duplicata para o mesmo confronto.
    assert len(_lutas_do_evento(db_session, evento.id)) == lutas_antes + _UPCOMING_FIGHTS - 1
    assert "needs_review" in caplog.text


def test_lutador_do_acervo_sem_data_de_nascimento_pula_a_luta(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """Persistido sem DOB contra candidato **com** DOB é ambiguidade, por política do projeto.

    ``match_fighter_id`` recusa: o persistido sem data é "indescartável" -- não dá para confirmar
    nem para descartar que é a mesma pessoa --, e escolher duplicaria ou mesclaria em silêncio.
    A fonte oficial publica DOB, o acervo nem sempre (medido: 181 de 2.769 lutadores sem data,
    17 deles nos cantos dos eventos-alvo), então este caminho é real, não hipotético.

    A luta é pulada com aviso e o aviso **diz o que resolve**: preencher ``ufc_fighter_id`` pelo
    backfill gratuito da fonte oficial faz a chave preferencial decidir sem depender da data.
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    canto = official.fight_card[0].fighters[0]
    assert canto.date_of_birth is not None
    _get_or_create_fighter(db_session, _nome(canto.name))  # sem DOB e sem ufc_fighter_id

    with caplog.at_level(logging.WARNING, logger="ingestion.ufc_official.card_sync"):
        relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert [motivo for _id, motivo in relatorio.skipped] == [CardSkipReason.AMBIGUOUS_FIGHTER]
    assert len(relatorio.inserted) == _UPCOMING_FIGHTS - 1
    assert "ufc_fighter_id" in caplog.text


# --------------------------------------------------------------------------- #
# Troca de adversário: a luta antiga vira ``cancelled`` (decisão de 2026-12-10)
# --------------------------------------------------------------------------- #

# ``ufc_fighter_id`` de quem saiu do card: nenhum lutador das capturas o usa.
_ID_DE_QUEM_SAIU = "999999999"


def _semeia_luta_trocada(
    session: Session,
    evento: Event,
    official: UfcOfficialEvent,
    *,
    status: BoutStatus = BoutStatus.SCHEDULED,
    ufc_fighter_id_de_quem_saiu: str | None = _ID_DE_QUEM_SAIU,
) -> Bout:
    """Persiste a 1ª luta do card com o canto azul **trocado** por quem saiu do card.

    É a forma do caso real (evento 808): o card persistido tem ``Horth x Cerminara`` e o
    oficial publica ``Cerminara x Stiller``. Quem fica é o canto vermelho da fonte; quem saiu
    tem ``ufc_fighter_id`` que **não** aparece no card oficial.
    """
    vermelho = official.fight_card[0].fighters[0]
    fica = _get_or_create_fighter(
        session, _nome(vermelho.name), date_of_birth=vermelho.date_of_birth
    )
    saiu = Fighter(
        name="Fulana Que Saiu",
        name_normalized=normalize_name("Fulana Que Saiu"),
        nickname=None,
        date_of_birth=date(1990, 1, 1),
        ufc_fighter_id=ufc_fighter_id_de_quem_saiu,
        wins=0,
        losses=0,
        draws=0,
        source=_SOURCE_PREEXISTENTE,
    )
    session.add(saiu)
    luta = Bout(event_id=evento.id, status=status, source=_SOURCE_PREEXISTENTE)
    session.add(luta)
    session.flush()
    for fighter_id, corner in ((fica.id, Corner.RED), (saiu.id, Corner.BLUE)):
        session.add(
            BoutFighter(
                bout_id=luta.id, fighter_id=fighter_id, corner=corner, source=_SOURCE_PREEXISTENTE
            )
        )
    session.flush()
    return luta


def test_troca_de_adversario_cancela_a_luta_antiga_e_insere_a_real(db_session: Session) -> None:
    """O defeito relatado no evento 808: a luta real era recusada como ``needs_review``.

    O lutador que ficou já estava no card persistido, então a guarda de colisão recusava a luta
    real -- e a promoção, sem linha para promover, deixava a antiga agendada para sempre. Agora
    a antiga vira ``cancelled`` (sem apagar, sem trocar canto) e a real entra no mesmo passo.
    """
    official = _oficial(_FINAL_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    antiga = _semeia_luta_trocada(db_session, evento, official)

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert relatorio.cancelled == (antiga.id,)
    assert relatorio.skipped == ()
    assert len(relatorio.inserted) == _FINAL_FIGHTS
    db_session.refresh(antiga)
    assert antiga.status is BoutStatus.CANCELLED
    # A antiga segue com os dois cantos e o ``source`` de quem a criou.
    assert antiga.source == _SOURCE_PREEXISTENTE
    assert len(antiga.bout_fighters) == 2
    assert _pares_da_fonte(official) <= _pares_persistidos(db_session, evento.id)


def test_troca_de_adversario_e_idempotente(db_session: Session) -> None:
    """O segundo clique não cancela nem insere nada: a luta real já está no card."""
    official = _oficial(_FINAL_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    _semeia_luta_trocada(db_session, evento, official)
    insert_missing_bouts(db_session, evento.id, official)

    segundo = insert_missing_bouts(db_session, evento.id, official)

    assert segundo.cancelled == ()
    assert segundo.inserted == ()
    assert segundo.skipped == ()


def test_quem_saiu_sem_identificador_externo_segue_needs_review(db_session: Session) -> None:
    """Sem ``ufc_fighter_id`` não há prova de que quem saiu está fora do card.

    É o que separa troca de adversário de **grafia divergente**: lá o "outro" lutador da luta
    persistida é a mesma pessoa da fonte escrita de outro jeito, e cancelar apagaria do card
    uma luta que aconteceu. Por nome não dá para distinguir os dois casos; por identificador dá.
    """
    official = _oficial(_FINAL_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    antiga = _semeia_luta_trocada(db_session, evento, official, ufc_fighter_id_de_quem_saiu=None)

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert relatorio.cancelled == ()
    assert (official.fight_card[0].fight_id, CardSkipReason.NEEDS_REVIEW) in relatorio.skipped
    db_session.refresh(antiga)
    assert antiga.status is BoutStatus.SCHEDULED


def test_quem_saiu_mas_esta_em_outra_luta_do_card_segue_needs_review(db_session: Session) -> None:
    """Se o identificador de quem "saiu" está no card oficial, não houve saída: nada é cancelado."""
    official = _oficial(_FINAL_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    em_outra_luta = str(official.fight_card[1].fighters[0].fighter_id)
    antiga = _semeia_luta_trocada(
        db_session, evento, official, ufc_fighter_id_de_quem_saiu=em_outra_luta
    )

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert relatorio.cancelled == ()
    db_session.refresh(antiga)
    assert antiga.status is BoutStatus.SCHEDULED


def test_luta_realizada_nunca_e_cancelada(db_session: Session) -> None:
    """Só luta ``scheduled`` pode ser cancelada: a realizada tem desfecho e é acervo."""
    official = _oficial(_FINAL_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    antiga = _semeia_luta_trocada(db_session, evento, official, status=BoutStatus.COMPLETED)

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert relatorio.cancelled == ()
    assert (official.fight_card[0].fight_id, CardSkipReason.NEEDS_REVIEW) in relatorio.skipped
    db_session.refresh(antiga)
    assert antiga.status is BoutStatus.COMPLETED


# --------------------------------------------------------------------------- #
# Luta riscada ou movida: evento encerrado sem ela no card (2026-12-10)
# --------------------------------------------------------------------------- #
#
# Casos reais: 9071 Petroski x Bekoev (810) e 9065 Nascimento x Sadykhov (812), riscadas; 9025
# Bonfim x Brady (811), movida para o evento de 2027-01-23. Nenhum dos quatro lutadores está no
# card oficial do evento, e o evento já acabou.


def _semeia_luta_fora_do_card(
    session: Session,
    evento: Event,
    *,
    ids: tuple[str | None, str | None] = ("888888881", "888888882"),
    status: BoutStatus = BoutStatus.SCHEDULED,
) -> Bout:
    luta = Bout(event_id=evento.id, status=status, source=_SOURCE_PREEXISTENTE)
    session.add(luta)
    session.flush()
    for indice, (ufc_id, corner) in enumerate(zip(ids, (Corner.RED, Corner.BLUE), strict=True)):
        nome = f"Lutador Riscado {indice}"
        lutador = Fighter(
            name=nome,
            name_normalized=normalize_name(nome),
            nickname=None,
            date_of_birth=date(1990, 1, 1),
            ufc_fighter_id=ufc_id,
            wins=0,
            losses=0,
            draws=0,
            source=_SOURCE_PREEXISTENTE,
        )
        session.add(lutador)
        session.flush()
        session.add(
            BoutFighter(
                bout_id=luta.id, fighter_id=lutador.id, corner=corner, source=_SOURCE_PREEXISTENTE
            )
        )
    session.flush()
    return luta


def test_luta_riscada_de_evento_encerrado_e_cancelada(db_session: Session) -> None:
    official = _oficial(_FINAL_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    riscada = _semeia_luta_fora_do_card(db_session, evento)

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert riscada.id in relatorio.cancelled
    db_session.refresh(riscada)
    assert riscada.status is BoutStatus.CANCELLED


def test_luta_fora_do_card_sem_identificador_nao_e_cancelada(db_session: Session) -> None:
    """Sem id nos dois cantos, pode ser grafia divergente de uma luta do card: não cancela."""
    official = _oficial(_FINAL_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    luta = _semeia_luta_fora_do_card(db_session, evento, ids=("888888881", None))

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert luta.id not in relatorio.cancelled
    db_session.refresh(luta)
    assert luta.status is BoutStatus.SCHEDULED


def test_luta_fora_do_card_de_evento_por_vir_nao_e_cancelada(db_session: Session) -> None:
    """O card de evento ``Upcoming`` ainda muda: ausência ali não é prova de nada."""
    official = _oficial(_UPCOMING_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    luta = _semeia_luta_fora_do_card(db_session, evento)

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert luta.id not in relatorio.cancelled
    db_session.refresh(luta)
    assert luta.status is BoutStatus.SCHEDULED


def test_luta_realizada_fora_do_card_nunca_e_cancelada(db_session: Session) -> None:
    official = _oficial(_FINAL_EVENT_ID)
    evento = _semeia_evento(db_session, official)
    luta = _semeia_luta_fora_do_card(db_session, evento, status=BoutStatus.COMPLETED)

    relatorio = insert_missing_bouts(db_session, evento.id, official)

    assert luta.id not in relatorio.cancelled
