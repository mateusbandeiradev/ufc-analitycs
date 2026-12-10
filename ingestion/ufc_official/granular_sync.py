"""Escritor do granular da fonte oficial: totais por canto e round-a-round (correção da SPEC 012).

Terceiro defeito que o humano relatou usando a feature: "tem esse evento e o do dia 10/10 que não
foram ingeridos". Medido no acervo inteiro em 2026-10-16: **seis** eventos (802 a 807) têm luta
realizada, desfecho promovido pela sincronização e **zero** estatística -- nenhum total em
``bout_fighters``, nenhuma linha em ``bout_fighter_rounds``. Não há população oculta: são
exatamente esses seis.

A causa era um **leitor sem escritor**. ``UfcOfficialClient.fetch_fight_granular`` existe desde a
SPEC 008 e ``ingestion.ufc_official.granular_measurement`` **mede** o granular declarando no
próprio docstring que nunca escreve. Quem escrevia era só a Cito
(``upsert_bout_fighter_totals`` no ``gap_sync`` e ``upsert_bout_fighter_rounds`` no
``backfill_rounds``), e o portão dela (``select_gap_events``) descarta evento já persistido --
descarte que é o que torna o rerun gratuito em quota (CA-04 do M6) e, ao mesmo tempo, o que
deixou estes seis eventos sem rota de volta. Este módulo não mexe naquele portão: dá escritor ao
caminho da **autoridade**.

Autoridade, não substituta (ADR 0007)
-------------------------------------
A ADR 0007 já decidiu, por medição de custo zero, que a API JSON oficial da UFC é a autoridade do
granular round-a-round de ``OFFICIAL_WINDOW_START`` (2010-03-21) em diante: concordância **total**
com o que a Cito havia gravado, cobertura maior, gratuita e sem autenticação. O que faltava era
quem gravasse -- e a restrição 2 da própria ADR já dizia qual seria a chave (``(bout_fighter_id,
round)``, a mesma de ``uq_bout_fighter_round``).

Custo: zero quota, e não por acaso
----------------------------------
Este módulo **não importa nada de** ``ingestion.cito`` -- propriedade que o
``granular_measurement`` já registrava e que um teste-guarda mantém executável. Uma consulta ao
endpoint de luta por luta incompleta, todas gratuitas. Sem ``CallBudget``, sem
``--confirmar-gasto-de-quota``: a ausência do gate é deliberada, como em todo o pacote.

Em que os dois portões estão chaveados -- a pergunta que importa
----------------------------------------------------------------
Esta sessão fechou um padrão de **quatro**, e os quatro são o mesmo erro: ``get_or_fetch``
perguntava "tenho **arquivo**?" quando a necessidade era "tenho **registro definitivo**?";
``promote_event_bouts`` perguntava "a **linha** existe?" quando a necessidade era "o **card** está
completo?"; ``select_gap_events`` pergunta "**conheço** o evento?" quando a necessidade é "tenho
os **dados** do evento?"; e o quarto nasceu **aqui dentro**, na primeira versão de
``select_events_missing_granular``, que perguntava "este **evento** tem algum total?" quando a
necessidade é "toda luta realizada tem o seu?" (ver o docstring dela). Sempre um portão chaveado
em **existência** quando a necessidade é **completude** -- inclusive dentro da correção dos
outros três.

Os dois portões deste módulo, e os trabalhos diferentes que fazem:

- **gate**, por luta (``incomplete_bouts``): o canto tem round-a-round **e** nenhum dos 22 totais
  nulo? Um gate que perguntasse "esta luta tem alguma estatística?" veria os totais e deixaria o
  round-a-round fora para sempre -- que é exatamente o grão de onde saem as features do M5.
- **escopo**, por evento (``select_events_missing_granular``): este evento tem alguma luta
  realizada sem **nenhum** total? É o escopo do defeito, mais estreito que o gate de propósito --
  o que o separa da **migração** da ADR 0007 (6.911 lutas com total e sem round-a-round) é
  justamente o "nenhum".

O que este módulo NÃO faz
-------------------------
- **Não sobrescreve total já preenchido.** É backfill: grava só onde está nulo, como
  ``cito.backfill_rounds.fill_bout_fighter_totals`` e ``ufc_official.anthropometry``. Divergência
  contra valor presente não é escrita (a ADR 0007 decidiu autoridade para a tabela de rounds, não
  licença para reescrever o que outra linhagem já gravou -- isso é a **migração**, fora do escopo).
- **Não muda ``source``.** As linhas de ``bout_fighters`` já existem (criadas pela Cito ou pela
  inserção de card), então preenchê-las é backfill e elas **mantêm** o ``source`` que têm --
  ``source`` é a origem da LINHA, não do campo (CLAUDE.md). As linhas de ``bout_fighter_rounds``
  são **novas** e nascem com ``source="ufc_official"``. Nunca valor composto (``"cito+ufc"``):
  consumidores reais comparam por igualdade.
- **Não insere luta, não insere canto, não cria lutador.** Quem fecha o card é
  ``ufc_official.card_sync``; quem promove o desfecho é ``ufc_official.promotion``. Luta sem
  contraparte no card da fonte é reportada, nunca escrita.
- **Não toca luta agendada.** Estatística é de luta **realizada** (M9, RF-07): o filtro é
  ``status == COMPLETED``, o mesmo de ``granular_measurement.load_persisted_lines``. Luta que
  aconteceu mas segue ``scheduled`` é problema da promoção, que roda antes.
- **Não escreve zero no lugar de ausência.** Luta sem granular publicado (``FightStats`` e
  ``RoundStats`` presentes e **vazios**) não produz linha nenhuma.
- **Não cacheia payload de luta.** O ``OfficialEventCache`` existe porque a varredura de ~1.300
  ids de evento é caríssima em tempo; aqui são ~12 consultas gratuitas por evento, e o gate de
  completude já torna o rerun livre de busca. Um cache a mais seria um terceiro portão chaveado
  em existência de arquivo -- exatamente a lição que esta SPEC acabou de pagar.

O leitor é reusado, não reimplementado
--------------------------------------
``MEASURED_FIELDS``, ``GranularLine`` e ``extract_official_lines`` vêm de
``granular_measurement``. O acoplamento é **load-bearing**: o escritor grava exatamente os campos
que a medição da ADR 0007 validou em 100%, e não há uma segunda lista de 22 nomes para divergir
na primeira correção. Segundo callsite promove o que existe como está -- o mesmo movimento que o
projeto já fez com ``enforce_human_gate``, ``load_existing_fighters`` e ``scheduled_bouts_by_name``.
Que o módulo de origem seja de medição não o torna impróprio: aquelas três funções são o
**leitor** da fonte, puras, e a medição foi apenas a primeira a precisar dele.

Uso
---
``uv run python -m ingestion.ufc_official.granular_sync [--event-id N ...] [--cache-dir DIR]``
"""

