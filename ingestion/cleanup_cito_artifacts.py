"""Limpeza dos dois artefatos da ingestão da Cito que a sincronização real expôs (M10).

A sincronização dos seis eventos realizados (802-807) deixou lutas ``scheduled`` que impedem a
marcação de defasagem de sair. A investigação mostrou que a causa é **anterior** ao conserto do
botão: são dois defeitos da ingestão da Cito, medidos contra o banco de desenvolvimento em
2026-10-16 e corrigidos aqui sob autorização humana explícita.

Os dois defeitos
----------------
**Luta fantasma** -- luta ``scheduled``, ``source='cito'``, **ausente do card da fonte oficial
do próprio evento**. A prova mais dura está no evento 807: os seis pares de ``fighter_id`` das
lutas 9000-9005 são **os mesmos** das lutas 8993-8998 do evento 806, lá ``completed``. A Cito
atribuiu seis lutas de um evento ao Fight Night seguinte, e o acervo ficou com as duas cópias.

**Lutador duplicado por desvio de nome de exibição** -- quatro pares ``kaggle`` <-> ``cito`` que
o dedup por nome normalizado não casa, por apelido/nome do meio infixado ('Michael **Venom**
Page') ou apóstrofo curvo ('Lone’er' contra "Lone'er"). O desempate por data de nascimento que o
``CLAUDE.md`` prescreve para o caso ``kaggle`` <-> ``cito`` nunca pôde rodar: a linha da Cito não
tem DOB em três dos quatro pares. A regra está em
``ingestion.entity_resolution.is_display_alias`` e a mesclagem em
``ingestion.renormalize_names.merge_fighters`` (razão ``DISPLAY_ALIAS``).

A ordem das duas operações é load-bearing: mesclar PRIMEIRO
-----------------------------------------------------------
É a mesclagem que separa fantasma de alias. A luta 8944 (evento 802) está persistida como
'Michael Venom Page' x 'Nursulton Ruziboev' e o card oficial publica 'Michael Page' x
'Nursulton Ruziboev': par ausente do card, **exatamente** como um fantasma. Enquanto a duplicata
existe, a luta real é indistinguível da fantasma; depois da mesclagem o canto é o sobrevivente,
o par casa o card e ela sai da lista -- e aí a promoção a realiza. Na ordem inversa, a limpeza
apagaria luta de verdade.

Autorização é a LISTA; a regra é a GUARDA
-----------------------------------------
Nenhuma das duas operações escreve o que ela própria derivou. O default é **medir** (zero
escrita, como ``renormalize_names`` e ``discovery``), e aplicar recebe os ids que o humano
autorizou -- a regra então **recusa** qualquer id que não reconheça como candidato, e
**preserva** qualquer candidato que a lista não traga.

Não é zelo abstrato: a divergência aconteceu. A medição acusou dez fantasmas e um deles, a luta
8982 do evento 805 ('Melissa Amaya' x 'Valesca Machado'), **não** é fantasma -- a fonte oficial
publica a mesma lutadora pelo nome de ringue ('Tina Black'), e o ``UFCLink`` do payload
(``/athlete/Valesca-Machado``) prova a identidade. Um comando que apagasse o que derivou teria
destruído uma luta real e, na inserção seguinte, criado um lutador duplicado para repô-la.

Por que não é migration, e por que não é ``psql``
-------------------------------------------------
Não é **schema**, é **dado**: nenhuma coluna, tabela ou constraint muda, e migration que apaga
linha de um banco específico não tem o que fazer no histórico de schema de outro. E não é SQL
solto porque a seleção do que sai é **regra** -- regra se testa, e a desta é precisamente o que
distingue destruir lixo de destruir acervo.

O defeito não recorre por si: um seed + incremental do zero não recria os pares (o acervo nasce
do Kaggle, com DOB) nem as lutas fantasmas (elas vêm do card remontado de um evento específico).
Daí um reparo único, idempotente, e não um passo de pipeline.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from sqlalchemy import ColumnElement, delete, func, select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutStatus
from apps.bouts.models import Bout, BoutFighter, BoutFighterRound
from apps.events.models import Event
from apps.features.models import BoutFeatures, FighterAsOfFeatures
from apps.fighters.models import Fighter
from apps.predictions.models import BoutPrediction
from ingestion.entity_resolution import (
    AmbiguousFighterMatchError,
    ExistingFighter,
    FighterCandidate,
    is_display_alias,
    match_fighter_id,
)
from ingestion.incremental import load_existing_fighters
from ingestion.normalize import normalize_name
from ingestion.renormalize_names import MergeReason, MergeReport, merge_fighters
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.client import UfcOfficialClient
from ingestion.ufc_official.dto import (
    UfcOfficialError,
    UfcOfficialEvent,
    UfcOfficialFighter,
    is_absent_event_payload,
    is_durable_event_payload,
    parse_event,
)
from mma_analytics.db import SessionLocal

logger = logging.getLogger(__name__)

_DEFAULT_CACHE_DIR = Path(".cache") / "ufc_official"

# ``source`` das linhas que a Cito criou. Quarta guarda da remoção, e a única que não depende do
# card: a fonte oficial nunca cria luta ausente do próprio card dela (``ufc_official.card_sync``
# insere **a partir** do card), então uma linha dela fora do card seria contradição, não lixo.
_CITO_SOURCE = "cito"

# O comando que repõe o cache as-of invalidado pela mesclagem.
_REMATERIALIZE_COMMAND = "python -m ingestion.features build --stage materialize-asof"


class CleanupRefusedError(RuntimeError):
    """A limpeza recusou um id autorizado que a regra não reconhece; nada foi escrito."""


# --------------------------------------------------------------------------- #
# Luta fantasma: persistida, agendada e ausente do card oficial do evento.
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class GhostBout:
    """Uma luta candidata a fantasma -- nada ainda foi escrito.

    Guarda o nome dos dois cantos (e não só os ids) porque é por eles que o humano confere a
    lista antes de autorizá-la: ``bouts.id`` não diz nada sozinho.
    """

    bout_id: int
    event_id: int
    fighter_names: tuple[str, ...]


@dataclass(frozen=True)
class GhostPlan:
    """O que a remoção faria, e onde ela se recusou a opinar.

    ``events_without_official_card`` é separado de propósito: evento sem ``ufc_event_id`` ou com
    card indisponível não produz candidato **nenhum**, e colapsá-lo em "zero fantasmas" leria
    como "evento limpo" quando o que houve foi ausência de autoridade para decidir.
    """

    candidates: tuple[GhostBout, ...]
    events_without_official_card: tuple[int, ...]

    def candidate_ids(self) -> frozenset[int]:
        """Os ``bouts.id`` candidatos -- o conjunto contra o qual a autorização é conferida."""
        return frozenset(candidato.bout_id for candidato in self.candidates)


@dataclass(frozen=True)
class GhostDeletionReport:
    """O que a remoção apagou, tabela por tabela.

    Separado por tabela, nunca num total mudo: é o que permite confrontar o resultado com a
    medição feita antes -- e um número que não fecha é motivo para parar, não para ajustar a
    expectativa.

    ``orphaned_fighters`` é **relatório**, não efeito: lutador que ficou sem nenhuma luta
    continua no acervo. Remover lutador é outra decisão, e é do humano.
    """

    bouts_deleted: tuple[int, ...]
    bout_fighters_deleted: int
    predictions_deleted: int
    features_deleted: int
    rounds_deleted: int
    orphaned_fighters: tuple[int, ...]


def plan_ghost_bouts(
    session: Session,
    event_ids: Sequence[int],
    load_official: Callable[[int], UfcOfficialEvent | None],
) -> GhostPlan:
    """Lista as lutas que o card da fonte oficial não conhece; **zero escrita**.

    Uma luta é candidata quando satisfaz **as quatro** condições:

    1. ``status == SCHEDULED`` -- ``completed`` guarda desfecho medido, e apagá-la destruiria
       dado em vez de lixo. É a guarda que mais importa, e é a primeira;
    2. ``source == "cito"`` -- a fonte oficial insere **a partir** do card dela, então uma linha
       dela ausente do card seria contradição e não artefato;
    3. o **par de nomes normalizados** não está no card oficial;
    4. o **par de ``fighter_id``** resolvido do card oficial também não está.

    As condições 3 e 4 são conjuntivas, e é essa conjunção que salva a luta real persistida com
    grafia divergente: o ``ufc_fighter_id`` da fonte é a chave preferencial de
    ``match_fighter_id`` e reconhece o canto que o nome não reconheceria. Uma luta só é apagada
    quando está ausente do card sob **todas** as identidades que o acervo sabe comparar.

    Card oficial indisponível (sem ``ufc_event_id``, ou a fonte não devolve) não produz
    candidato: ausência de prova não é prova de ausência.
    """
    index = load_existing_fighters(session)
    candidatos: list[GhostBout] = []
    sem_card: list[int] = []

    for event_id, ufc_event_id in _events_with_official_id(session, event_ids):
        official = None if ufc_event_id is None else load_official(ufc_event_id)
        if official is None:
            logger.warning(
                "Evento %d: card da fonte oficial indisponível (ufc_event_id=%s); nenhuma luta "
                "dele entra no plano -- ausência de prova não é prova de ausência.",
                event_id,
                ufc_event_id,
            )
            sem_card.append(event_id)
            continue
        candidatos.extend(_ghosts_of_event(session, event_id, official, index))

    return GhostPlan(candidates=tuple(candidatos), events_without_official_card=tuple(sem_card))


def _events_with_official_id(
    session: Session, event_ids: Sequence[int]
) -> list[tuple[int, int | None]]:
    """``(events.id, ufc_event_id)`` dos eventos pedidos, em ordem de id.

    ``ufc_event_id`` é texto na coluna (é identificador externo, não contador); aqui ele vira
    ``int`` porque é assim que o cache e o cliente da fonte o indexam.
    """
    linhas = session.execute(
        select(Event.id, Event.ufc_event_id).where(Event.id.in_(list(event_ids))).order_by(Event.id)
    ).all()
    return [
        (event_id, None if ufc_event_id is None else int(ufc_event_id))
        for event_id, ufc_event_id in linhas
    ]


def _ghosts_of_event(
    session: Session,
    event_id: int,
    official: UfcOfficialEvent,
    index: Sequence[ExistingFighter],
) -> list[GhostBout]:
    """As lutas persistidas do evento que o card oficial não conhece por nome nem por id."""
    pares_de_nome, pares_de_id = _official_pairs(official, index)
    candidatos: list[GhostBout] = []

    for bout_id, status, source, nomes, chaves, ids in _persisted_bouts(session, event_id):
        if status is not BoutStatus.SCHEDULED or source != _CITO_SOURCE:
            continue
        if chaves in pares_de_nome or ids in pares_de_id:
            continue
        candidatos.append(GhostBout(bout_id=bout_id, event_id=event_id, fighter_names=nomes))
        logger.info(
            "Evento %d, luta %d (%s): ausente do card oficial por nome E por id -- candidata a "
            "fantasma.",
            event_id,
            bout_id,
            " x ".join(nomes),
        )
    return candidatos


def _official_pairs(
    official: UfcOfficialEvent, index: Sequence[ExistingFighter]
) -> tuple[frozenset[frozenset[str]], frozenset[frozenset[int]]]:
    """Os pares do card oficial, por nome normalizado e por ``fighter_id`` resolvido.

    Luta cujos cantos não resolvem para dois ids distintos **não** contribui par de id -- e isso
    é inofensivo pela conjunção da regra: ela não pode criar um falso fantasma sozinha, só
    deixar de absolver por esse caminho, enquanto o par de nomes continua absolvendo.
    ``AmbiguousFighterMatchError`` é frequente e esperada aqui (canto da fonte com DOB conhecida
    contra persistido sem DOB), e não é motivo para abortar a medição do evento inteiro.
    """
    por_nome: set[frozenset[str]] = set()
    por_id: set[frozenset[int]] = set()
    for fight in official.fight_card:
        por_nome.add(frozenset(_official_key(canto) for canto in fight.fighters))
        ids = [_resolved_id(canto, index) for canto in fight.fighters]
        resolvidos = {fighter_id for fighter_id in ids if fighter_id is not None}
        if len(resolvidos) == len(ids):
            por_id.add(frozenset(resolvidos))
    return frozenset(por_nome), frozenset(por_id)


def _official_name(canto: UfcOfficialFighter) -> str:
    """O nome de exibição de um canto da fonte (``FirstName`` + ``LastName``)."""
    return f"{canto.name.first_name} {canto.name.last_name}".strip()


def _official_key(canto: UfcOfficialFighter) -> str:
    """A chave de dedup deste canto -- a mesma que ``fighters.name_normalized`` guarda."""
    return normalize_name(_official_name(canto))


def _resolved_id(canto: UfcOfficialFighter, index: Sequence[ExistingFighter]) -> int | None:
    """O ``fighters.id`` persistido deste canto, ou ``None`` (ninguém, ou ambíguo).

    Só casa; nunca cria -- esta função serve a uma decisão de **remoção**, e criar lutador para
    responder "esta luta existe no card?" seria escrever para poder apagar.
    """
    candidato = FighterCandidate(
        name=_official_name(canto),
        date_of_birth=canto.date_of_birth,
        ufc_fighter_id=str(canto.fighter_id),
    )
    try:
        return match_fighter_id(candidato, index)
    except AmbiguousFighterMatchError:
        return None


def _persisted_bouts(
    session: Session, event_id: int
) -> list[tuple[int, BoutStatus, str, tuple[str, ...], frozenset[str], frozenset[int]]]:
    """As lutas persistidas do evento com os cantos agregados, em **uma** consulta.

    Consulta local, e não ``promotion.scheduled_bouts_by_name`` nem
    ``card_sync._persisted_card``: aquela filtra ``status == SCHEDULED`` (e o filtro de status é
    guarda **desta** regra, que precisa enxergar a luta realizada para não a confundir com
    ausência) e esta joga os cantos de todas as lutas num conjunto só, perdendo o par. É a
    quinta variação da mesma forma, e o débito de extraí-la já está nomeado no docstring de
    ``card_sync._persisted_card``.
    """
    linhas = session.execute(
        select(Bout.id, Bout.status, Bout.source, Fighter.id, Fighter.name, Fighter.name_normalized)
        .join(BoutFighter, BoutFighter.bout_id == Bout.id)
        .join(Fighter, Fighter.id == BoutFighter.fighter_id)
        .where(Bout.event_id == event_id)
        .order_by(Bout.id, Fighter.name)
    ).all()

    agregadas: dict[int, tuple[BoutStatus, str, list[str], set[str], set[int]]] = {}
    for bout_id, status, source, fighter_id, name, key in linhas:
        _status, _source, nomes, chaves, ids = agregadas.setdefault(
            bout_id, (status, source, [], set(), set())
        )
        nomes.append(name)
        chaves.add(key)
        ids.add(fighter_id)
    return [
        (bout_id, status, source, tuple(nomes), frozenset(chaves), frozenset(ids))
        for bout_id, (status, source, nomes, chaves, ids) in sorted(agregadas.items())
    ]


def delete_ghost_bouts(
    session: Session, bout_ids: Sequence[int], *, plan: GhostPlan
) -> GhostDeletionReport:
    """Apaga **exatamente** as lutas autorizadas, com o plano como guarda; não comita.

    ``bout_ids`` é a autorização humana; ``plan`` é a regra. Um id fora do plano levanta
    ``CleanupRefusedError`` **antes** de qualquer escrita, e um candidato do plano fora da lista
    **fica** -- as duas direções, porque as duas já erraram na prática.

    Idempotente: id que não existe mais não está no plano e não é recusado -- ele simplesmente
    não aparece. Rodar duas vezes não faz dano nem erro.

    A ordem das remoções segue as FKs de dentro para fora (``bout_fighter_rounds`` pende de
    ``bout_fighters``, que pende de ``bouts``). Nenhuma delas tem ``ON DELETE CASCADE``, e isso é
    bom aqui: a remoção explícita é o que torna a contagem por tabela observável.
    """
    autorizados = sorted(set(bout_ids))
    existentes = _existing_bout_ids(session, autorizados)
    desconhecidos = sorted(set(existentes) - plan.candidate_ids())
    if desconhecidos:
        raise CleanupRefusedError(
            "A regra não reconhece como fantasma a(s) luta(s) "
            f"{', '.join(str(bout_id) for bout_id in desconhecidos)}: ela(s) está(ão) no card da "
            "fonte oficial, não está(ão) agendada(s) ou não vem(vêm) da Cito. Nada foi escrito "
            "-- a divergência entre o medido e o autorizado PARA a execução."
        )
    if not existentes:
        logger.info(
            "Nenhuma das %d luta(s) autorizada(s) existe: a remoção já foi feita (rerun é no-op).",
            len(autorizados),
        )
        return GhostDeletionReport((), 0, 0, 0, 0, ())

    cantos = _bout_fighter_ids(session, existentes)
    orfaos = _fighters_left_without_bouts(session, existentes)

    # As contagens são medidas ANTES de cada remoção, não lidas do ``rowcount`` -- mesmo idioma
    # de ``renormalize_names.merge_fighters``, e pela mesma razão: os números do relatório saem
    # do mesmo ``select`` que a medição de antes, não de um efeito colateral do driver.
    em_rounds = BoutFighterRound.bout_fighter_id.in_(cantos)
    em_lutas: tuple[ColumnElement[bool], ...] = (
        BoutPrediction.bout_id.in_(existentes),
        BoutFeatures.bout_id.in_(existentes),
        BoutFighter.bout_id.in_(existentes),
    )
    rounds = _count(session, BoutFighterRound, em_rounds)
    predicoes = _count(session, BoutPrediction, em_lutas[0])
    features = _count(session, BoutFeatures, em_lutas[1])
    bout_fighters = _count(session, BoutFighter, em_lutas[2])

    # De dentro para fora, seguindo as FKs: ``bout_fighter_rounds`` pende de ``bout_fighters``,
    # que pende de ``bouts``.
    session.execute(delete(BoutFighterRound).where(em_rounds))
    session.execute(delete(BoutPrediction).where(em_lutas[0]))
    session.execute(delete(BoutFeatures).where(em_lutas[1]))
    session.execute(delete(BoutFighter).where(em_lutas[2]))
    session.execute(delete(Bout).where(Bout.id.in_(existentes)))
    session.flush()

    relatorio = GhostDeletionReport(
        bouts_deleted=tuple(existentes),
        bout_fighters_deleted=bout_fighters,
        predictions_deleted=predicoes,
        features_deleted=features,
        rounds_deleted=rounds,
        orphaned_fighters=orfaos,
    )
    _log_deletion(relatorio)
    return relatorio


_Contavel = type[
    Bout | BoutFighter | BoutFighterRound | BoutPrediction | BoutFeatures | FighterAsOfFeatures
]


def _count(
    session: Session,
    model: _Contavel,
    condition: ColumnElement[bool],
) -> int:
    """Quantas linhas de ``model`` satisfazem ``condition`` (medição antes da escrita)."""
    return session.scalar(select(func.count()).select_from(model).where(condition)) or 0


def _existing_bout_ids(session: Session, bout_ids: Sequence[int]) -> list[int]:
    """Quais dos ids autorizados ainda existem (o que torna o rerun um no-op)."""
    return sorted(session.scalars(select(Bout.id).where(Bout.id.in_(list(bout_ids)))).all())


def _bout_fighter_ids(session: Session, bout_ids: Sequence[int]) -> list[int]:
    """Os ``bout_fighters.id`` das lutas a remover -- a chave de ``bout_fighter_rounds``."""
    return list(
        session.scalars(select(BoutFighter.id).where(BoutFighter.bout_id.in_(list(bout_ids)))).all()
    )


def _fighters_left_without_bouts(session: Session, bout_ids: Sequence[int]) -> tuple[int, ...]:
    """Lutadores cujas ÚNICAS lutas são as que vão sair -- medido antes da remoção.

    Achado a reportar, não linha a apagar: pode ser um lutador que a Cito inventou para a luta
    fantasma, mas pode ser um estreante real cuja luta está persistida em outro evento. Remover
    acervo é decisão do humano.
    """
    alvo = list(bout_ids)
    nas_que_saem = set(
        session.scalars(select(BoutFighter.fighter_id).where(BoutFighter.bout_id.in_(alvo))).all()
    )
    com_outra = set(
        session.scalars(
            select(BoutFighter.fighter_id).where(
                BoutFighter.fighter_id.in_(nas_que_saem), BoutFighter.bout_id.notin_(alvo)
            )
        ).all()
    )
    return tuple(sorted(nas_que_saem - com_outra))


def _log_deletion(report: GhostDeletionReport) -> None:
    """Emite o que a remoção apagou, tabela por tabela (``print`` é proibido -- regra T20)."""
    logger.info(
        "Lutas fantasmas removidas: %s. Dependências: bout_fighters=%d; bout_predictions=%d; "
        "bout_features=%d; bout_fighter_rounds=%d.",
        ", ".join(str(bout_id) for bout_id in report.bouts_deleted),
        report.bout_fighters_deleted,
        report.predictions_deleted,
        report.features_deleted,
        report.rounds_deleted,
    )
    if report.orphaned_fighters:
        logger.warning(
            "%d lutador(es) ficaram sem nenhuma luta e foram MANTIDOS no acervo (ids %s): "
            "remover lutador é outra decisão, e é do humano.",
            len(report.orphaned_fighters),
            ", ".join(str(fighter_id) for fighter_id in report.orphaned_fighters),
        )


# --------------------------------------------------------------------------- #
# Lutador duplicado por desvio de nome de exibição.
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class AliasDuplicate:
    """Um par do mesmo lutador em duas linhas, com a direção da mesclagem já decidida."""

    duplicate_id: int
    target_id: int
    duplicate_name: str
    target_name: str


@dataclass(frozen=True)
class AliasPlan:
    """Os pares a mesclar e aqueles em que a direção não se decide.

    ``undecided`` existe para que o par sem DOB em lado nenhum **apareça** em vez de ser pulado
    calando: nele as duas linhas são igualmente pobres, e escolher qual sobrevive seria palpite.
    """

    pairs: tuple[AliasDuplicate, ...]
    undecided: tuple[tuple[int, int], ...]

    def by_duplicate_id(self) -> dict[int, AliasDuplicate]:
        """Índice ``duplicate_id -> par`` -- a guarda contra a qual a autorização é conferida."""
        return {par.duplicate_id: par for par in self.pairs}


def plan_alias_duplicates(session: Session) -> AliasPlan:
    """Lista os pares do mesmo lutador em duas linhas sob a regra de alias; **zero escrita**.

    Varre o acervo inteiro par a par (2.778 lutadores em 2026-10-16) e aplica
    ``is_display_alias``. Comparação cruzada, e não um índice por chave: o que define o par é um
    token a MAIS de um lado, então não há chave em comum pela qual indexá-lo. É um comando de
    reparo único -- a varredura quadrática sobre alguns milhares de nomes já medidos é barata, e
    trocá-la por um índice especulativo seria otimizar antes de ter o problema.

    **Direção da mesclagem**: sobrevive a linha com data de nascimento conhecida -- é a melhor
    identificada, e DOB é o desempate que o ``CLAUDE.md`` prescreve. Com as duas conhecidas e
    iguais, sobrevive o menor id (a linha mais antiga, tipicamente a do seed). Com as duas
    conhecidas e **distintas**, o par nem entra: são duas pessoas. Com nenhuma, vai para
    ``undecided``.

    Chave normalizada idêntica fica fora: aquilo é colisão de dedup, domínio de
    ``ingestion.renormalize_names``, onde a grafia que sobrevive é a outra.
    """
    # ``.tuples()`` em vez do ``Row`` cru: o ``Row`` é tupla em runtime mas tipo distinto para o
    # ``mypy --strict``, e ``_FighterRow`` é a forma que a regra de mesclagem desempacota.
    linhas: list[_FighterRow] = list(
        session.execute(
            select(
                Fighter.id, Fighter.name, Fighter.name_normalized, Fighter.date_of_birth
            ).order_by(Fighter.id)
        )
        .tuples()
        .all()
    )

    pares: list[AliasDuplicate] = []
    indecisos: list[tuple[int, int]] = []
    for posicao, primeiro in enumerate(linhas):
        for segundo in linhas[posicao + 1 :]:
            if primeiro[2] == segundo[2] or not is_display_alias(primeiro[1], segundo[1]):
                continue
            par = _direct_merge(primeiro, segundo)
            if par is None:
                if primeiro[3] is None and segundo[3] is None:
                    indecisos.append((primeiro[0], segundo[0]))
                continue
            pares.append(par)
            logger.info(
                "Lutador em duas linhas: %r (id %d) é alias de exibição de %r (id %d); a "
                "mesclagem absorveria a primeira na segunda.",
                par.duplicate_name,
                par.duplicate_id,
                par.target_name,
                par.target_id,
            )
    return AliasPlan(pairs=tuple(pares), undecided=tuple(indecisos))


_FighterRow = tuple[int, str, str, date | None]


def _direct_merge(primeiro: _FighterRow, segundo: _FighterRow) -> AliasDuplicate | None:
    """Qual linha sobrevive, ou ``None`` (DOBs distintas, ou nenhuma DOB).

    Devolver ``None`` nos dois casos é deliberado: os dois significam "não mesclar", e quem
    distingue "são duas pessoas" de "não sei qual fica" é o chamador, que tem o contexto para
    reportar cada um no lugar certo do plano.
    """
    id_a, nome_a, _chave_a, dob_a = primeiro
    id_b, nome_b, _chave_b, dob_b = segundo
    if dob_a is not None and dob_b is not None:
        if dob_a != dob_b:
            return None
        return AliasDuplicate(
            duplicate_id=id_b, target_id=id_a, duplicate_name=nome_b, target_name=nome_a
        )
    if dob_a is not None:
        return AliasDuplicate(
            duplicate_id=id_b, target_id=id_a, duplicate_name=nome_b, target_name=nome_a
        )
    if dob_b is not None:
        return AliasDuplicate(
            duplicate_id=id_a, target_id=id_b, duplicate_name=nome_a, target_name=nome_b
        )
    return None


def merge_alias_duplicates(
    session: Session, duplicate_ids: Sequence[int], *, plan: AliasPlan
) -> tuple[MergeReport, ...]:
    """Mescla **exatamente** os pares autorizados, com o plano como guarda; não comita.

    Mesma disciplina da remoção: ``duplicate_ids`` é a autorização humana, ``plan`` é a regra, e
    um id que o plano não reconhece levanta ``CleanupRefusedError`` antes de qualquer escrita.

    A mesclagem em si é ``renormalize_names.merge_fighters`` com ``MergeReason.DISPLAY_ALIAS`` --
    não reimplementada aqui. É ela que soma o cartel por **delta** (nunca recálculo total),
    reaponta ``bout_fighters``/``winner_id``/predição, transfere o ``ufc_fighter_id`` que falta
    ao sobrevivente e recusa luta compartilhada pelos dois (auto-confronto).
    """
    por_duplicata = plan.by_duplicate_id()
    desconhecidos = sorted(set(duplicate_ids) - set(por_duplicata))
    if desconhecidos:
        raise CleanupRefusedError(
            "O plano não reconhece como duplicata o(s) lutador(es) "
            f"{', '.join(str(fighter_id) for fighter_id in desconhecidos)}: o nome não é alias de "
            "exibição de nenhum outro, ou a data de nascimento diz que são pessoas distintas. "
            "Nada foi escrito."
        )

    relatorios = [
        merge_fighters(
            session,
            duplicate_id=par.duplicate_id,
            target_id=par.target_id,
            reason=MergeReason.DISPLAY_ALIAS,
        )
        for par in (por_duplicata[fighter_id] for fighter_id in sorted(set(duplicate_ids)))
    ]
    return tuple(relatorios)


def invalidate_asof_cache(session: Session, fighter_ids: Iterable[int]) -> int:
    """Apaga o cache as-of dos lutadores dados; devolve quantas linhas saíram. Não comita.

    **Apagar, e não rematerializar aqui**, por duas razões. A primeira é de alcance: rematerializar
    exige a pipeline de features inteira (``numpy``/``pandas``) e recalcula o acervo todo -- uma
    operação de minutos, com dono próprio (``%s``), que não cabe dentro de um reparo de dado. A
    segunda é de segurança: depois de absorver as lutas da duplicata, a linha do sobrevivente
    descreve uma carreira que **não** inclui essas lutas, e uma linha errada é pior que linha
    nenhuma. Ausência tem comportamento definido no único consumidor
    (``apps.features.selectors.read_asof_features`` simplesmente não a devolve, e o serving
    responde "indisponível", o contrato do estreante); presença desatualizada responderia um
    número **errado** calando -- a classe de defeito que esta SPEC inteira persegue.
    """
    alvo = sorted(set(fighter_ids))
    if not alvo:
        return 0
    em_cache = FighterAsOfFeatures.fighter_id.in_(alvo)
    apagadas = _count(session, FighterAsOfFeatures, em_cache)
    session.execute(delete(FighterAsOfFeatures).where(em_cache))
    if apagadas:
        logger.warning(
            "Cache as-of invalidado em %d linha(s) (lutadores %s): ele descrevia a carreira de "
            "antes da mesclagem. Rematerialize com: %s",
            apagadas,
            ", ".join(str(fighter_id) for fighter_id in alvo),
            _REMATERIALIZE_COMMAND,
        )
    return apagadas


invalidate_asof_cache.__doc__ = (invalidate_asof_cache.__doc__ or "") % _REMATERIALIZE_COMMAND


# --------------------------------------------------------------------------- #
# CLI -- mede por default nos dois modos.
# --------------------------------------------------------------------------- #


def _official_loader(
    cache: OfficialEventCache, client: UfcOfficialClient | None
) -> Callable[[int], UfcOfficialEvent | None]:
    """Carregador do card oficial: cache quando houver, rede quando houver cliente.

    ``client=None`` é o modo offline (mesmo idioma de ``ufc_official.fighter_ids._fetch_payload``):
    nada é buscado e só o que está em disco é enxergado. A fonte oficial é **gratuita** e sem
    gate de quota -- a ausência de ``--confirmar-gasto-de-quota`` aqui é deliberada, e a Cito
    **não** é tocada por este comando em nenhum modo.
    """

    def _load(ufc_event_id: int) -> UfcOfficialEvent | None:
        try:
            payload, _ = cache.get_or_fetch(
                ufc_event_id,
                lambda alvo: _fetch_payload(client, alvo),
                is_durable=is_durable_event_payload,
            )
        except UfcOfficialError:
            logger.exception("Evento oficial %d: a fonte falhou.", ufc_event_id)
            return None
        if payload is None:
            return None
        return parse_event(payload, event_id=ufc_event_id)

    return _load


def _fetch_payload(client: UfcOfficialClient | None, ufc_event_id: int) -> object | None:
    """O payload cru, ``None`` no modo offline ou quando a fonte diz que o id não existe."""
    if client is None:
        return None
    payload = client.fetch_event_payload(ufc_event_id)
    return None if is_absent_event_payload(payload) else payload


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Interpreta os argumentos de linha de comando da limpeza."""
    parser = argparse.ArgumentParser(
        description=(
            "Mede (e, com a lista autorizada, aplica) a limpeza dos dois artefatos da ingestão "
            "da Cito: luta fantasma e lutador duplicado por desvio de nome de exibição. "
            "A Cito NÃO é consultada em nenhum modo."
        ),
    )
    sub = parser.add_subparsers(dest="operacao", required=True)

    fantasmas = sub.add_parser(
        "fantasmas",
        help="Lutas agendadas da Cito ausentes do card da fonte oficial do próprio evento.",
    )
    fantasmas.add_argument(
        "--eventos",
        nargs="+",
        type=int,
        required=True,
        metavar="EVENT_ID",
        help="Os events.id a medir.",
    )
    fantasmas.add_argument(
        "--apagar",
        nargs="+",
        type=int,
        default=None,
        metavar="BOUT_ID",
        help=(
            "Os bouts.id AUTORIZADOS a remover. Sem a flag, o comando apenas MEDE. A regra "
            "recusa id que não reconheça como fantasma e preserva candidato fora da lista."
        ),
    )
    fantasmas.add_argument(
        "--cache-dir",
        type=Path,
        default=_DEFAULT_CACHE_DIR,
        help="Diretório do cache em disco do payload oficial.",
    )
    fantasmas.add_argument(
        "--fixture-dir",
        type=Path,
        default=None,
        help="Modo OFFLINE: lê este diretório como cache e não toca a rede.",
    )

    duplicatas = sub.add_parser(
        "duplicatas",
        help="Lutadores em duas linhas por apelido/nome do meio infixado ou apóstrofo curvo.",
    )
    duplicatas.add_argument(
        "--mesclar",
        nargs="*",
        type=int,
        default=None,
        metavar="DUPLICATE_ID",
        help=(
            "Os fighters.id das DUPLICATAS autorizadas a absorver. Sem a flag, o comando apenas "
            "MEDE. O plano decide qual linha sobrevive e recusa id que não reconheça."
        ),
    )
    return parser.parse_args(argv)


