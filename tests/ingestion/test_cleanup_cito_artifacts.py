"""Limpeza dos dois artefatos da ingestão da Cito que a sincronização real expôs (M10).

A execução dos seis eventos realizados (802-807) deixou lutas ``scheduled`` que impedem a
marcação de defasagem de sair -- e a investigação mostrou que a causa é anterior ao conserto:
são dois defeitos da ingestão da Cito, medidos em 2026-10-16 contra o banco de desenvolvimento.

**Luta fantasma.** Luta ``scheduled``, ``source='cito'``, **ausente do card da fonte oficial do
próprio evento**. A prova mais dura está no evento 807: os seis pares de ``fighter_id`` das
lutas 9000-9005 são **os mesmos** das lutas 8993-8998 do evento 806, lá ``completed`` -- a Cito
atribuiu seis lutas de um evento ao Fight Night seguinte.

**Lutador duplicado por desvio de nome de exibição.** Quatro pares ``kaggle`` <-> ``cito`` que o
dedup por nome normalizado não casa, por dois mecanismos: apelido ou nome do meio **infixado**
('Michael **Venom** Page') e **apóstrofo curvo** ('Lone’er' contra "Lone'er"). Ver
``ingestion.entity_resolution.is_display_alias``.

A ordem das duas operações é load-bearing, e os testes a fixam
---------------------------------------------------------------
A mesclagem vem **antes**. É ela que separa fantasma de alias: a luta 8944 (802) está persistida
como 'Michael Venom Page' x 'Nursulton Ruziboev' e o card oficial publica 'Michael Page' x
'Nursulton Ruziboev' -- par ausente do card, exatamente como um fantasma. Enquanto a duplicata
existe, a luta **real** é indistinguível da fantasma; depois da mesclagem, ela casa o card e
sai da lista. Rodar na ordem inversa apagaria luta de verdade.

Autorização é a LISTA, a regra é a GUARDA
-----------------------------------------
Nenhuma das duas operações escreve o que ela própria derivou: o default é medir, e aplicar
recebe os ids que o humano autorizou. A regra então recusa qualquer id que ela não reconheça
como candidato. É a única forma de a divergência entre o medido e o autorizado **parar** a
execução em vez de ser absorvida -- e foi divergência que apareceu de fato (a luta 8982 estava
na lista medida e **não** é fantasma: a fonte oficial publica a lutadora pelo nome de ringue).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutMethod, BoutStatus, Corner
from apps.bouts.models import Bout, BoutFighter, BoutFighterRound
from apps.events.models import Event
from apps.features.models import BoutFeatures, FighterAsOfFeatures
from apps.fighters.models import Fighter
from apps.predictions.models import BoutPrediction
from ingestion import cleanup_cito_artifacts
from ingestion.cleanup_cito_artifacts import (
    CleanupRefusedError,
    delete_ghost_bouts,
    invalidate_asof_cache,
    main,
    merge_alias_duplicates,
    plan_alias_duplicates,
    plan_ghost_bouts,
)
from ingestion.normalize import normalize_name
from ingestion.ufc_official.dto import UfcOfficialEvent, parse_event

_FIXTURES = Path(__file__).parent / "fixtures" / "ufc_official"

# UFC 282, ``Final``: 12 lutas, card fechado. É o formato que a regra exige -- a autoridade do
# que existiu é o card de um evento que **aconteceu**.
#
# Deliberadamente **não** a captura 1335 (UFC 331, ``Upcoming``), e a razão é um achado: ela
# ainda traz 13 lutas, entre elas 'Renato Moicano' x 'Brian Ortega' -- exatamente o fantasma
# real do evento 804, que o card ao vivo (12 lutas) já não tem. O fantasma da Cito é, nesse
# caso, uma luta **cancelada** que ela nunca removeu, e usar o retrato de antes do evento como
# autoridade reproduziria o defeito dentro do teste.
_OFFICIAL_EVENT_ID = 1124
_OFFICIAL_FIGHTS = 12

# O par fantasma dos testes é o do caso mais bem provado: as lutas 9000-9005 do evento 807
# repetem, par a par, as 8993-8998 do evento 806. Nenhum deles está no card do UFC 282.
_GHOST_RED = "Deiveson Figueiredo"
_GHOST_BLUE = "Payton Talbott"

_DOB_A = date(1987, 4, 7)
_DOB_B = date(1991, 5, 17)


def _oficial(event_id: int = _OFFICIAL_EVENT_ID) -> UfcOfficialEvent:
    """O card oficial de uma captura verbatim, validado pelo DTO da borda."""
    conteudo = (_FIXTURES / f"event_live_{event_id}.json").read_text(encoding="utf-8")
    return parse_event(json.loads(conteudo), event_id=event_id)


def _carregador(
    official: UfcOfficialEvent | None,
) -> Callable[[int], UfcOfficialEvent | None]:
    """Carregador injetável que devolve sempre o mesmo card (zero rede, zero quota)."""

    def _load(ufc_event_id: int) -> UfcOfficialEvent | None:
        return official

    return _load


def _fighter(
    session: Session,
    name: str,
    *,
    source: str = "cito",
    dob: date | None = None,
    ufc_fighter_id: str | None = None,
) -> Fighter:
    """Semeia um lutador com a chave de dedup derivada do nome."""
    fighter = Fighter(
        name=name,
        name_normalized=normalize_name(name),
        nickname=None,
        date_of_birth=dob,
        ufc_fighter_id=ufc_fighter_id,
        wins=0,
        losses=0,
        draws=0,
        source=source,
    )
    session.add(fighter)
    session.flush()
    return fighter


def _event(session: Session, *, ufc_event_id: str | None = str(_OFFICIAL_EVENT_ID)) -> Event:
    """Semeia o evento com o ``ufc_event_id`` que resolve o card da fonte oficial."""
    event = Event(
        name="UFC 282: Blachowicz vs. Ankalaev",
        date=date(2022, 12, 10),
        location=None,
        source="cito",
        ufc_event_id=ufc_event_id,
    )
    session.add(event)
    session.flush()
    return event


def _bout(
    session: Session,
    event: Event,
    red: Fighter,
    blue: Fighter,
    *,
    status: BoutStatus = BoutStatus.SCHEDULED,
    source: str = "cito",
) -> Bout:
    """Semeia uma luta com os dois cantos apontando os lutadores dados."""
    bout = Bout(
        event_id=event.id,
        winner_id=None,
        method=None if status is BoutStatus.SCHEDULED else BoutMethod.DECISION,
        round=None if status is BoutStatus.SCHEDULED else 3,
        status=status,
        source=source,
    )
    session.add(bout)
    session.flush()
    for fighter, corner in ((red, Corner.RED), (blue, Corner.BLUE)):
        session.add(
            BoutFighter(bout_id=bout.id, fighter_id=fighter.id, corner=corner, source=source)
        )
    session.flush()
    return bout


def _canto_oficial(official: UfcOfficialEvent, posicao: int, lado: int) -> str:
    """O nome de exibição de um canto do card oficial, como a fonte o publica."""
    canto = official.fight_card[posicao].fighters[lado]
    return f"{canto.name.first_name} {canto.name.last_name}".strip()


def _semeia_card_real(session: Session, official: UfcOfficialEvent, event: Event) -> list[int]:
    """Persiste o card oficial inteiro como lutas realizadas; devolve os ``bouts.id``."""
    ids: list[int] = []
    for posicao in range(len(official.fight_card)):
        red = _fighter(session, _canto_oficial(official, posicao, 0))
        blue = _fighter(session, _canto_oficial(official, posicao, 1))
        ids.append(_bout(session, event, red, blue, status=BoutStatus.COMPLETED).id)
    return ids


@pytest.fixture
def cli_isolado(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Aponta o ``SessionLocal`` do comando para a sessão transacional do teste."""

    @contextmanager
    def _sessao() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(cleanup_cito_artifacts, "SessionLocal", _sessao)
    yield