from __future__ import annotations

import argparse
import logging
import operator
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from enum import StrEnum
from functools import reduce
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutStatus
from apps.bouts.models import Bout, BoutFighter, BoutFighterRound
from apps.events.models import Event
from apps.fighters.models import Fighter
from ingestion.ufc_official import OFFICIAL_WINDOW_START
from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.client import UfcOfficialClient
from ingestion.ufc_official.dto import UfcOfficialEvent, UfcOfficialFightGranular
from ingestion.ufc_official.granular_measurement import (
    MEASURED_FIELDS,
    GranularLine,
    extract_official_lines,
)
from ingestion.ufc_official.promotion import (
    ScheduledBout,
    fights_by_name_key,
    load_official_event,
    match_persisted_fight,
    normalized_source_name,
    persisted_corners,
    ufc_ids_in_acervo,
)
from mma_analytics.db import SessionLocal

logger = logging.getLogger(__name__)

# ``source`` das linhas que **este** módulo cria (as de ``bout_fighter_rounds``). O mesmo valor
# que ``card_sync`` usa para esta fonte e que ``apps.events.services.SourceUsed`` já nomeia.
# Nunca composto: ``source`` é a origem da LINHA, e consumidores reais comparam por igualdade.
SOURCE = "ufc_official"

# Diretório default do cache em disco do payload de **evento** -- o mesmo da descoberta, da
# antropometria e da promoção. Payload de **luta** não é cacheado (ver o docstring do módulo).
_DEFAULT_CACHE_DIR = Path(".cache") / "ufc_official"


class GranularSkipReason(StrEnum):
    """Por que o granular de uma luta **não** foi escrito.

    Motivos separados, nunca num balde só: cada um pede uma ação diferente de quem lê o log.
    ``UNMATCHED_BOUT`` pede comparar a grafia do card persistido com a da fonte (ou rodar
    ``card_sync``); ``NO_OFFICIAL_STATS`` é ausência legítima e não pede nada;
    ``UNMATCHED_CORNER`` e ``AMBIGUOUS_CORNER`` pedem olhar o acervo, porque são as duas formas
    de "o nome não decide qual canto é qual".
    """

    UNMATCHED_BOUT = "unmatched_bout"
    NO_OFFICIAL_STATS = "no_official_stats"
    UNMATCHED_CORNER = "unmatched_corner"
    AMBIGUOUS_CORNER = "ambiguous_corner"