def _main_ghosts(args: argparse.Namespace) -> None:
    """Mede (e, com ``--apagar``, remove) as lutas fantasmas dos eventos pedidos."""
    offline = args.fixture_dir is not None
    cache = OfficialEventCache(args.fixture_dir if offline else args.cache_dir)
    load_official = _official_loader(cache, None if offline else UfcOfficialClient())

    with SessionLocal() as session:
        plano = plan_ghost_bouts(session, args.eventos, load_official)
        logger.info(
            "Fantasmas: %d candidata(s) em %d evento(s); %d evento(s) sem card oficial. "
            "aplicado=%s",
            len(plano.candidates),
            len(args.eventos),
            len(plano.events_without_official_card),
            "não (modo medição)" if args.apagar is None else "sim",
        )
        for candidato in plano.candidates:
            logger.info(
                "  evento %d, luta %d: %s",
                candidato.event_id,
                candidato.bout_id,
                " x ".join(candidato.fighter_names),
            )
        if args.apagar is None:
            return
        try:
            delete_ghost_bouts(session, args.apagar, plan=plano)
        except CleanupRefusedError as exc:
            logger.error("Remoção recusada: %s", exc)
            sys.exit(1)
        session.commit()


def _main_duplicates(args: argparse.Namespace) -> None:
    """Mede (e, com ``--mesclar``, aplica) a mesclagem dos pares de lutador duplicado."""
    with SessionLocal() as session:
        plano = plan_alias_duplicates(session)
        logger.info(
            "Duplicatas por alias de exibição: %d par(es); %d indeciso(s). aplicado=%s",
            len(plano.pairs),
            len(plano.undecided),
            "não (modo medição)" if args.mesclar is None else "sim",
        )
        for par in plano.pairs:
            logger.info(
                "  %r (id %d) -> %r (id %d)",
                par.duplicate_name,
                par.duplicate_id,
                par.target_name,
                par.target_id,
            )
        for id_a, id_b in plano.undecided:
            logger.warning(
                "  INDECISO: os ids %d e %d são alias um do outro e nenhum tem data de "
                "nascimento; qual sobrevive é decisão humana.",
                id_a,
                id_b,
            )
        if args.mesclar is None:
            return
        try:
            relatorios = merge_alias_duplicates(session, args.mesclar, plan=plano)
        except CleanupRefusedError as exc:
            logger.error("Mesclagem recusada: %s", exc)
            sys.exit(1)
        invalidate_asof_cache(session, (relatorio.target_id for relatorio in relatorios))
        session.commit()


def main(argv: Sequence[str] | None = None) -> None:
    """``python -m ingestion.cleanup_cito_artifacts {fantasmas|duplicatas} [...]``.

    **Default é medir** nos dois modos: lê, planeja, loga e sai sem escrever nada -- é esse
    número que o relatório de implementação confronta com a medição feita antes. Aplicar exige a
    lista de ids autorizados, e a regra recusa o que não reconhecer, abortando com
    ``sys.exit(1)`` sem escrever.

    A ordem recomendada é ``duplicatas`` **antes** de ``fantasmas`` (ver o docstring do módulo):
    é a mesclagem que faz a luta real parar de parecer fantasma.
    """
    logging.basicConfig(level=logging.INFO)
    args = _parse_args(argv)
    if args.operacao == "fantasmas":
        _main_ghosts(args)
        return
    _main_duplicates(args)


if __name__ == "__main__":
    main()