# --- plan_ghost_bouts: quem é fantasma, e quem NÃO é -------------------------------------


def test_luta_agendada_ausente_do_card_oficial_e_fantasma(db_session: Session) -> None:
    """O caso real 807/9005: 'Deiveson Figueiredo' x 'Payton Talbott' não está neste card."""
    official = _oficial()
    evento = _event(db_session)
    _semeia_card_real(db_session, official, evento)
    fantasma = _bout(
        db_session,
        evento,
        _fighter(db_session, _GHOST_RED),
        _fighter(db_session, _GHOST_BLUE),
    )

    plano = plan_ghost_bouts(db_session, [evento.id], _carregador(official))

    assert [candidato.bout_id for candidato in plano.candidates] == [fantasma.id]


def test_luta_do_card_oficial_nunca_e_fantasma(db_session: Session) -> None:
    """As 12 lutas do card real ficam fora do plano -- o card é a autoridade do que existiu."""
    official = _oficial()
    evento = _event(db_session)
    persistidas = _semeia_card_real(db_session, official, evento)

    plano = plan_ghost_bouts(db_session, [evento.id], _carregador(official))

    assert len(persistidas) == _OFFICIAL_FIGHTS
    assert plano.candidates == ()


def test_luta_realizada_nunca_e_fantasma(db_session: Session) -> None:
    """``completed`` guarda desfecho MEDIDO: apagá-la destruiria dado, não lixo."""
    official = _oficial()
    evento = _event(db_session)
    _bout(
        db_session,
        evento,
        _fighter(db_session, _GHOST_RED),
        _fighter(db_session, _GHOST_BLUE),
        status=BoutStatus.COMPLETED,
    )

    plano = plan_ghost_bouts(db_session, [evento.id], _carregador(official))

    assert plano.candidates == ()