@dataclass(frozen=True)
class IncompleteBout:
    """Uma luta realizada cujo granular está **incompleto** -- o que o gate devolve.

    ``corners`` é ``{nome normalizado -> bout_fighters.id}``: a chave principal do casamento
    com a luta publicada. ``corners_by_ufc_id`` completa quando o nome diverge e o canto tem o
    identificador da fonte -- o mesmo casamento de ``promotion.match_persisted_fight``.

    ``ambiguous`` marca os dois cantos da mesma luta colapsando no mesmo nome normalizado --
    acontece quando o acervo tem duas linhas de ``fighters`` com a mesma chave de nome. Nesse
    caso ``corners`` tem uma entrada só e não há como dizer qual canto recebe qual estatística,
    então nada é escrito. Separado de "o nome não existe no card" de propósito: as causas são
    diferentes e as ações também.
    """

    bout_id: int
    corners: Mapping[str, int]
    ambiguous: bool
    corners_by_ufc_id: Mapping[str, int] = dataclass_field(default_factory=dict)
    """``{ufc_fighter_id -> bout_fighters.id}`` dos cantos com o identificador da fonte."""


@dataclass(frozen=True)
class GranularSyncReport:
    """O que a escrita fez num evento -- e o que recusou, nomeado.

    ``bouts_filled`` são os ``bouts.id`` que de fato receberam algo (total preenchido ou round
    inserido), não os considerados: é por ele que "a segunda execução não escreveu nada" se
    observa sem reconsultar o banco.

    ``fights_consulted`` é o que torna o gate observável. Sem ele, "card completo não busca
    nada" ficaria afirmado e não demonstrado -- o efeito no banco é o mesmo com ou sem a busca.
    """

    event_id: int
    bouts_filled: tuple[int, ...]
    totals_filled: int
    rounds_inserted: int
    fights_consulted: int
    skipped: tuple[tuple[int, GranularSkipReason], ...]


def incomplete_bouts(session: Session, event_id: int) -> list[IncompleteBout]:
    """As lutas **realizadas** do evento cujo granular está incompleto. Consulta pura.

    Completo é: todo canto com ao menos uma linha de ``bout_fighter_rounds`` **e** nenhum dos 22
    campos de ``MEASURED_FIELDS`` nulo nos totais. Uma luta entra na lista se **algum** canto
    dela está incompleto -- os dois cantos vêm juntos porque a consulta à fonte é por luta, e
    casar a luta exige o par de nomes inteiro.

    ``status == COMPLETED`` é o filtro de "luta realizada" (M9, RF-07), o mesmo de
    ``granular_measurement.load_persisted_lines``. Luta agendada não tem estatística a receber, e
    se a fonte já publicou o desfecho dela, quem promove é ``promotion.promote_event_bouts``.

    Uma consulta só: os cantos do evento com a contagem de rounds de cada um. A ordem é
    ``(bout_id, bout_fighter_id)`` para que a execução seja determinística.
    """
    rows = session.execute(
        select(
            BoutFighter,
            Fighter.name_normalized,
            Fighter.ufc_fighter_id,
            func.count(BoutFighterRound.id),
        )
        .join(Bout, Bout.id == BoutFighter.bout_id)
        .join(Fighter, Fighter.id == BoutFighter.fighter_id)
        .outerjoin(BoutFighterRound, BoutFighterRound.bout_fighter_id == BoutFighter.id)
        .where(Bout.event_id == event_id, Bout.status == BoutStatus.COMPLETED)
        .group_by(BoutFighter.id, Fighter.name_normalized, Fighter.ufc_fighter_id)
        .order_by(BoutFighter.bout_id, BoutFighter.id)
    ).all()

    cantos_por_luta: dict[int, dict[str, int]] = {}
    ids_por_luta: dict[int, dict[str, int]] = {}
    colapsados: set[int] = set()
    incompletas: set[int] = set()
    for corner, name_normalized, ufc_fighter_id, rounds in rows:
        if ufc_fighter_id is not None:
            ids_por_luta.setdefault(corner.bout_id, {})[ufc_fighter_id] = corner.id
        cantos = cantos_por_luta.setdefault(corner.bout_id, {})
        if name_normalized in cantos:
            colapsados.add(corner.bout_id)
        cantos[name_normalized] = corner.id
        if not _corner_is_complete(corner, rounds):
            incompletas.add(corner.bout_id)

    return [
        IncompleteBout(
            bout_id=bout_id,
            corners=cantos,
            ambiguous=bout_id in colapsados,
            corners_by_ufc_id=ids_por_luta.get(bout_id, {}),
        )
        for bout_id, cantos in cantos_por_luta.items()
        if bout_id in incompletas
    ]


def _corner_is_complete(corner: BoutFighter, rounds: int) -> bool:
    """O canto tem round-a-round e os 22 totais? Qualquer nulo o deixa incompleto.

    A contagem de rounds entra como ``> 0`` e não com um número esperado: a fonte publica tantos
    rounds quanto a luta teve, e exigir cinco reconsultaria para sempre toda finalização no
    primeiro. Quantos rounds a luta teve é dado dela, não parâmetro nosso.
    """
    return rounds > 0 and all(getattr(corner, field) is not None for field in MEASURED_FIELDS)


def sync_event_granular(
    session: Session,
    event_id: int,
    official: UfcOfficialEvent,
    fetch_granular: Callable[[int], UfcOfficialFightGranular],
) -> GranularSyncReport:
    """Escreve o granular oficial nas lutas realizadas e incompletas do evento; **não** comita.

    Idempotente por **estado**, como o resto da ingestão: não há flag "já ingerido". A segunda
    execução encontra tudo completo, devolve o relatório vazio e **não consulta** a fonte.

    ``fetch_granular`` é chamado no máximo uma vez por luta incompleta, e sempre **depois** do
    gate -- é o que torna o custo observável e o rerun livre de busca. Ele é injetado (e não o
    ``UfcOfficialClient``) para que o teste conte as consultas sem simular transporte, mesma
    forma do ``load_official`` lazy de ``promote_event_bouts``.

    A decisão e a escrita são separadas **por luta**: um canto que não casa descarta a luta
    inteira sem ter escrito nada nela. A granularidade é a luta, e não o evento, porque as lutas
    são independentes -- uma grafia divergente numa preliminar não é razão para deixar o card
    inteiro sem estatística, e cada recusa sai nomeada no log.

    O que **não** degrada para recusa: quebra de contrato da fonte. Estatística de um ``FighterId``
    que não está em ``Fighters[]`` da própria luta levanta ``OfficialFighterNotInCardError`` (do
    leitor) e aborta o evento -- é payload internamente inconsistente, não grafia divergente, e o
    SAVEPOINT de ``run_granular_sync`` reverte só aquele evento. Transformá-la em recusa esconderia
    uma mudança de forma atrás de um contador de pulos (RF-10).
    """
    incompletas = incomplete_bouts(session, event_id)
    if not incompletas:
        logger.info(
            "Evento %d: nenhuma luta realizada com granular incompleto; nada a escrever e a "
            "fonte não foi consultada.",
            event_id,
        )
        return GranularSyncReport(
            event_id=event_id,
            bouts_filled=(),
            totals_filled=0,
            rounds_inserted=0,
            fights_consulted=0,
            skipped=(),
        )

    por_chave = fights_by_name_key(official)
    ids_no_acervo = ufc_ids_in_acervo(session, official)
    preenchidas: list[int] = []
    puladas: list[tuple[int, GranularSkipReason]] = []
    totais_preenchidos = 0
    rounds_inseridos = 0
    consultadas = 0

    for luta in incompletas:
        if luta.ambiguous:
            logger.warning(
                "Evento %d, luta %d: os dois cantos colapsam no mesmo nome normalizado (%s); "
                "sem saber qual canto é qual, nada foi escrito -- o desempate é decisão humana.",
                event_id,
                luta.bout_id,
                sorted(luta.corners),
            )
            puladas.append((luta.bout_id, GranularSkipReason.AMBIGUOUS_CORNER))
            continue

        # O mesmo casamento da promoção: nome, depois par de ``ufc_fighter_id``, depois âncora
        # por id + sobrenome. Casar por nome só deixava sem estatística a luta que a promoção
        # já tinha resolvido por identificador (9024 e 9142, 2026-12-10).
        como_agendada = ScheduledBout(
            bout_id=luta.bout_id,
            fighters_by_name=dict(luta.corners),
            fighters_by_ufc_id=dict(luta.corners_by_ufc_id),
        )
        da_fonte = match_persisted_fight(como_agendada, official, por_chave, ids_no_acervo)
        if da_fonte is None:
            logger.warning(
                "Evento %d, luta %d: o par de nomes %s não existe no card da fonte oficial; "
                "grafia divergente, card remontado ou canto faltando -- nada foi escrito.",
                event_id,
                luta.bout_id,
                sorted(luta.corners),
            )
            puladas.append((luta.bout_id, GranularSkipReason.UNMATCHED_BOUT))
            continue

        linhas = extract_official_lines(fetch_granular(da_fonte.fight_id))
        consultadas += 1
        if not linhas:
            logger.info(
                "Evento %d, luta %d (FightId %d): a fonte não publicou estatística desta luta; "
                "ausência permanece ausente, nunca zero.",
                event_id,
                luta.bout_id,
                da_fonte.fight_id,
            )
            puladas.append((luta.bout_id, GranularSkipReason.NO_OFFICIAL_STATS))
            continue

        # Nome da FONTE -> ``bout_fighters.id``: as linhas do granular vêm com o nome da fonte.
        por_id_da_fonte = persisted_corners(como_agendada, da_fonte)
        cantos_da_fonte = {
            normalized_source_name(canto): por_id_da_fonte[canto.fighter_id]
            for canto in da_fonte.fighters
            if canto.fighter_id in por_id_da_fonte
        }
        por_nome: dict[str, list[GranularLine]] = {}
        for linha in linhas:
            por_nome.setdefault(linha.fighter_name_normalized, []).append(linha)
        desconhecidos = sorted(set(por_nome) - set(cantos_da_fonte))
        if desconhecidos:
            logger.warning(
                "Evento %d, luta %d (FightId %d): a fonte tem estatística de %s, que não está "
                "entre os cantos persistidos (%s); nada foi escrito nesta luta -- gravar no "
                "canto errado trocaria os números dos dois lutadores.",
                event_id,
                luta.bout_id,
                da_fonte.fight_id,
                desconhecidos,
                sorted(luta.corners),
            )
            puladas.append((luta.bout_id, GranularSkipReason.UNMATCHED_CORNER))
            continue

        preenchidos_na_luta = 0
        inseridos_na_luta = 0
        for nome, linhas_do_canto in por_nome.items():
            bout_fighter_id = cantos_da_fonte[nome]
            preenchidos_na_luta += _fill_null_totals(session, bout_fighter_id, linhas_do_canto)
            inseridos_na_luta += _insert_missing_rounds(session, bout_fighter_id, linhas_do_canto)

        totais_preenchidos += preenchidos_na_luta
        rounds_inseridos += inseridos_na_luta
        if preenchidos_na_luta or inseridos_na_luta:
            preenchidas.append(luta.bout_id)

    session.flush()
    report = GranularSyncReport(
        event_id=event_id,
        bouts_filled=tuple(preenchidas),
        totals_filled=totais_preenchidos,
        rounds_inserted=rounds_inseridos,
        fights_consulted=consultadas,
        skipped=tuple(puladas),
    )
    _log_report(report, len(incompletas))
    return report