def test_luta_criada_pela_fonte_oficial_nunca_e_fantasma(db_session: Session) -> None:
    """``source='ufc_official'`` nasceu do próprio card: ausência dele seria contradição."""
    official = _oficial()
    evento = _event(db_session)
    _bout(
        db_session,
        evento,
        _fighter(db_session, _GHOST_RED),
        _fighter(db_session, _GHOST_BLUE),
        source="ufc_official",
    )

    plano = plan_ghost_bouts(db_session, [evento.id], _carregador(official))

    assert plano.candidates == ()


def test_luta_com_grafia_divergente_mas_mesmo_par_de_ids_nao_e_fantasma(
    db_session: Session,
) -> None:
    """A guarda que salva a luta real: o par de ``fighter_id`` casa o card mesmo sem o nome.

    É o caso 802/8944 **depois** da mesclagem -- a linha fica com a grafia do sobrevivente e o
    ``ufc_fighter_id`` reconhece o canto que o nome não reconheceria.
    """
    official = _oficial()
    evento = _event(db_session)
    red_oficial, blue_oficial = (
        official.fight_card[0].fighters[0],
        official.fight_card[0].fighters[1],
    )
    red = _fighter(
        db_session,
        "Grafia Que A Fonte Nao Publica",
        dob=red_oficial.date_of_birth,
        ufc_fighter_id=str(red_oficial.fighter_id),
    )
    # O outro canto precisa resolver também: o par de ids só conta quando os DOIS resolvem, e é
    # a data de nascimento que o resolve aqui (a Cito não publica ``ufc_fighter_id``).
    blue = _fighter(db_session, _canto_oficial(official, 0, 1), dob=blue_oficial.date_of_birth)
    _bout(db_session, evento, red, blue)

    plano = plan_ghost_bouts(db_session, [evento.id], _carregador(official))

    assert plano.candidates == ()


def test_evento_sem_identificador_oficial_e_reportado_sem_candidato(
    db_session: Session,
) -> None:
    """Sem ``ufc_event_id`` não há card a consultar: nenhuma luta dele entra no plano."""
    evento = _event(db_session, ufc_event_id=None)
    _bout(
        db_session,
        evento,
        _fighter(db_session, _GHOST_RED),
        _fighter(db_session, _GHOST_BLUE),
    )

    plano = plan_ghost_bouts(db_session, [evento.id], _carregador(None))

    assert plano.candidates == ()
    assert plano.events_without_official_card == (evento.id,)