def _fill_null_totals(session: Session, bout_fighter_id: int, lines: Sequence[GranularLine]) -> int:
    """Preenche em ``bout_fighters`` só os 22 campos que estão **nulos**; devolve quantos.

    Nunca sobrescreve valor presente e nunca grava ``None`` por cima de valor: a política é a de
    ``cito.backfill_rounds.fill_bout_fighter_totals`` e de ``ufc_official.anthropometry``, e é o
    que faz o rerun ser no-op. ``bout_fighters.source`` **não** muda -- a linha foi criada por
    outra fonte e ``source`` é a origem da linha, não do campo.

    O total da luta é a linha de ``round=None`` (``FightStats``). Luta cujo granular só tem
    round-a-round não tem total a preencher, e isso é ausência legítima, não erro.
    """
    total = next((line for line in lines if line.round is None), None)
    corner = session.get(BoutFighter, bout_fighter_id)
    if total is None or corner is None:  # pragma: no cover - o gate acabou de devolver o canto
        return 0

    filled = 0
    for field in MEASURED_FIELDS:
        valor = total.values.get(field)
        if valor is None or getattr(corner, field) is not None:
            continue
        setattr(corner, field, valor)
        filled += 1
    return filled


def _insert_missing_rounds(
    session: Session, bout_fighter_id: int, lines: Sequence[GranularLine]
) -> int:
    """Get-or-create long por ``(bout_fighter_id, round)``; ``source="ufc_official"``.

    Idempotente: os rounds já presentes são pulados (``uq_bout_fighter_round`` sustenta a chave
    no banco), que é a restrição 2 da ADR 0007 e a mesma chave do backfill da Cito. Nunca
    pré-agrega: cada round guarda os próprios 22 números.

    Espelha ``cito.backfill_rounds.upsert_bout_fighter_rounds`` (materializa as chaves presentes
    e pula as existentes). A terceira ocorrência da forma existe, mas as duas consomem DTOs
    diferentes -- aquela recebe ``CitoRoundStatLine`` com os splits em tuplas, esta recebe a
    linha já achatada pelo leitor da fonte oficial --, então o que se compartilharia é o laço,
    não o mapeamento.
    """
    existing: set[int] = set(
        session.scalars(
            select(BoutFighterRound.round).where(
                BoutFighterRound.bout_fighter_id == bout_fighter_id
            )
        )
    )
    inserted = 0
    for line in sorted(lines, key=lambda alvo: -1 if alvo.round is None else alvo.round):
        if line.round is None or line.round in existing:
            continue
        session.add(
            BoutFighterRound(
                bout_fighter_id=bout_fighter_id,
                round=line.round,
                source=SOURCE,
                **line.values,
            )
        )
        existing.add(line.round)
        inserted += 1
    return inserted


def _log_report(report: GranularSyncReport, incompletas: int) -> None:
    """Emite o que a escrita fez no evento -- contagens **e** motivos nomeados."""
    logger.info(
        "Evento %d: %d de %d luta(s) incompleta(s) receberam granular da fonte oficial; "
        "%d total(is) preenchido(s), %d round(s) inserido(s) com source=%s; %d consulta(s) "
        "gratuita(s) à fonte.",
        report.event_id,
        len(report.bouts_filled),
        incompletas,
        report.totals_filled,
        report.rounds_inserted,
        SOURCE,
        report.fights_consulted,
    )
    if report.skipped:
        logger.warning(
            "Evento %d: %d luta(s) sem granular escrito -- %s. Nada foi escrito para elas, e "
            "cada uma está nomeada acima.",
            report.event_id,
            len(report.skipped),
            ", ".join(f"{bout_id}: {motivo.value}" for bout_id, motivo in report.skipped),
        )


def select_events_missing_granular(session: Session) -> list[Event]:
    """Os eventos do defeito medido: com **alguma luta realizada sem nenhum total**.

    O grão da pergunta é a **luta**, e isso foi corrigido em 2026-10-16 depois de o defeito
    aparecer rodando. A primeira versão perguntava *"este **evento** tem nenhum total?"* -- e um
    evento que acabou de receber granular sai dessa condição **com uma luta vazia dentro**. Foi o
    que aconteceu no evento 805: o humano alinhou a identidade de uma lutadora, a luta 8982 foi
    promovida a ``completed`` depois da primeira execução, e a execução seguinte reportou "eventos
    processados=0" com a luta vazia no banco.

    Era o **quarto** portão desta linhagem, e o mais irônico: chaveado em **existência** (o evento
    tem algum total?) onde a necessidade é **completude** (toda luta realizada tem o seu?). Os
    três anteriores -- ``get_or_fetch`` ("tenho arquivo?"), ``promote_event_bouts`` ("a linha
    existe?") e ``select_gap_events`` ("conheço o evento?") -- são o mesmo erro, e este nasceu
    dentro da correção deles.

    O que **continua** fora, e é o que mantém o escopo fechado
    ----------------------------------------------------------
    "Luta realizada sem **nenhum** total" não é "luta incompleta". Medido no acervo em 2026-10-16:
    **6.911** lutas realizadas têm os totais e **zero** linhas de ``bout_fighter_rounds`` -- é o
    acervo das eras Kaggle e Cito. Elas têm total, então este predicado não as alcança, e isso é
    deliberado: encher o round-a-round delas é a **migração** que a ADR 0007 põe fora do escopo
    ("a migração dos dados já persistidos está fora do escopo da SPEC 008"), decisão do humano.
    "Evento com alguma luta que o gate considera incompleta" pareceria a correção natural e
    abriria as 6.911 de uma vez. O gate por luta (``incomplete_bouts``) é mais largo de propósito,
    porque opera **dentro** de um evento que já foi escolhido -- inclusive por ``event_ids``, que
    é intenção humana explícita.

    O predicado conta os **22** campos, não um campo-sentinela: ``MEASURED_FIELDS`` é a mesma
    lista que o gate e o escritor usam, então não há um terceiro lugar para divergir. Medido em
    2026-10-16, a formulação exata e a sonda por ``sig_strikes_landed`` **coincidem** no acervo
    (28 lutas, diferença vazia nos dois sentidos); a exata é a escolhida porque é a que a frase
    "sem nenhum total" quer dizer, e porque uma luta com 1 dos 22 preenchidos existir um dia é
    questão de tempo (o backfill da Cito preenche só ``reversals`` e o tempo de controle).

    Dois filtros acompanham, e os dois são sobre a **capacidade de agir** -- não sobre o defeito:

    - ``ufc_event_id`` preenchido: sem ele não há como localizar o evento na fonte, e inventar o
      identificador seria casar no escuro. **Exclui 13 dos 14** eventos com luta vazia hoje,
      incluindo o 765 (2025-11-22, 6 lutas), que está dentro da janela e é lacuna real -- rodar
      ``ingestion.ufc_official.discovery`` (gratuito) o traz para o escopo.
    - ``date >= OFFICIAL_WINDOW_START``: antes de 2010-03-21 as três linhagens trazem o mesmo
      canto fabricado (ADR 0006) e a concordância do granular nunca foi medida ali (consequência
      declarada da ADR 0007). Limitação de fonte, nunca parâmetro de tuning.

    Ordem cronológica estável (``date``, ``id``), para que a execução seja determinística.
    """
    # Soma das 22 contagens: ``0`` significa "nenhum canto desta luta tem nenhum dos 22 totais".
    # ``func.count`` ignora nulo, então a soma é exatamente o número de valores presentes.
    totais_presentes = reduce(
        operator.add, (func.count(getattr(BoutFighter, field)) for field in MEASURED_FIELDS)
    )
    lutas_vazias = (
        select(Bout.event_id.label("event_id"))
        .join(BoutFighter, BoutFighter.bout_id == Bout.id)
        .where(Bout.status == BoutStatus.COMPLETED)
        .group_by(Bout.id)
        .having(totais_presentes == 0)
        .subquery()
    )
    rows = session.execute(
        select(Event)
        .join(lutas_vazias, lutas_vazias.c.event_id == Event.id)
        .where(
            Event.ufc_event_id.is_not(None),
            Event.date >= OFFICIAL_WINDOW_START,
        )
        .group_by(Event.id)
        .order_by(Event.date, Event.id)
    ).scalars()
    return list(rows)