def test_evento_cujo_card_a_fonte_nao_devolve_e_reportado_sem_candidato(
    db_session: Session,
) -> None:
    """Card indisponível não autoriza apagar nada: ausência de prova não é prova de ausência."""
    evento = _event(db_session)
    _bout(
        db_session,
        evento,
        _fighter(db_session, _GHOST_RED),
        _fighter(db_session, _GHOST_BLUE),
    )

    plano = plan_ghost_bouts(db_session, [evento.id], _carregador(None))

    assert plano.candidates == ()
    assert plano.events_without_official_card == (evento.id,)


# --- delete_ghost_bouts: a lista autorizada, com a regra como guarda ---------------------


def test_apagar_remove_a_luta_e_as_dependencias(db_session: Session) -> None:
    """A luta sai com cantos, predição, features e rounds -- nenhuma FK órfã."""
    official = _oficial()
    evento = _event(db_session)
    _semeia_card_real(db_session, official, evento)
    fantasma = _bout(
        db_session,
        evento,
        _fighter(db_session, _GHOST_RED),
        _fighter(db_session, _GHOST_BLUE),
    )
    canto = db_session.scalars(
        select(BoutFighter).where(BoutFighter.bout_id == fantasma.id)
    ).first()
    assert canto is not None
    db_session.add(
        BoutPrediction(
            bout_id=fantasma.id,
            predicted_winner_id=canto.fighter_id,
            prob_predicted_winner=0.6,
            model_version="teste",
            n_features=1,
            predicted_at=datetime(2026, 1, 1, tzinfo=UTC),
            source="walk_forward",
        )
    )
    db_session.add(
        BoutFeatures(
            bout_id=fantasma.id,
            features={},
            target_winner_corner=None,
            source="derived",
            generated_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    )
    db_session.add(BoutFighterRound(bout_fighter_id=canto.id, round=1, source="cito"))
    db_session.flush()

    plano = plan_ghost_bouts(db_session, [evento.id], _carregador(official))
    relatorio = delete_ghost_bouts(db_session, [fantasma.id], plan=plano)

    db_session.flush()
    assert db_session.get(Bout, fantasma.id) is None
    assert relatorio.bouts_deleted == (fantasma.id,)
    assert relatorio.bout_fighters_deleted == 2
    assert relatorio.predictions_deleted == 1
    assert relatorio.features_deleted == 1
    assert relatorio.rounds_deleted == 1


def test_apagar_recusa_id_que_a_regra_nao_reconhece_como_fantasma(
    db_session: Session,
) -> None:
    """Luta do card oficial autorizada por engano: recusa, e nada é escrito."""
    official = _oficial()
    evento = _event(db_session)
    persistidas = _semeia_card_real(db_session, official, evento)
    plano = plan_ghost_bouts(db_session, [evento.id], _carregador(official))

    with pytest.raises(CleanupRefusedError) as excinfo:
        delete_ghost_bouts(db_session, [persistidas[0]], plan=plano)

    db_session.flush()
    assert db_session.get(Bout, persistidas[0]) is not None
    assert str(persistidas[0]) in str(excinfo.value)


def test_apagar_preserva_a_luta_candidata_que_nao_foi_autorizada(
    db_session: Session,
) -> None:
    """Candidato medido fora da lista autorizada **fica**: a autorização é a lista.

    É o que protege o caso 8982, que a medição acusou e a investigação absolveu.
    """
    official = _oficial()
    evento = _event(db_session)
    _semeia_card_real(db_session, official, evento)
    autorizada = _bout(
        db_session,
        evento,
        _fighter(db_session, _GHOST_RED),
        _fighter(db_session, _GHOST_BLUE),
    )
    absolvida = _bout(
        db_session,
        evento,
        _fighter(db_session, "Melissa Amaya"),
        _fighter(db_session, "Valesca Machado"),
    )

    plano = plan_ghost_bouts(db_session, [evento.id], _carregador(official))
    delete_ghost_bouts(db_session, [autorizada.id], plan=plano)

    db_session.flush()
    assert len(plano.candidates) == 2
    assert db_session.get(Bout, absolvida.id) is not None


def test_apagar_e_idempotente_a_segunda_execucao_e_no_op(db_session: Session) -> None:
    """Rodar duas vezes não faz dano nem erro: id ausente não é candidato nem recusa."""
    official = _oficial()
    evento = _event(db_session)
    _semeia_card_real(db_session, official, evento)
    fantasma = _bout(
        db_session,
        evento,
        _fighter(db_session, _GHOST_RED),
        _fighter(db_session, _GHOST_BLUE),
    )

    plano = plan_ghost_bouts(db_session, [evento.id], _carregador(official))
    delete_ghost_bouts(db_session, [fantasma.id], plan=plano)
    db_session.flush()
    replano = plan_ghost_bouts(db_session, [evento.id], _carregador(official))
    segundo = delete_ghost_bouts(db_session, [fantasma.id], plan=replano)

    assert replano.candidates == ()
    assert segundo.bouts_deleted == ()
    assert segundo.bout_fighters_deleted == 0


def test_apagar_reporta_o_lutador_que_ficou_sem_nenhuma_luta(db_session: Session) -> None:
    """Lutador órfão é achado a reportar, **não** linha a apagar: remover acervo é do humano."""
    official = _oficial()
    evento = _event(db_session)
    _semeia_card_real(db_session, official, evento)
    orfao = _fighter(db_session, "Ramiro Jimenez")
    com_outra_luta = _fighter(db_session, "Rodrigo Vera")
    _bout(db_session, evento, com_outra_luta, _fighter(db_session, "Zhu Kangjie"))
    fantasma = _bout(db_session, evento, com_outra_luta, orfao)

    plano = plan_ghost_bouts(db_session, [evento.id], _carregador(official))
    relatorio = delete_ghost_bouts(db_session, [fantasma.id], plan=plano)

    db_session.flush()
    assert relatorio.orphaned_fighters == (orfao.id,)
    assert db_session.get(Fighter, orfao.id) is not None


# --- plan_alias_duplicates: os pares do mesmo lutador em duas linhas ---------------------


def test_apelido_infixado_e_par_de_duplicata(db_session: Session) -> None:
    """O caso real 2700 -> 1116: sobrevive quem tem a data de nascimento."""
    alvo = _fighter(db_session, "Michael Page", source="kaggle", dob=_DOB_A)
    dup = _fighter(db_session, "Michael Venom Page")

    plano = plan_alias_duplicates(db_session)

    assert [(par.duplicate_id, par.target_id) for par in plano.pairs] == [(dup.id, alvo.id)]


def test_apostrofo_curvo_e_par_de_duplicata(db_session: Session) -> None:
    """O caso real 2797 -> 1429: ``normalize_name`` apaga o ``’`` e preserva o ``'``."""
    alvo = _fighter(db_session, "Lone'er Kavanagh", source="kaggle", dob=_DOB_A)
    dup = _fighter(db_session, "Lone’er Kavanagh")

    plano = plan_alias_duplicates(db_session)

    assert [(par.duplicate_id, par.target_id) for par in plano.pairs] == [(dup.id, alvo.id)]


def test_datas_de_nascimento_iguais_desempatam_pelo_menor_id(db_session: Session) -> None:
    """O caso real 2643 -> 1420: as duas linhas têm a MESMA DOB, e sobrevive a mais antiga."""
    alvo = _fighter(db_session, "Jose Medina", source="kaggle", dob=_DOB_B)
    dup = _fighter(db_session, "Jose Daniel Medina", dob=_DOB_B)

    plano = plan_alias_duplicates(db_session)

    assert [(par.duplicate_id, par.target_id) for par in plano.pairs] == [(dup.id, alvo.id)]


def test_datas_de_nascimento_distintas_nao_sao_duplicata(db_session: Session) -> None:
    """DOBs conhecidas e diferentes são duas pessoas: o par nem entra no plano."""
    _fighter(db_session, "Michael Page", source="kaggle", dob=_DOB_A)
    _fighter(db_session, "Michael Venom Page", dob=_DOB_B)

    plano = plan_alias_duplicates(db_session)

    assert plano.pairs == ()


def test_par_sem_nenhuma_data_de_nascimento_fica_indeciso(db_session: Session) -> None:
    """Sem DOB em nenhum lado não há como dizer qual linha é a melhor: reporta, não escolhe."""
    primeiro = _fighter(db_session, "Michael Page", source="kaggle")
    segundo = _fighter(db_session, "Michael Venom Page")

    plano = plan_alias_duplicates(db_session)

    assert plano.pairs == ()
    assert plano.undecided == ((primeiro.id, segundo.id),)


def test_lutadores_sem_relacao_nao_entram_no_plano(db_session: Session) -> None:
    """A regra não é similaridade: o acervo normal não produz candidato."""
    _fighter(db_session, "Melissa Amaya", source="kaggle", dob=_DOB_A)
    _fighter(db_session, "Valesca Machado", dob=_DOB_B)

    plano = plan_alias_duplicates(db_session)

    assert plano.pairs == ()
    assert plano.undecided == ()


# --- merge_alias_duplicates: a lista autorizada, com o plano como guarda -----------------


def test_mesclar_absorve_a_duplicata_autorizada(db_session: Session) -> None:
    """A duplicata sai, o canto reaponta e a grafia do sobrevivente fica."""
    alvo = _fighter(db_session, "Michael Page", source="kaggle", dob=_DOB_A)
    dup = _fighter(db_session, "Michael Venom Page")
    evento = _event(db_session)
    luta = _bout(db_session, evento, dup, _fighter(db_session, "Nursulton Ruziboev"))

    plano = plan_alias_duplicates(db_session)
    relatorios = merge_alias_duplicates(db_session, [dup.id], plan=plano)

    db_session.flush()
    cantos = db_session.scalars(select(BoutFighter).where(BoutFighter.bout_id == luta.id)).all()
    assert alvo.id in [canto.fighter_id for canto in cantos]
    assert db_session.get(Fighter, dup.id) is None
    assert alvo.name == "Michael Page"
    assert [relatorio.duplicate_id for relatorio in relatorios] == [dup.id]


def test_mesclar_recusa_id_que_o_plano_nao_reconhece(db_session: Session) -> None:
    """Id autorizado por engano não vira mesclagem: recusa, e nada é escrito."""
    _fighter(db_session, "Michael Page", source="kaggle", dob=_DOB_A)
    outra_pessoa = _fighter(db_session, "Valesca Machado")

    plano = plan_alias_duplicates(db_session)

    with pytest.raises(CleanupRefusedError):
        merge_alias_duplicates(db_session, [outra_pessoa.id], plan=plano)

    db_session.flush()
    assert db_session.get(Fighter, outra_pessoa.id) is not None


def test_mesclar_e_idempotente_a_segunda_execucao_e_no_op(db_session: Session) -> None:
    """Depois da mesclagem o par não existe mais, e reexecutar não faz nada."""
    alvo = _fighter(db_session, "Michael Page", source="kaggle", dob=_DOB_A)
    dup = _fighter(db_session, "Michael Venom Page")

    merge_alias_duplicates(db_session, [dup.id], plan=plan_alias_duplicates(db_session))
    db_session.flush()
    replano = plan_alias_duplicates(db_session)

    assert replano.pairs == ()
    assert merge_alias_duplicates(db_session, [], plan=replano) == ()
    assert db_session.get(Fighter, alvo.id) is not None


# --- invalidate_asof_cache: o cache do sobrevivente descreve carreira velha --------------


def test_invalidar_apaga_o_cache_asof_dos_sobreviventes(db_session: Session) -> None:
    """Depois de absorver lutas, o cache as-of do sobrevivente serve verdade velha.

    Apagar, não reapontar nem deixar: ausência faz o serving responder "indisponível" (o
    contrato do estreante), enquanto a linha velha responderia um número **errado** calando --
    exatamente a classe de defeito que esta SPEC persegue.
    """
    alvo = _fighter(db_session, "Michael Page", source="kaggle", dob=_DOB_A)
    db_session.add(
        FighterAsOfFeatures(
            fighter_id=alvo.id,
            features={},
            style_history={},
            n_bouts_source=2,
            source="derived",
            materialized_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    )
    db_session.flush()

    apagadas = invalidate_asof_cache(db_session, [alvo.id])

    db_session.flush()
    assert apagadas == 1
    assert db_session.get(FighterAsOfFeatures, alvo.id) is None


def test_invalidar_sem_cache_e_no_op(db_session: Session) -> None:
    """Sobrevivente sem linha de cache não é erro: a invalidação é idempotente."""
    alvo = _fighter(db_session, "Michael Page", source="kaggle", dob=_DOB_A)

    assert invalidate_asof_cache(db_session, [alvo.id]) == 0


# --- CLI: mede por default nos dois modos ------------------------------------------------


def test_cli_fantasmas_mede_sem_escrever(
    cli_isolado: None, db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """``fantasmas`` sem ``--apagar`` reporta os candidatos e não toca nada."""
    official = _oficial()
    evento = _event(db_session)
    _semeia_card_real(db_session, official, evento)
    fantasma = _bout(
        db_session,
        evento,
        _fighter(db_session, _GHOST_RED),
        _fighter(db_session, _GHOST_BLUE),
    )

    with caplog.at_level(logging.INFO, logger="ingestion.cleanup_cito_artifacts"):
        main(["fantasmas", "--eventos", str(evento.id), "--fixture-dir", str(_FIXTURES)])

    db_session.flush()
    assert db_session.get(Bout, fantasma.id) is not None
    assert str(fantasma.id) in caplog.text


def test_cli_fantasmas_com_apagar_remove_a_luta(cli_isolado: None, db_session: Session) -> None:
    """``--apagar <id>`` aplica a remoção da lista autorizada."""
    official = _oficial()
    evento = _event(db_session)
    _semeia_card_real(db_session, official, evento)
    fantasma = _bout(
        db_session,
        evento,
        _fighter(db_session, _GHOST_RED),
        _fighter(db_session, _GHOST_BLUE),
    )

    main(
        [
            "fantasmas",
            "--eventos",
            str(evento.id),
            "--fixture-dir",
            str(_FIXTURES),
            "--apagar",
            str(fantasma.id),
        ]
    )

    db_session.flush()
    assert db_session.get(Bout, fantasma.id) is None
    assert db_session.scalar(select(func.count()).select_from(Bout)) == _OFFICIAL_FIGHTS


def test_cli_fantasmas_aborta_com_codigo_1_quando_a_regra_recusa(
    cli_isolado: None, db_session: Session
) -> None:
    """Id não reconhecido como fantasma aborta a execução sem escrever."""
    official = _oficial()
    evento = _event(db_session)
    persistidas = _semeia_card_real(db_session, official, evento)

    with pytest.raises(SystemExit) as excinfo:
        main(
            [
                "fantasmas",
                "--eventos",
                str(evento.id),
                "--fixture-dir",
                str(_FIXTURES),
                "--apagar",
                str(persistidas[0]),
            ]
        )

    db_session.flush()
    assert excinfo.value.code == 1
    assert db_session.get(Bout, persistidas[0]) is not None


def test_cli_duplicatas_mede_sem_escrever(
    cli_isolado: None, db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """``duplicatas`` sem ``--mesclar`` reporta os pares e não toca nada."""
    _fighter(db_session, "Michael Page", source="kaggle", dob=_DOB_A)
    dup = _fighter(db_session, "Michael Venom Page")

    with caplog.at_level(logging.INFO, logger="ingestion.cleanup_cito_artifacts"):
        main(["duplicatas"])

    db_session.flush()
    assert db_session.get(Fighter, dup.id) is not None
    assert "Michael Venom Page" in caplog.text


def test_cli_duplicatas_com_mesclar_absorve_e_invalida_o_cache(
    cli_isolado: None, db_session: Session
) -> None:
    """``--mesclar <id>`` mescla e apaga o cache as-of do sobrevivente, numa transação."""
    alvo = _fighter(db_session, "Michael Page", source="kaggle", dob=_DOB_A)
    dup = _fighter(db_session, "Michael Venom Page")
    db_session.add(
        FighterAsOfFeatures(
            fighter_id=alvo.id,
            features={},
            style_history={},
            n_bouts_source=2,
            source="derived",
            materialized_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    )
    db_session.flush()

    main(["duplicatas", "--mesclar", str(dup.id)])

    db_session.flush()
    assert db_session.get(Fighter, dup.id) is None
    assert db_session.get(FighterAsOfFeatures, alvo.id) is None