@dataclass(frozen=True)
class GranularSyncSummary:
    """O resumo de uma execução: os relatórios por evento mais os eventos que não deram para agir.

    Guarda os ``reports`` e **deriva** os agregados em vez de carregá-los: o mesmo fato em dois
    lugares divergiria na primeira correção, e cada total aqui é soma de um campo que já está no
    relatório do evento.

    ``events_skipped`` conta o que não chegou a ter relatório -- evento sem ``ufc_event_id`` ou
    anterior à janela da fonte. Não é falha da execução: é ausência de caminho, e o log nomeia
    cada caso.
    """

    reports: tuple[GranularSyncReport, ...]
    events_skipped: int

    @property
    def events_processed(self) -> int:
        return len(self.reports)

    @property
    def bouts_filled(self) -> int:
        return sum(len(report.bouts_filled) for report in self.reports)

    @property
    def totals_filled(self) -> int:
        return sum(report.totals_filled for report in self.reports)

    @property
    def rounds_inserted(self) -> int:
        return sum(report.rounds_inserted for report in self.reports)

    @property
    def fights_consulted(self) -> int:
        return sum(report.fights_consulted for report in self.reports)

    @property
    def skipped(self) -> tuple[tuple[int, int, GranularSkipReason], ...]:
        """``(event_id, bout_id, motivo)`` de toda luta recusada, achatado para o resumo."""
        return tuple(
            (report.event_id, bout_id, motivo)
            for report in self.reports
            for bout_id, motivo in report.skipped
        )


def run_granular_sync(
    session: Session,
    *,
    cache: OfficialEventCache,
    client: UfcOfficialClient,
    event_ids: Sequence[int] | None = None,
) -> GranularSyncSummary:
    """Escreve o granular oficial nos eventos do escopo (ou nos indicados); **não** comita.

    Um **SAVEPOINT por evento** (``session.begin_nested``): uma falha no meio de um evento reverte
    só aquele evento, sem parcial, e o retry é idempotente de graça -- mesma forma de
    ``cito.backfill_rounds.run_backfill_rounds``, e aqui sem quota a proteger no retry.

    ``event_ids`` é intenção humana explícita e **ignora o escopo**: processa o que foi pedido, na
    ordem em que o banco os devolve. A janela da fonte continua valendo -- evento anterior a ela é
    pulado, contado e nomeado no log, nunca tocado (RF-03). Abortar o lote por causa dele puniria
    os eventos que estão dentro.

    O payload de **evento** passa pelo cache com o predicado de durabilidade
    (``load_official_event``), então um card ainda ``Upcoming`` não congela em disco -- o defeito
    que esta SPEC acabou de consertar. O payload de **luta** vem sempre da fonte, e é grátis.
    """
    eventos = (
        select_events_missing_granular(session)
        if event_ids is None
        else list(session.scalars(select(Event).where(Event.id.in_(event_ids)).order_by(Event.id)))
    )
    reports: list[GranularSyncReport] = []
    pulados = 0
    for event in eventos:
        if event.ufc_event_id is None:
            logger.warning(
                "Evento %r (id %d) pulado: sem 'ufc_event_id' persistido, não há como localizá-lo "
                "na fonte oficial. Rode ingestion.ufc_official.discovery antes -- é gratuito.",
                event.name,
                event.id,
            )
            pulados += 1
            continue
        if event.date < OFFICIAL_WINDOW_START:
            logger.warning(
                "Evento %r (id %d, %s) pulado: anterior a %s, a janela em que a fonte oficial é "
                "autoridade do granular (ADR 0006/0007). É limitação de fonte medida, não um "
                "parâmetro -- nada antes dessa data é tocado.",
                event.name,
                event.id,
                event.date,
                OFFICIAL_WINDOW_START,
            )
            pulados += 1
            continue

        with session.begin_nested():
            official = load_official_event(int(event.ufc_event_id), cache=cache, client=client)
            reports.append(
                sync_event_granular(session, event.id, official, client.fetch_fight_granular)
            )

    summary = GranularSyncSummary(reports=tuple(reports), events_skipped=pulados)
    _log_summary(summary)
    return summary


def _log_summary(summary: GranularSyncSummary) -> None:
    """Emite o resumo agregado da execução (``print`` é proibido -- regra ``T20``)."""
    logger.info(
        "Resumo do granular oficial (source=%s): eventos processados=%d; eventos pulados=%d; "
        "lutas preenchidas=%d; totais preenchidos=%d; rounds inseridos=%d; consultas à fonte=%d "
        "(gratuitas, zero quota da Cito); lutas recusadas=%d",
        SOURCE,
        summary.events_processed,
        summary.events_skipped,
        summary.bouts_filled,
        summary.totals_filled,
        summary.rounds_inserted,
        summary.fights_consulted,
        len(summary.skipped),
    )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Interpreta os argumentos de linha de comando do escritor do granular."""
    parser = argparse.ArgumentParser(
        description=(
            "Escreve os totais por canto e o round-a-round da API oficial da UFC nas lutas "
            "realizadas que estão sem granular. Custo zero de quota: a fonte é gratuita e não "
            "autenticada. Sem argumento, processa os eventos com luta realizada e nenhuma "
            "estatística."
        ),
    )
    parser.add_argument(
        "--event-id",
        type=int,
        action="append",
        dest="event_ids",
        help=(
            "Restringe a execução a este 'events.id' (repetível). Ignora o escopo default; a "
            "janela da fonte (2010-03-21) continua valendo."
        ),
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=_DEFAULT_CACHE_DIR,
        help="Diretório do cache em disco do payload de evento (o mesmo da descoberta).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """``python -m ingestion.ufc_official.granular_sync [--event-id N ...] [--cache-dir DIR]``.

    **Sem gate de quota**: o ``--confirmar-gasto-de-quota`` protege o free tier da Cito, e este
    caminho não a toca -- a ausência do gate é deliberada, como em todo o pacote. Commita só no
    sucesso.
    """
    logging.basicConfig(level=logging.INFO)
    args = _parse_args(argv)
    with SessionLocal() as session:
        run_granular_sync(
            session,
            cache=OfficialEventCache(args.cache_dir),
            client=UfcOfficialClient(),
            event_ids=args.event_ids,
        )
        session.commit()


if __name__ == "__main__":
    main()
