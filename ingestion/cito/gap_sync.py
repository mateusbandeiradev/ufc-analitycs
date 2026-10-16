"""Fechamento do gap de 12 meses: eventos novos do catálogo Cito -> base (M6, Slice 06).

O CSV do Kaggle está congelado em setembro de 2025 (ADR 0002): tudo posterior só existe na
Cito. Este módulo é o outro sentido do que a Sprint 007-03 fez -- lá o evento **persistido** era
a âncora e o catálogo dava o identificador; aqui o **catálogo** é a âncora e a base é o destino.
Para cada evento UFC realizado que a base ainda não tem, uma **única** chamada de stats
(``GET /api/v1/ufc/events/{slug}/stats``) traz o card, o resultado, os totais por canto e o
round-a-round, e tudo é persistido numa transação só, com ``source="cito"``.

Invariantes
-----------
- **Descoberta antes do fetch**: o evento já persistido é descartado em ``select_gap_events``,
  antes de qualquer chamada -- é o que torna o rerun gratuito em quota (CA-04).
- **Uma chamada por evento**: os quatro blocos vêm juntos; a chamada de perfil
  (``GET /fighters/{slug}``) é gasta **apenas** para desempatar ambiguidade de entity
  resolution (RF-13), nunca em lote.
- **SAVEPOINT por evento** (``session.begin_nested``): falha no meio -- ambiguidade
  irresolvível, estouro de quota -- reverte só aquele evento; os anteriores permanecem.
- **Idempotência por chave natural** em todos os níveis, reusando o M1 (``upsert_event``,
  ``upsert_bout``) e o M5 (``upsert_bout_fighter_rounds``).
- **Entity resolution do M1** (``resolve_or_create_fighter``): nome normalizado + DOB como
  desempate, ambiguidade **falha alto** antes de qualquer insert -- nunca duplica em silêncio.
- **Filtro de promoção por exclusão** (``is_ufc_catalog_item``, Sprint 007-03), nunca por
  prefixo de slug: 'cryptocom-ufc-331' é UFC e 'road-to-ufc-...' não é.
- **Gate humano antes da rede real** (``ingestion.cito.gate``) e ``CallBudget`` com teto.

A lógica testável opera sobre a ``Session`` recebida (transacional nos testes); ``main`` é fino:
gate -> teto -> cliente + cache -> ``run_gap_sync`` -> commit só no sucesso. Toda a suíte roda em
modo fixture -- zero rede real.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import TypeVar
from urllib.parse import unquote

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutStatus, Corner
from apps.bouts.models import Bout, BoutFighter
from apps.events.models import Event
from apps.fighters.models import Fighter
from ingestion.cito.backfill_rounds import fill_bout_context, upsert_bout_fighter_rounds
from ingestion.cito.cache import CatalogPageCache, EventStatsCache
from ingestion.cito.client import (
    CATALOG_PAGE_LIMIT,
    CallBudget,
    CitoClient,
    QuotaExceededError,
    build_cito_client,
)
from ingestion.cito.dto import (
    CitoBout,
    CitoBoutBlock,
    CitoBoutFighterRef,
    CitoBoutStatLine,
    CitoCatalogItem,
    CitoCorner,
    CitoEvent,
    CitoEventStats,
    CitoFighter,
    CitoRoundStatLine,
)
from ingestion.cito.gate import HumanGateNotConfirmedError, enforce_human_gate
from ingestion.cito.matching import is_ufc_catalog_item
from ingestion.entity_resolution import AmbiguousFighterMatchError, match_fighter_id_by_age
from ingestion.incremental import (
    BoutCore,
    TableDelta,
    is_known_method_token,
    load_existing_fighters,
    map_bout_core,
    resolve_call_budget,
    resolve_or_create_fighter,
    upsert_bout,
    upsert_event,
)
from ingestion.normalize import normalize_event_name, normalize_name
from ingestion.ufc_official import OFFICIAL_WINDOW_START
from mma_analytics.db import SessionLocal

# Linhas de stat compartilham a forma (``CitoRoundStatLine`` estende ``CitoBoutStatLine``): o
# agrupamento por luta é o mesmo para totais e rounds, e o TypeVar preserva o tipo concreto.
CitoBoutStatLineT = TypeVar("CitoBoutStatLineT", bound=CitoBoutStatLine)

logger = logging.getLogger(__name__)

SOURCE = "cito"


# POR QUE O CANTO NÃO VEM DO CAMPO `corner` -- não "conserte" isto de volta para o campo.
#
# O `corner` de ``bouts[].fighters[]`` é o **desfecho**, não o canto de caminhada: é a posição no
# array (índice 0 -> `blue`, índice 1 -> `red`, em 1.933 de 1.933 lutas do cache), e o array vem
# com o perdedor primeiro. Medido em 2026-09-01 sobre 157 payloads de stats: entre 1.888 lutas
# decididas o vencedor está em `red` em **1.882 (99,7%)**. A nossa própria base do Kaggle mede
# **64,6%**, que é a taxa real do UFC -- 99,7% é impossível. Contra o canto verdadeiro do Kaggle,
# o campo acerta 289 de 513 (**56,3%**): mal supera cara-ou-coroa.
#
# Persistir aquele rótulo era gravar dado falso numa coluna com significado no mundo real, e
# pior: o alvo do modelo É o canto (``analysis.dataset`` treina ``target_winner_corner`` e
# ``ingestion.features.matchup.pivot_corners`` monta o lado A pelo vermelho). Com o rótulo da
# Cito, o alvo ficava fixo em `red` para toda luta vinda dela, e qualquer feature que
# distinguisse vencedor de perdedor virava perfeitamente preditiva -- vazamento de rótulo.
#
# O CANTO REAL EXISTE, na URL da arte oficial do card (``art_side``, abaixo). Quando ela não o
# entrega, o canto é **atribuído** pela ordem lexicográfica do nome normalizado do par
# (``assign_deterministic_corners``, desempate por ``fighter_id``): o vencedor cai no vermelho em
# ~50% dos casos, o que é ruído, não viés. ``assign_corners`` é o porteiro dessa decisão e
# devolve a procedência (``CornerOrigin``) para que o resumo a reporte.
#
# A LIÇÃO, que custou uma iteração: **ser independente do resultado não basta; o critério tem de
# ser independente da FONTE.** A primeira versão ordenava por ``fighter_id`` e era, sim,
# independente do resultado (46,8% de vitórias do vermelho, medido). Mas os ids do seed vão até
# 2.611 e os criados pela ingestão começam em 2.640, então todo lutador **inédito** perdia a
# comparação e caía no azul -- 133 de 133 no lote real. Isso não era canto neutro: era um
# marcador de "estreante na base" disfarçado de canto, e enviesava as features (o
# ``layoff_days_diff`` médio dava +57,8 nas lutas da Cito contra -11,7 nas do Kaggle). O nome
# normalizado não sabe nem quem venceu nem quem é novo.


class GapSyncError(Exception):
    """Falha no fechamento do gap que não pode degradar em silêncio (payload inconsistente)."""


class GapAmbiguityError(GapSyncError, AmbiguousFighterMatchError):
    """Ambiguidade de entity resolution num evento do gap, carregando a quota já gasta nele.

    Herda de ``AmbiguousFighterMatchError`` de propósito: quem só quer saber que a resolução
    ficou ambígua continua capturando a exceção do M1, sem conhecer este módulo. O que ela
    acrescenta é o **custo**: um evento pulado ainda consumiu a chamada de stats e as de
    desempate, e um resumo que as descartasse reportaria consumo menor que o real -- o oposto
    do que um teto de quota precisa.
    """

    def __init__(self, message: str, *, stats_calls_used: int, profile_calls_used: int) -> None:
        super().__init__(message)
        self.stats_calls_used = stats_calls_used
        self.profile_calls_used = profile_calls_used


# Status do catálogo que marca um evento já realizado. Um evento 'scheduled' não tem resultado
# nem stats: buscá-lo gastaria quota para gravar um card sem desfecho.
_COMPLETED = "completed"


def _persisted_event_keys(session: Session) -> tuple[set[str], set[tuple[str, date]]]:
    """Fotografa o que a base já tem: os ``cito_slug`` e as chaves naturais (nome, data).

    Duas chaves porque nenhuma sozinha basta. O ``cito_slug`` é o identificador exato e casa
    mesmo quando o nome persistido do seed diverge do título do catálogo; a chave natural
    ``(normalize_event_name(name), date)`` cobre o evento persistido **sem** identificador
    (ingerido antes da sincronização de catálogo), que só o nome desmascara. Reusa a
    normalização de nome de evento da Sprint 007-03, que também neutraliza a pontuação
    ('UFC 319: Du Plessis vs. Chimaev' -> 'ufc 319 du plessis vs chimaev').
    """
    slugs: set[str] = set()
    keys: set[tuple[str, date]] = set()
    for name, event_date, cito_slug in session.execute(
        select(Event.name, Event.date, Event.cito_slug)
    ):
        keys.add((normalize_event_name(name), event_date))
        if cito_slug is not None:
            slugs.add(cito_slug)
    return slugs, keys


def latest_persisted_event_date(session: Session) -> date | None:
    """Data do evento mais recente já persistido; base vazia -> ``None`` (sem corte inferior)."""
    return session.scalar(select(Event.date).order_by(Event.date.desc()).limit(1))


def gap_window_events(
    catalog: Sequence[CitoCatalogItem],
    *,
    cutoff: date | None,
    today: date,
) -> list[CitoCatalogItem]:
    """Eventos UFC **realizados** do catálogo na janela ``[cutoff, today]``, em ordem estável.

    Descarta promoção fora do escopo (``is_ufc_catalog_item`` -- DWCS e Road to UFC, filtro por
    exclusão de marcadores da Sprint 007-03), evento ainda não realizado (status diferente de
    'completed' ou data futura -- não tem resultado nem stats a buscar) e evento anterior ao
    corte (preenchê-lo seria backfill histórico, não fechamento de gap). O corte é **inclusive**
    para não perder um card do mesmo dia do último persistido.

    Função pura: não toca o banco. É o **denominador** do resumo -- o que a base deveria ter na
    janela --, do qual o já persistido é descontado em ``select_gap_events``.
    """
    window = [
        item
        for item in catalog
        if is_ufc_catalog_item(item)
        and item.status == _COMPLETED
        and (cutoff is None or item.local_date >= cutoff)
        and item.local_date <= today
    ]
    window.sort(key=lambda item: (item.local_date, item.slug))
    return window


def select_gap_events(
    session: Session,
    catalog: Sequence[CitoCatalogItem],
    *,
    today: date,
    cutoff: date | None = None,
) -> list[CitoCatalogItem]:
    """Eventos da janela do gap que a base **ainda não tem**, em ordem cronológica estável.

    Sobre ``gap_window_events``, descarta o que já está persistido -- pelo ``cito_slug`` do
    catálogo ou pela chave natural ``(nome normalizado, data)``. É esse descarte, acontecendo
    **antes** de qualquer fetch, que torna o rerun gratuito em quota (CA-04).

    O ``cutoff`` default é o último evento persistido; informá-lo reabre a janela para trás, o
    que é o único jeito de reencontrar um evento **pulado** (ao fechar o gap à frente dele, ele
    fica atrás do corte). Reabrir não reingere nada: o descarte do já persistido continua valendo.

    A ``today`` entra por parâmetro (determinismo no teste; ``date.today()`` é proibido pela
    regra DTZ011 do ruff). Leitura pura: não escreve nada.
    """
    if cutoff is None:
        cutoff = latest_persisted_event_date(session)
    persisted_slugs, persisted_keys = _persisted_event_keys(session)

    selected = [
        item
        for item in gap_window_events(catalog, cutoff=cutoff, today=today)
        if item.slug not in persisted_slugs
        and (normalize_event_name(item.title), item.local_date) not in persisted_keys
    ]
    logger.info(
        "Descoberta do gap: %d eventos UFC ausentes entre %s e %s (catálogo com %d itens).",
        len(selected),
        cutoff,
        today,
        len(catalog),
    )
    return selected


# --------------------------------------------------------------------------- #
# Mapeadores puros do payload de stats -> DTOs do M1.
#
# São a ÚNICA fronteira deste módulo que conhece a forma do payload estendido (ADR 0005): o
# resto fala apenas os DTOs do M1, o que permite reusar ``map_bout_core``, ``upsert_bout`` e
# ``resolve_or_create_fighter`` sem adaptação. Divergiu o contrato, corrige-se só aqui.
# --------------------------------------------------------------------------- #


def _corners_by_side(bout: CitoBoutBlock) -> tuple[CitoBoutFighterRef, CitoBoutFighterRef] | None:
    """Os dois lados da luta, em ordem determinística por slug; card incompleto -> ``None``.

    A ordem é por slug, **não** pelo rótulo ``corner`` do payload, e é apenas um posicionamento
    estável até que os ``fighter_id`` existam: o canto de verdade é atribuído depois, por
    ``assign_deterministic_corners``. O porquê está no comentário "POR QUE O CANTO NÃO VEM DA
    CITO", no topo deste módulo.

    Luta sem exatamente dois cantos distintos é descartada por quem chama -- inventar um
    adversário seria fabricar luta.
    """
    por_slug = {fighter.fighter_slug: fighter for fighter in bout.fighters}
    if len(por_slug) != 2:
        return None
    primeiro, segundo = (por_slug[slug] for slug in sorted(por_slug))
    return primeiro, segundo


def map_bout_blocks(blocks: Sequence[CitoBoutBlock]) -> list[CitoBout]:
    """Traduz blocos ``bouts`` do payload nos ``CitoBout`` do M1 (função pura).

    ``corners[0]`` é o vermelho e ``corners[1]`` o azul -- a convenção do DTO do M1, que
    ``map_bout_core`` e ``upsert_bout`` assumem. Campo de resultado ausente permanece ``None``
    (``map_bout_core`` degrada método nulo para ``NO_CONTEST``); luta cancelada ou sem os dois
    cantos é descartada com aviso, nunca completada por chute.

    O parâmetro é a **sequência de blocos**, não o ``CitoEventStats`` inteiro, porque o card do
    catálogo com ``includeBouts`` tem exactamente a mesma forma (``CitoCatalogItem.bouts``
    reusa ``CitoBoutBlock``, medido em 2026-09-01) -- e porque a regra "luta sem exatamente dois
    cantos distintos é descartada" é **metade da RF-32**. Copiá-la para
    ``ingestion.cito.sync_scheduled`` criaria duas implementações da mesma invariante em módulos
    diferentes, que é a duplicação que mais machuca aqui.
    """
    bouts: list[CitoBout] = []
    for bout in blocks:
        if bout.is_cancelled:
            logger.info("Luta %r cancelada no card; descartada da ingestão.", bout.id)
            continue
        corners = _corners_by_side(bout)
        if corners is None:
            logger.warning(
                "Luta %r sem exatamente um canto vermelho e um azul (%d cantos); descartada.",
                bout.id,
                len(bout.fighters),
            )
            continue
        red, blue = corners
        bouts.append(
            CitoBout(
                bout_id=bout.id,
                corners=(
                    CitoCorner(slug=red.fighter_slug, name=red.fighter_name or red.fighter_slug),
                    CitoCorner(slug=blue.fighter_slug, name=blue.fighter_name or blue.fighter_slug),
                ),
                method=bout.method,
                finish_round=bout.result_round,
                finish_time_seconds=bout.result_time_seconds,
                weight_class=bout.weight_class,
                winner_slug=bout.winner_fighter_slug,
            )
        )
    return bouts


def corner_sort_keys(
    fighters_by_slug: Mapping[str, CitoFighter], fighter_ids: Mapping[str, int]
) -> dict[str, tuple[str, int]]:
    """Chave de ordenação do canto: ``(nome normalizado, fighter_id)`` por slug.

    O nome normalizado é o critério; o ``fighter_id`` só desempata o caso (inexistente na
    prática) de dois homônimos exatos na mesma luta, mantendo a ordem **total** e reprodutível em
    SQL -- é o que permite corrigir linhas já persistidas por UPDATE, sem reingestão.
    """
    return {
        slug: (normalize_name(fighter.name), fighter_ids[slug])
        for slug, fighter in fighters_by_slug.items()
    }


def assign_deterministic_corners(
    bout: CitoBout, sort_keys: Mapping[str, tuple[str, int]]
) -> CitoBout:
    """Reordena os cantos pela chave de ordenação -- o menor nome normalizado vira vermelho.

    É aqui que o canto persistido nasce, e ele **não** vem do payload -- o porquê, e a razão de o
    critério ser o nome e não o ``fighter_id``, estão no comentário "POR QUE O CANTO NÃO VEM DA
    CITO", no topo deste módulo. Como ``corners[0]`` é o
    vermelho por convenção do DTO do
    M1, reordenar o par é tudo que a atribuição precisa -- ``map_bout_core`` e
    ``upsert_bout_fighter_totals`` a seguem sem saber de nada disso.

    O ``winner_slug`` não é tocado, então quem venceu continua saindo do **slug**: reatribuir o
    canto muda em qual lado o vencedor cai, nunca quem ele é.
    """
    primeiro, segundo = bout.corners
    if sort_keys[primeiro.slug] <= sort_keys[segundo.slug]:
        return bout
    return bout.model_copy(update={"corners": (segundo, primeiro)})


# O lado da arte oficial: `_L_` é o canto VERMELHO e `_R_` o AZUL.
#
# MEDIDO em 2026-09-01 contra o canto verdadeiro do Kaggle, nos 25 eventos de 2025 que a base já
# tinha semeados: 306 cantos com sufixo, **305 acertos (99,7%)** -- contra 289 de 513 (56,3%) do
# campo `corner` da própria API. Cobertura por luta: 157 de 279 (**56,3%**) com o lado presente,
# 121 sem sufixo nenhum e 1 conflito (a arte de um dos lados era a do evento anterior).
#
# ISTO É CONVENÇÃO DE NOME DE ARQUIVO, NÃO CONTRATO DE API. Nenhuma documentação da Cito nem da
# UFC promete o padrão, e ele pode sumir sem aviso. Por isso a queda para
# ``assign_deterministic_corners`` é comportamento **esperado**, não erro: canto ausente,
# conflitante ou fora do padrão vira canto atribuído, contado no resumo por ``CornerOrigin``.
# Se o número de `ART` despencar numa execução futura, o padrão mudou -- não há o que consertar
# no código além de reconhecer a nova forma aqui.
#
# SÓ A ARTE DO CARD (``fighters[].imageUrl``) SERVE -- não reative ``profile.imageUrl`` "para
# ganhar cobertura". Ele também traz o sufixo, mas é a arte do evento **mais recente daquele
# atleta**, não desta luta: dá para ver na data embutida na URL. Medido em 2026-09-01, acerta 2
# de 4 quando é a única fonte -- cara-ou-coroa. Mairon Santos ilustra o mecanismo: o perfil dele
# é `SANTOS_MAIRON_R_12-06`, então acerta na luta de dezembro e erra na outra.
#
# E o pior não é a taxa, é a **direção**: ela piora com o tempo. A distância entre "última luta
# do atleta" e "esta luta" só cresce à medida que a base envelhece, então uma validação feita
# hoje não vale para amanhã. Fonte que degrada com o tempo é pior que fonte ruim constante,
# porque a medição que a aprovaria expira em silêncio.
_ART_SIDE_RX = re.compile(r"[_-]([LR])(?![A-Za-z])")

_RED_SIDE = "L"
_BLUE_SIDE = "R"


class CornerOrigin(StrEnum):
    """De onde saiu o canto persistido de uma luta da Cito -- a procedência que o resumo reporta.

    Sem isto, ninguém consegue avaliar depois o impacto no modelo: ``bout_fighters.source`` é
    ``"cito"`` nas três situações e não distingue canto real de canto atribuído. Conflito e
    ausência são contados **separados** de propósito: os dois caem no mesmo fallback, mas um
    conflito crescente é sinal de que a convenção da arte mudou.
    """

    ART = "art"
    ASSIGNED_NO_ART = "assigned_no_art"
    ASSIGNED_CONFLICTING_ART = "assigned_conflicting_art"


# Os dois valores de ``CornerOrigin`` que significam "o canto foi atribuído por NÓS", e não
# lido da arte oficial. Dentro da janela da fonte oficial isso é dado provisório: o fallback
# determinístico acerta 39,29% (medido na SPEC 008), pior que cara-ou-coroa.
_ORIGENS_ATRIBUIDAS = (CornerOrigin.ASSIGNED_NO_ART, CornerOrigin.ASSIGNED_CONFLICTING_ART)


def warn_assigned_corners_in_official_window(
    title: str, local_date: date, corner_origins: Mapping[CornerOrigin, int]
) -> None:
    """Avisa alto quando um evento da janela oficial fecha com canto atribuído por nós.

    A Sprint 008-04 aposentou a **precedência** do fallback, não o código dele: ``assign_corners``,
    ``art_side`` e ``assign_deterministic_corners`` continuam aqui, porque a arte é o plano B
    documentado (99,58%) e a fonte oficial pode sair do ar sem aviso. Mas o canto atribuído
    dentro da janela deixa de poder ser a **última palavra** em silêncio: quem ingere um evento
    novo precisa saber, no fim da execução, que ficou dado provisório para corrigir.

    Antes de ``OFFICIAL_WINDOW_START`` o aviso não é emitido -- ali a fonte oficial traz o mesmo
    canto fabricado das outras duas (ADR 0006) e mandar rodá-la seria conselho errado.
    """
    atribuidos = sum(corner_origins.get(origem, 0) for origem in _ORIGENS_ATRIBUIDAS)
    if atribuidos == 0 or local_date < OFFICIAL_WINDOW_START:
        return
    logger.warning(
        "Evento %r (%s) ficou com %d canto(s) atribuído(s) por nós dentro da janela oficial. O "
        "fallback determinístico acerta 39,29%% -- rode "
        "'python -m ingestion.ufc_official.corner --aplicar' para adotar o canto autoritativo.",
        title,
        local_date,
        atribuidos,
    )


def art_side(image_url: str | None) -> str | None:
    """O lado (``"L"``/``"R"``) no nome do arquivo da arte oficial; ausente ou ambíguo -> ``None``.

    O padrão dominante é ``NOME_SOBRENOME_L_08-22.png``, mas a captura real traz variações --
    sufixo no fim sem underscore (``CORTES_ACOSTA_WALDO_L.png``), separado por hífen
    (``STOLTZFUS_DUSTIN-L_05-17.png``), com rótulo extra (``GANE_CIRYL_R_BELT_01-22.png``) e
    percent-encoded. Daí o casamento por separador + letra seguida de não-letra, que reconhece as
    quatro e não confunde o 'L' final de 'CIRYL' com um lado.

    Achado duplicado é tratado como ausência: um nome que traga os dois lados não diz qual é o
    desta luta, e adivinhar é pior que cair no fallback.
    """
    if image_url is None:
        return None
    filename = unquote(image_url.split("?", 1)[0].rsplit("/", 1)[-1])
    sides: set[str] = {match.group(1) for match in _ART_SIDE_RX.finditer(filename)}
    if len(sides) != 1:
        return None
    return sides.pop()


def _art_sides(block: CitoBoutBlock, slugs: tuple[str, str]) -> dict[str, str]:
    """Lados que a arte do card entrega para os dois cantos desta luta (só os que têm)."""
    sides: dict[str, str] = {}
    for fighter in block.fighters:
        if fighter.fighter_slug not in slugs:
            continue
        side = art_side(fighter.image_url)
        if side is not None:
            sides[fighter.fighter_slug] = side
    return sides


def assign_corners(
    bout: CitoBout, block: CitoBoutBlock, sort_keys: Mapping[str, tuple[str, int]]
) -> tuple[CitoBout, CornerOrigin]:
    """Ordena o par pelo canto REAL da arte; sem ele, cai para a atribuição determinística.

    A regra, nesta ordem (a procedência devolvida diz qual ramo decidiu):

    1. os dois lados com sufixos **coerentes** (um ``L``, um ``R``) -> canto real;
    2. **um** lado só com sufixo -> canto real, o outro recebe o oposto (a luta tem dois cantos);
    3. **conflito** (os dois com o mesmo sufixo) -> fallback determinístico;
    4. **nenhum** sufixo -> fallback determinístico.

    Nunca casar no escuro nem "escolher o mais provável": nos ramos 3 e 4 o canto vira ruído
    honesto em vez de dado falso. Como ``corners[0]`` é o vermelho por convenção do DTO do M1,
    ordenar o par é tudo que a decisão precisa -- ``map_bout_core`` e
    ``upsert_bout_fighter_totals`` a seguem sem saber de nada disto. O ``winner_slug`` não é
    tocado: reatribuir o canto muda em qual lado o vencedor cai, nunca quem ele é.
    """
    primeiro, segundo = bout.corners
    sides = _art_sides(block, (primeiro.slug, segundo.slug))
    if not sides:
        return assign_deterministic_corners(bout, sort_keys), CornerOrigin.ASSIGNED_NO_ART
    if len(sides) == 2 and sides[primeiro.slug] == sides[segundo.slug]:
        logger.info(
            "Luta %r com arte conflitante (os dois cantos marcados como %r); canto atribuído.",
            bout.bout_id,
            sides[primeiro.slug],
        )
        return (
            assign_deterministic_corners(bout, sort_keys),
            CornerOrigin.ASSIGNED_CONFLICTING_ART,
        )
    if primeiro.slug in sides:
        primeiro_e_vermelho = sides[primeiro.slug] == _RED_SIDE
    else:
        primeiro_e_vermelho = sides[segundo.slug] == _BLUE_SIDE
    if primeiro_e_vermelho:
        return bout, CornerOrigin.ART
    return bout.model_copy(update={"corners": (segundo, primeiro)}), CornerOrigin.ART


def map_stats_to_event(stats: CitoEventStats) -> CitoEvent:
    """Monta o ``CitoEvent`` do M1 a partir dos blocos ``event`` e ``bouts`` do payload.

    A data é a ``event_date`` **local** do bloco de evento -- a mesma grandeza que o seed
    persistiu em ``events.date`` e a que o slug usa (ADR 0005); a data UTC de ``startsAt``
    divergiria em um dia nos cards noturnos dos EUA.
    """
    return CitoEvent(
        event_id=stats.event.id,
        name=stats.event.title,
        date=stats.event.event_date,
        bouts=map_bout_blocks(stats.bouts),
    )


def corner_profile_to_fighter(fighter: CitoBoutFighterRef) -> CitoFighter:
    """Monta o ``CitoFighter`` do M1 a partir do canto do card (RF-13, zero quota).

    Nome, slug, apelido e cartel vêm do ``profile`` embutido -- é isso que permite criar um
    lutador novo sem gastar uma chamada de perfil. ``date_of_birth``, ``stance``, ``height_cm``
    e ``reach_cm`` ficam ``None``: ausência explícita, não zero inventado; a antropometria não
    entra em lote e a chamada ``GET /fighters/{slug}`` é reservada ao desempate de ambiguidade
    (``resolve_gap_fighters``).

    Sem ``profile``, degrada para o nome do card (``fighter_name``). Sem nome nenhum, levanta
    ``GapSyncError``: derivar o nome do slug ('st-pierre' -> 'St Pierre') colocaria um nome
    inventado na chave de entity resolution, criando a duplicata que ela existe para impedir.
    """
    profile = fighter.profile
    name = profile.name if profile is not None else fighter.fighter_name
    if not name:
        raise GapSyncError(
            f"Canto {fighter.fighter_slug!r} sem nome no payload (nem profile, nem fighterName); "
            "nunca derivar o nome do slug -- isso corromperia a entity resolution."
        )
    record = profile.record if profile is not None else None
    return CitoFighter(
        slug=fighter.fighter_slug,
        name=name,
        nickname=profile.nickname if profile is not None else None,
        date_of_birth=None,
        height_cm=None,
        reach_cm=None,
        stance=None,
        wins=record.wins if record is not None and record.wins is not None else 0,
        losses=record.losses if record is not None and record.losses is not None else 0,
        draws=record.draws if record is not None and record.draws is not None else 0,
    )


def corner_fighters_by_slug(
    bouts: Sequence[CitoBout], blocks: Sequence[CitoBoutBlock]
) -> dict[str, CitoFighter]:
    """Mapa ``slug -> CitoFighter`` de todos os cantos do card (um por lutador, sem repetir).

    Percorre os blocos ``bouts`` do payload -- a única fonte do ``profile`` embutido -- e
    restringe aos slugs das lutas que ``map_bout_blocks`` manteve: um canto de luta cancelada
    não vira lutador novo. Primeira ocorrência vence (o mesmo lutador só aparece uma vez por
    card).

    O parâmetro é a sequência de blocos pelo mesmo motivo de ``map_bout_blocks``: o card do
    catálogo com ``includeBouts`` tem a mesma forma, e é o ``profile`` embutido que permite
    criar um lutador novo com **zero** chamadas de perfil.
    """
    wanted = {corner.slug for bout in bouts for corner in bout.corners}
    fighters: dict[str, CitoFighter] = {}
    for bout in blocks:
        for fighter in bout.fighters:
            if fighter.fighter_slug in wanted and fighter.fighter_slug not in fighters:
                fighters[fighter.fighter_slug] = corner_profile_to_fighter(fighter)
    return fighters


def resolve_gap_fighters(
    session: Session,
    fighters_by_slug: Mapping[str, CitoFighter],
    client: CitoClient,
    *,
    today: date,
) -> tuple[dict[str, int], int]:
    """Mapa ``slug -> fighter_id`` de todos os cantos + nº de chamadas de perfil gastas (RF-13).

    Por slug (em ordem estável): tenta ``resolve_or_create_fighter`` com o ``CitoFighter``
    montado do payload já pago -- **zero** quota. Só quando isso levanta
    ``AmbiguousFighterMatchError`` gasta **uma** chamada ``client.get_fighter(slug)`` e tenta de
    novo. O retry é seguro porque ``match_fighter_id`` falha **antes** de qualquer insert: não há
    parcial a limpar.

    O perfil real devolve ``birthDate`` **nulo** e publica ``age`` (medido em 2026-09-01), então
    a data de nascimento sozinha não fecha o desempate. Quando ela não resolve, a mesma chamada
    -- já paga -- é reaproveitada para o desempate por **idade**
    (``match_fighter_id_by_age``), que compara a idade informada com a calculada do
    ``date_of_birth`` persistido de cada homônimo. Sem unicidade sob essa comparação, propaga:
    nunca duplicar nem mesclar em silêncio.

    O índice de lutadores persistidos é materializado **uma vez** por evento e reusado em todas
    as resoluções (mesmo padrão de ``resolve_event_fighters``, do M1): evita N varreduras da
    tabela e mantém coerente o lutador recém-criado para os cantos seguintes do mesmo card.
    """
    existing = load_existing_fighters(session)
    resolved: dict[str, int] = {}
    profile_calls = 0
    for slug in sorted(fighters_by_slug):
        fighter = fighters_by_slug[slug]
        try:
            resolved[slug] = resolve_or_create_fighter(session, fighter, existing)
        except AmbiguousFighterMatchError:
            logger.warning(
                "Lutador %r (slug %r) ambíguo pelo nome; gastando 1 chamada de perfil para "
                "desempatar pela data de nascimento.",
                fighter.name,
                slug,
            )
            profile_calls += 1
            profile = client.get_fighter(slug)
            try:
                resolved[slug] = resolve_or_create_fighter(session, profile, existing)
            except AmbiguousFighterMatchError as retry_exc:
                # A DOB não fechou (o perfil real costuma trazê-la nula): a MESMA chamada já
                # paga é reaproveitada para o desempate por idade, sem gastar quota nova.
                by_age = match_fighter_id_by_age(profile.name, profile.age, existing, today=today)
                if by_age is not None:
                    resolved[slug] = by_age
                    continue
                # O desempate foi pago e não resolveu: a exceção leva o custo consigo para que o
                # resumo do lote não subestime a quota consumida por um evento pulado.
                raise GapAmbiguityError(
                    str(retry_exc), stats_calls_used=0, profile_calls_used=profile_calls
                ) from retry_exc
    return resolved, profile_calls


# --------------------------------------------------------------------------- #
# Persistência de um evento do gap.
# --------------------------------------------------------------------------- #


def _persisted_event(session: Session, event: CitoEvent) -> Event:
    """Localiza o ``Event`` recém-garantido por ``upsert_event``, pela mesma chave natural.

    Busca escopada pela ``date`` e comparada por ``normalize_name`` -- a chave que
    ``upsert_event`` usa, e que tolera a grafia divergente de um evento vindo de outra fonte.
    Ausência aqui significa que o upsert não fez o que promete: falha alto em vez de seguir com
    um id inventado.
    """
    key = normalize_name(event.name)
    for persisted in session.scalars(select(Event).where(Event.date == event.date)):
        if normalize_name(persisted.name) == key:
            return persisted
    raise GapSyncError(f"Evento {event.name!r} ({event.date}) não encontrado após o upsert.")


def _stamp_cito_identifiers(event: Event, item: CitoCatalogItem) -> None:
    """Carimba ``cito_slug``/``cito_event_id`` do item de catálogo, só quando o valor muda.

    Mesma disciplina de ``sync_catalog._assign_if_changed``: rerun não produz UPDATE.
    """
    if event.cito_slug != item.slug:
        event.cito_slug = item.slug
    if event.cito_event_id != item.id:
        event.cito_event_id = item.id


def _build_bout_fighter(
    bout_id: int, fighter_id: int, corner: Corner, line: CitoBoutStatLine | None
) -> BoutFighter:
    """Monta o canto (``bout_fighters``) com os totais do payload; sem linha, só a participação.

    Os nove splits chegam como tuplas ``(landed, attempted)`` já parseadas na borda; split
    ausente permanece ``None`` -- nunca zero inventado. Um canto **sem** linha de ``boutStats``
    ainda vira linha: a participação na luta é dado do card, e omiti-la deixaria a luta com um
    lado só, quebrando a chave natural order-independent de ``bouts``.
    """
    if line is None:
        return BoutFighter(bout_id=bout_id, fighter_id=fighter_id, corner=corner, source=SOURCE)

    sig_landed, sig_attempted = line.sig_strikes
    total_landed, total_attempted = line.total_strikes
    head_landed, head_attempted = line.head
    body_landed, body_attempted = line.body
    leg_landed, leg_attempted = line.leg
    distance_landed, distance_attempted = line.distance
    clinch_landed, clinch_attempted = line.clinch
    ground_landed, ground_attempted = line.ground
    takedowns_landed, takedowns_attempted = line.takedowns
    return BoutFighter(
        bout_id=bout_id,
        fighter_id=fighter_id,
        corner=corner,
        knockdowns=line.knockdowns,
        sig_strikes_landed=sig_landed,
        sig_strikes_attempted=sig_attempted,
        takedowns_landed=takedowns_landed,
        takedowns_attempted=takedowns_attempted,
        submission_attempts=line.submission_attempts,
        control_time_seconds=line.control_time_seconds,
        total_strikes_landed=total_landed,
        total_strikes_attempted=total_attempted,
        head_landed=head_landed,
        head_attempted=head_attempted,
        body_landed=body_landed,
        body_attempted=body_attempted,
        leg_landed=leg_landed,
        leg_attempted=leg_attempted,
        distance_landed=distance_landed,
        distance_attempted=distance_attempted,
        clinch_landed=clinch_landed,
        clinch_attempted=clinch_attempted,
        ground_landed=ground_landed,
        ground_attempted=ground_attempted,
        reversals=line.reversals,
        source=SOURCE,
    )


def upsert_bout_fighter_totals(
    session: Session,
    bout_id: int,
    corners: Sequence[tuple[str, Corner]],
    lines_by_slug: Mapping[str, CitoBoutStatLine],
    fighter_id_by_slug: Mapping[str, int],
) -> tuple[dict[str, int], int]:
    """Get-or-create long por ``(bout_id, fighter_id)``; devolve ``{slug: bout_fighter_id}``.

    O caminho do M1 (``upsert_bout_fighters``) consome ``CitoBoutStats``, que **não** tem
    ``reversals`` nem os oito splits de golpe -- usá-lo aqui descartaria dado que a mesma
    chamada já trouxe. O mapeamento espelha ``backfill_rounds._build_round`` (mesma forma de
    linha, outra tabela).

    Idempotente: o ``fighter_id`` já presente na luta é reusado, nunca duplicado (a unicidade
    ``uq_bout_fighter`` do M0 sustenta a chave no banco). Os cantos vêm do **card**, não das
    linhas de stat: um canto sem box-score ainda é participante da luta.
    """
    existing: dict[int, int] = dict(
        session.execute(
            select(BoutFighter.fighter_id, BoutFighter.id).where(BoutFighter.bout_id == bout_id)
        )
        .tuples()
        .all()
    )
    resolved: dict[str, int] = {}
    inserted = 0
    for slug, corner in corners:
        fighter_id = fighter_id_by_slug[slug]
        bout_fighter_id = existing.get(fighter_id)
        if bout_fighter_id is None:
            bout_fighter = _build_bout_fighter(bout_id, fighter_id, corner, lines_by_slug.get(slug))
            session.add(bout_fighter)
            session.flush()  # materializa o id para as FKs de bout_fighter_rounds
            bout_fighter_id = bout_fighter.id
            existing[fighter_id] = bout_fighter_id
            inserted += 1
        resolved[slug] = bout_fighter_id
    return resolved, inserted


@dataclass(frozen=True)
class GapEventResult:
    """O que a ingestão de um evento do gap produziu (base do resumo agregado).

    ``bouts_without_outcome`` lista os ``bouts.id`` que a guarda de desfecho pela metade
    **recusou promover**. Guarda os ids, e não uma contagem como ``unmatched_stat_lines``,
    porque a contagem é derivada deles (``len``) e a anomalia aqui é individualmente
    acionável: o número serve para notar, o id serve para investigar a luta que ficou
    agendada -- e carregar os dois campos seria guardar o mesmo fato duas vezes. A
    cardinalidade é limitada pelo card (medido: 6 meias lutas em 1.983), nunca cresce com o
    acervo. Mesma forma do ``without_outcome`` da guarda irmã em
    ``ingestion.cito.outcome_fallback``, e do ``events_ambiguous`` do resumo desta execução.
    """

    event_inserted: int
    bouts: TableDelta
    bout_fighters: TableDelta
    rounds_inserted: int
    fighters_created: int
    profile_calls_used: int
    unmatched_stat_lines: int
    bouts_without_outcome: tuple[int, ...]
    cache_hit: bool
    corner_origins: Mapping[CornerOrigin, int]


def _group_by_bout(
    lines: Sequence[CitoBoutStatLineT],
) -> dict[str, list[CitoBoutStatLineT]]:
    """Agrupa linhas de stat (totais ou rounds) pelo ``bout_id`` da Cito, preservando a ordem."""
    grouped: dict[str, list[CitoBoutStatLineT]] = {}
    for line in lines:
        grouped.setdefault(line.bout_id, []).append(line)
    return grouped


def _reject_unknown_methods(item: CitoCatalogItem, bouts: Sequence[CitoBout]) -> None:
    """Recusa o evento inteiro se algum token de método não tiver tradução conhecida.

    No enriquecimento (M1/M5) um token não previsto degrada para ``NO_CONTEST``, o que é
    conservador porque o desfecho já veio do seed. Aqui a luta está sendo **criada**: degradar
    gravaria o rótulo que o preditivo treina como 'no contest' quando foi uma finalização --
    dado falso, com aparência de dado, exatamente o que o porteiro de contexto de card da Slice
    05 existe para impedir.

    O SAVEPOINT reverte só este evento; acrescentar o token a ``_CITO_METHOD_BY_TOKEN`` e
    reexecutar não custa quota nenhuma, porque o payload já está no cache.
    """
    unknown = sorted(
        {
            bout.method
            for bout in bouts
            if bout.method is not None and not is_known_method_token(bout.method)
        }
    )
    if unknown:
        raise GapSyncError(
            f"Evento {item.slug!r} traz token(s) de método sem tradução conhecida: "
            f"{', '.join(repr(token) for token in unknown)}. Nada foi gravado -- acrescente-os a "
            "ingestion.incremental._CITO_METHOD_BY_TOKEN e reexecute (o cache torna o retry "
            "gratuito). Nunca degradar para NO_CONTEST na criação da luta: o método é o rótulo "
            "do preditivo."
        )


class PromotionOutcome(StrEnum):
    """O que ``_complete_scheduled_bout`` fez com a luta -- as três saídas, nomeadas.

    Substitui o ``bool`` anterior, e a razão é aritmética, não estética: ``False`` significava
    **duas** coisas incompatíveis -- "a luta já estava realizada" (o no-op correto, caminho das
    8.939 lutas do acervo) e "eu recusei promover porque o desfecho veio pela metade" (a
    anomalia). Contar ``not promovido`` contaria o acervo inteiro como anomalia, e é por isso
    que a guarda só sabia avisar: o valor que ela devolvia não distinguia o normal do anômalo.
    """

    PROMOTED = "promoted"
    # Luta ausente ou já ``completed`` -- o no-op correto, não é anomalia.
    NOT_SCHEDULED = "not_scheduled"
    # Desfecho pela metade: mesmo vocabulário do balde ``without_outcome`` da guarda irmã em
    # ``ingestion.cito.outcome_fallback``, porque é a mesma decisão sobre o mesmo dado.
    WITHOUT_OUTCOME = "without_outcome"


def _complete_scheduled_bout(
    session: Session,
    bout_id: int,
    red_fighter_id: int,
    blue_fighter_id: int,
    core: BoutCore,
) -> PromotionOutcome:
    """Grava o desfecho numa luta AGENDADA e a promove a ``completed``; diz o que fez.

    É a transição que faltava a partir do M9: a Slice 04 escreve a luta **antes** de ela
    acontecer, e ``upsert_bout`` -- correto para o M1, onde toda luta persistida já tinha
    desfecho -- devolve o id existente e sai. Sem este passo a luta ficaria congelada com
    ``method`` nulo para sempre, invisível às features e ao histórico do lutador.

    **No-op em luta já realizada**: o desfecho é do seed, e trocar a fonte da verdade do
    resultado em silêncio corromperia o rótulo que o modelo treina -- mesma regra que
    ``fill_bout_context`` aplica a ``method``/``winner_id``.

    **Desfecho pela metade não promove.** ``BoutCore`` declara ``round`` e
    ``ending_time_seconds`` como opcionais, então sem esta guarda a luta virava ``completed`` com
    campo nulo -- sem erro, sem log e sem teste. É o **mesmo** defeito que a revisão da SPEC 012
    pegou em ``ingestion.cito.outcome_fallback``, e a mesma solução: a luta é **pulada com
    aviso**, nunca levantada. Levantar reverteria o SAVEPOINT do evento inteiro e descartaria as
    lutas que entraram corretas, custo que a ausência de dado não justifica; o que não se admite
    é calar.

    Avisar, porém, não bastava: a recusa volta como ``PromotionOutcome.WITHOUT_OUTCOME`` para
    que o chamador a **conte** em ``GapEventResult.bouts_without_outcome`` -- um ``logger.warning``
    sozinho é a forma do defeito mais caro do projeto ("o log avisava, ninguém leu"), e das três
    guardas desta família esta era a única que dependia de alguém ler.

    A guarda por round/tempo cobre as **duas** famílias de ausência, e isso é medido, não
    assumido: nas 1.983 lutas de ``.cache/cito/``, 1.977 estão completas, 2 têm método com tempo
    nulo e 4 têm os três nulos -- ``method`` ausente implica round e tempo ausentes em 4 de 4. O
    caso de ``method`` ausente é o pior dos dois, porque ``_map_cito_method`` o degrada para
    ``NO_CONTEST`` com um log que ninguém lê, gravando no rótulo que o preditivo treina.

    ``source`` da linha **não** muda: ``source`` é a origem da LINHA (quem a criou), não de
    cada campo. A procedência do enriquecimento fica rastreável pelas tabelas que ele popula.
    """
    bout = session.get(Bout, bout_id)
    if bout is None or bout.status is not BoutStatus.SCHEDULED:
        return PromotionOutcome.NOT_SCHEDULED

    if core["round"] is None or core["ending_time_seconds"] is None:
        logger.warning(
            "Luta %d NÃO promovida: a Cito publicou o desfecho pela metade (método %s, round "
            "%r, tempo %r). Segue agendada com os campos nulos, visível para a próxima "
            "execução -- promovê-la gravaria completed com campo nulo, e método ausente entra "
            "aqui como NO_CONTEST por default, no rótulo que o preditivo treina.",
            bout_id,
            core["method"].value,
            core["round"],
            core["ending_time_seconds"],
        )
        return PromotionOutcome.WITHOUT_OUTCOME

    # Canto vencedor -> ``fighter_id`` (ausente em empate/no contest, e ``.get`` já devolve
    # ``None`` nesse caso). Local de propósito: ``incremental`` e ``seed_bouts`` mantêm cada
    # um a sua tradução privada, e promover uma delas a API pública é refatoração de módulo
    # compartilhado do M1, fora do escopo desta slice.
    por_canto: dict[Corner | None, int] = {Corner.RED: red_fighter_id, Corner.BLUE: blue_fighter_id}
    bout.winner_id = por_canto.get(core["winner_corner"])
    bout.method = core["method"]
    bout.round = core["round"]
    bout.ending_time_seconds = core["ending_time_seconds"]
    bout.status = BoutStatus.COMPLETED
    logger.info("Luta %d promovida de agendada a realizada com o desfecho da Cito", bout_id)
    return PromotionOutcome.PROMOTED


def ingest_gap_event(
    session: Session,
    item: CitoCatalogItem,
    client: CitoClient,
    cache: EventStatsCache,
    *,
    today: date,
) -> GapEventResult:
    """Ingere um evento do gap com UMA chamada de stats, atomicamente (SAVEPOINT).

    Encadeia, dentro de ``session.begin_nested()``: ``cache.get_or_fetch`` (hit = 0 quota) ->
    ``upsert_event`` (M1) -> carimbo dos identificadores do catálogo -> ``resolve_gap_fighters``
    (RF-13) -> por luta: ``map_bout_core`` + ``upsert_bout`` (M1) -> ``fill_bout_context``
    (o porteiro de card da Slice 05) -> ``upsert_bout_fighter_totals`` ->
    ``upsert_bout_fighter_rounds`` (Slice 05).

    Falha no meio -- ambiguidade irresolvível, estouro de quota, payload inconsistente --
    reverte **só este evento** e propaga; os eventos já processados permanecem persistidos, e o
    retry é idempotente. O commit é do chamador.
    """
    rounds_inserted = 0
    bouts_inserted = 0
    bouts_reused = 0
    bout_fighters_inserted = 0
    bout_fighters_reused = 0
    unmatched = 0
    without_outcome: list[int] = []
    corner_origins: Counter[CornerOrigin] = Counter()
    with session.begin_nested():
        stats, cache_hit = cache.get_or_fetch(item.slug, client.fetch_event_stats)
        cito_event = map_stats_to_event(stats)
        _reject_unknown_methods(item, cito_event.bouts)
        fighters_before = session.scalar(select(func.count()).select_from(Fighter)) or 0

        event_inserted = upsert_event(session, cito_event)
        event = _persisted_event(session, cito_event)
        _stamp_cito_identifiers(event, item)

        fighters_by_slug = corner_fighters_by_slug(cito_event.bouts, stats.bouts)
        try:
            fighter_ids, profile_calls = resolve_gap_fighters(
                session, fighters_by_slug, client, today=today
            )
        except GapAmbiguityError as exc:
            # Acrescenta o custo do fetch de stats deste evento (que a resolução não conhece):
            # o total é o que o resumo do lote precisa para não subestimar a quota consumida.
            raise GapAmbiguityError(
                str(exc),
                stats_calls_used=0 if cache_hit else 1,
                profile_calls_used=exc.profile_calls_used,
            ) from exc
        fighters_after = session.scalar(select(func.count()).select_from(Fighter)) or 0

        known_bout_ids = set(session.scalars(select(Bout.id).where(Bout.event_id == event.id)))
        blocks_by_id = {block.id: block for block in stats.bouts}
        totals_by_bout = _group_by_bout(stats.bout_stats)
        rounds_by_bout = _group_by_bout(stats.round_stats)

        sort_keys = corner_sort_keys(fighters_by_slug, fighter_ids)
        for bout in cito_event.bouts:
            # O canto persistido é decidido aqui -- da arte do card quando ela o entrega, do
            # nome normalizado quando não. Nunca do campo `corner` do payload.
            bout, corner_origin = assign_corners(bout, blocks_by_id[bout.bout_id], sort_keys)
            corner_origins[corner_origin] += 1
            red, blue = bout.corners
            core = map_bout_core(bout)
            bout_db_id = upsert_bout(
                session,
                event.id,
                fighter_ids[red.slug],
                fighter_ids[blue.slug],
                core,
            )
            # Transição agendada -> realizada (M9, RF-07). Reusa o ``core`` e os ids já
            # resolvidos acima; no-op em luta que já veio realizada. A recusa por desfecho pela
            # metade é CONTADA aqui -- o retorno descartado era o que a deixava só no log.
            promotion = _complete_scheduled_bout(
                session, bout_db_id, fighter_ids[red.slug], fighter_ids[blue.slug], core
            )
            if promotion is PromotionOutcome.WITHOUT_OUTCOME:
                without_outcome.append(bout_db_id)
            if bout_db_id in known_bout_ids:
                bouts_reused += 1
            else:
                known_bout_ids.add(bout_db_id)
                bouts_inserted += 1
            fill_bout_context(session, bout_db_id, blocks_by_id[bout.bout_id])

            lines = totals_by_bout.get(bout.bout_id, [])
            bf_ids, inserted = upsert_bout_fighter_totals(
                session,
                bout_db_id,
                ((red.slug, Corner.RED), (blue.slug, Corner.BLUE)),
                {line.fighter_slug: line for line in lines},
                fighter_ids,
            )
            bout_fighters_inserted += inserted
            bout_fighters_reused += len(bf_ids) - inserted
            unmatched += sum(1 for line in lines if line.fighter_slug not in bf_ids)

            rounds_by_corner: dict[int, list[CitoRoundStatLine]] = {}
            for line in rounds_by_bout.get(bout.bout_id, []):
                bout_fighter_id = bf_ids.get(line.fighter_slug)
                if bout_fighter_id is None:
                    # Linha de round de um lutador que o card não lista: nunca se fabrica canto.
                    unmatched += 1
                    continue
                rounds_by_corner.setdefault(bout_fighter_id, []).append(line)
            for bout_fighter_id, corner_rounds in rounds_by_corner.items():
                rounds_inserted += upsert_bout_fighter_rounds(
                    session, bout_fighter_id, corner_rounds
                )

    return GapEventResult(
        event_inserted=event_inserted,
        bouts=TableDelta(inserted=bouts_inserted, updated=bouts_reused),
        bout_fighters=TableDelta(inserted=bout_fighters_inserted, updated=bout_fighters_reused),
        rounds_inserted=rounds_inserted,
        fighters_created=fighters_after - fighters_before,
        profile_calls_used=profile_calls,
        unmatched_stat_lines=unmatched,
        bouts_without_outcome=tuple(without_outcome),
        cache_hit=cache_hit,
        corner_origins=dict(corner_origins),
    )


# --------------------------------------------------------------------------- #
# Execução em lote: descoberta -> ingestão evento a evento -> resumo observável.
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class GapSyncSummary:
    """Resumo observável da execução: deltas, quota gasta e quão atrasada a base ficou.

    ``stats_calls_used`` é contado à parte de ``cito_calls_used`` porque respondem perguntas
    diferentes: o primeiro é o custo **por evento** do gap (zero num rerun, que é o CA-04); o
    segundo é o consumo total do orçamento, que inclui as páginas de catálogo.

    ``events_ambiguous`` lista os slugs que a entity resolution não conseguiu resolver -- é a
    lacuna **explícita** que o humano precisa ver para decidir o desempate. Nada foi gravado
    para eles.

    ``corner_origins`` conta, por ``CornerOrigin``, de onde saiu o canto de cada luta ingerida:
    é o único lugar onde a procedência aparece, já que ``bout_fighters.source`` é ``"cito"`` nos
    dois casos e não a distingue.

    ``bouts_without_outcome`` acumula os ``bouts.id`` que a guarda de desfecho pela metade
    recusou promover, evento a evento -- a anomalia que antes morria no ``logger.warning`` de
    ``_complete_scheduled_bout``. Fica no resumo pelo mesmo motivo que ``events_ambiguous``: é
    lacuna **explícita** que o humano precisa ver, e ``_log_gap_summary`` a imprime.
    """

    events_ingested: int
    events_skipped: int
    events_ambiguous: tuple[str, ...]
    fighters_created: int
    bouts: TableDelta
    bout_fighters: TableDelta
    rounds_inserted: int
    unmatched_stat_lines: int
    bouts_without_outcome: tuple[int, ...]
    corner_origins: Mapping[CornerOrigin, int]
    profile_calls_used: int
    stats_calls_used: int
    cache_hits: int
    cito_calls_used: int
    latest_persisted_date: date | None
    latest_catalog_date: date | None
    source: str

    @property
    def days_behind(self) -> int | None:
        """Distância em dias entre o último evento persistido e o último realizado do catálogo.

        ``None`` quando falta uma das pontas (base vazia ou catálogo sem evento realizado):
        ausência é reportada como ausência, nunca como zero.
        """
        if self.latest_persisted_date is None or self.latest_catalog_date is None:
            return None
        return (self.latest_catalog_date - self.latest_persisted_date).days


def _log_gap_summary(summary: GapSyncSummary, limit: int) -> None:
    """Emite o resumo da execução via ``logging`` (``print`` é proibido)."""
    logger.info(
        "Resumo do fechamento do gap (source=%s): eventos ingeridos=%d; eventos já presentes=%d; "
        "eventos ambíguos (pulados)=%d; lutadores criados=%d; bouts inseridos=%d; "
        "bout_fighters inseridos=%d; rounds inseridos=%d; cantos não-casados=%d; "
        "lutas não promovidas por desfecho pela metade=%d %s; "
        "canto real (arte)=%d; canto atribuído (sem arte)=%d; canto atribuído (arte em "
        "conflito)=%d; chamadas de stats=%d; desempates de perfil=%d; "
        "cache hits=%d; chamadas Cito=%d/%d; último persistido=%s; último do catálogo=%s; "
        "defasagem=%s dias",
        summary.source,
        summary.events_ingested,
        summary.events_skipped,
        len(summary.events_ambiguous),
        summary.fighters_created,
        summary.bouts.inserted,
        summary.bout_fighters.inserted,
        summary.rounds_inserted,
        summary.unmatched_stat_lines,
        len(summary.bouts_without_outcome),
        summary.bouts_without_outcome,
        summary.corner_origins.get(CornerOrigin.ART, 0),
        summary.corner_origins.get(CornerOrigin.ASSIGNED_NO_ART, 0),
        summary.corner_origins.get(CornerOrigin.ASSIGNED_CONFLICTING_ART, 0),
        summary.stats_calls_used,
        summary.profile_calls_used,
        summary.cache_hits,
        summary.cito_calls_used,
        limit,
        summary.latest_persisted_date,
        summary.latest_catalog_date,
        summary.days_behind,
    )


def run_gap_sync(
    session: Session,
    client: CitoClient,
    budget: CallBudget,
    cache: EventStatsCache,
    *,
    today: date,
    date_from: date | None = None,
    catalog_cache: CatalogPageCache | None = None,
    page_limit: int = CATALOG_PAGE_LIMIT,
    max_events: int | None = None,
    min_interval_seconds: float = 0.0,
    sleeper: Callable[[float], None] = time.sleep,
) -> GapSyncSummary:
    """Fecha o gap: descobre os eventos UFC ausentes e ingere cada um com UMA chamada.

    O catálogo é lido **uma vez**, recortado pela janela do gap (``from``/``to``), o que reduz o
    custo de paginação ao mínimo. Cada evento descoberto é ingerido por ``ingest_gap_event``,
    dentro do seu próprio SAVEPOINT: uma falha propaga (o operador precisa vê-la), mas os
    eventos anteriores permanecem persistidos e o retry custa só o que faltou.

    ``date_from`` sobrepõe o início da janela (default: o último evento persistido). É o que
    permite recuperar um evento **pulado** numa execução anterior: fechado o gap à frente dele,
    ele fica atrás do corte e nenhuma reexecução o reencontraria.

    ``max_events`` limita a execução aos N eventos **mais antigos** do gap -- é a trava da
    sondagem, e o cache resumível faz essas chamadas contarem dentro do lote seguinte. Entre
    fetches **não-cacheados** aplica o rate-limit (``sleeper``, ``0`` nos testes). Opera sobre a
    ``Session`` recebida; o commit é do chamador.
    """
    cutoff = date_from if date_from is not None else latest_persisted_event_date(session)
    catalog = client.fetch_event_catalog(
        limit=page_limit, date_from=cutoff, date_to=today, cache=catalog_cache
    )
    window = gap_window_events(catalog, cutoff=cutoff, today=today)
    selected = select_gap_events(session, catalog, today=today, cutoff=cutoff)
    events_skipped = len(window) - len(selected)
    if max_events is not None:
        # Teto por execução: os N eventos MAIS ANTIGOS do gap (a ordem já é cronológica). É a
        # trava da sondagem -- um erro de laço interrompe cedo em vez de consumir o orçamento.
        selected = selected[:max_events]

    last_index = len(selected) - 1
    events_ingested = 0
    fighters_created = 0
    bouts_inserted = 0
    bouts_reused = 0
    bout_fighters_inserted = 0
    bout_fighters_reused = 0
    rounds_inserted = 0
    unmatched = 0
    without_outcome: list[int] = []
    profile_calls = 0
    stats_calls = 0
    cache_hits = 0
    corner_origins: Counter[CornerOrigin] = Counter()
    ambiguous: list[str] = []
    for index, item in enumerate(selected):
        try:
            result = ingest_gap_event(session, item, client, cache, today=today)
        except GapAmbiguityError as exc:
            # Mesmo tratamento que a Sprint 007-03 deu ao evento ambíguo do catálogo (RF-05): a
            # ambiguidade falha alto DENTRO do evento (o SAVEPOINT já reverteu tudo dele) e aqui
            # é contada e pulada. Derrubar o lote inteiro jogaria fora quota já paga e travaria
            # o fechamento do gap para sempre -- a reexecução pararia no mesmo ponto.
            logger.warning(
                "Evento %r (slug %r) pulado por ambiguidade de entity resolution: %s. Nada foi "
                "gravado para ele; o desempate é decisão humana.",
                item.title,
                item.slug,
                exc,
            )
            ambiguous.append(item.slug)
            stats_calls += exc.stats_calls_used
            profile_calls += exc.profile_calls_used
            continue
        events_ingested += result.event_inserted
        fighters_created += result.fighters_created
        bouts_inserted += result.bouts.inserted
        bouts_reused += result.bouts.updated
        bout_fighters_inserted += result.bout_fighters.inserted
        bout_fighters_reused += result.bout_fighters.updated
        rounds_inserted += result.rounds_inserted
        unmatched += result.unmatched_stat_lines
        without_outcome.extend(result.bouts_without_outcome)
        corner_origins.update(result.corner_origins)
        warn_assigned_corners_in_official_window(item.title, item.local_date, result.corner_origins)
        profile_calls += result.profile_calls_used
        logger.info(
            "Evento %r (slug %r, %s) ingerido: %d lutas, %d cantos, %d rounds, %d lutadores "
            "criados, %d desempates; cache hit=%s",
            item.title,
            item.slug,
            item.local_date,
            result.bouts.inserted,
            result.bout_fighters.inserted,
            result.rounds_inserted,
            result.fighters_created,
            result.profile_calls_used,
            result.cache_hit,
        )
        if result.cache_hit:
            cache_hits += 1
        else:
            stats_calls += 1
            if index < last_index:
                # Rate-limit só entre fetches reais (nunca após cache hit nem no último evento).
                sleeper(min_interval_seconds)

    realized = [item.local_date for item in catalog if item.status == _COMPLETED]
    summary = GapSyncSummary(
        events_ingested=events_ingested,
        events_skipped=events_skipped,
        events_ambiguous=tuple(ambiguous),
        fighters_created=fighters_created,
        bouts=TableDelta(inserted=bouts_inserted, updated=bouts_reused),
        bout_fighters=TableDelta(inserted=bout_fighters_inserted, updated=bout_fighters_reused),
        rounds_inserted=rounds_inserted,
        unmatched_stat_lines=unmatched,
        bouts_without_outcome=tuple(without_outcome),
        corner_origins=dict(corner_origins),
        profile_calls_used=profile_calls,
        stats_calls_used=stats_calls,
        cache_hits=cache_hits,
        cito_calls_used=budget.used,
        latest_persisted_date=latest_persisted_event_date(session),
        latest_catalog_date=max(realized) if realized else None,
        source=SOURCE,
    )
    _log_gap_summary(summary, budget.limit)
    return summary


# --------------------------------------------------------------------------- #
# CLI: gate humano -> teto -> cliente + cache -> execução -> commit só no sucesso.
# --------------------------------------------------------------------------- #

# Conjunto de fixtures da demonstração (``--fixture``): catálogo e stats no MESMO diretório,
# porque o modo fixture do cliente resolve os dois pelo mesmo ``fixture_dir``. Ambos são
# recortes das capturas reais de 2026-08-31, nunca dado inventado.
_DEFAULT_FIXTURE_DIR = (
    Path(__file__).resolve().parent.parent.parent / "tests" / "ingestion" / "fixtures" / "gap_sync"
)

# Diretório default do cache em disco resumível (padrão do M5).
_DEFAULT_CACHE_DIR = Path(".cache") / "cito"


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Interpreta os argumentos de linha de comando do fechamento do gap."""
    parser = argparse.ArgumentParser(
        description="Fecha o gap de eventos ausentes ingerindo o catálogo Cito (1 chamada/evento).",
    )
    parser.add_argument(
        "--fixture",
        action="store_true",
        help="Usa o modo fixture do cliente (lê JSON local, sem consumir a quota da Cito).",
    )
    parser.add_argument(
        "--fixture-dir",
        type=Path,
        default=_DEFAULT_FIXTURE_DIR,
        help="Diretório das fixtures de catálogo e de stats (usado apenas com --fixture).",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=_DEFAULT_CACHE_DIR,
        help="Diretório do cache em disco resumível das respostas da Cito.",
    )
    parser.add_argument(
        "--from",
        dest="date_from",
        type=date.fromisoformat,
        default=None,
        help=(
            "Início da janela do gap (AAAA-MM-DD; default: o último evento persistido). "
            "Serve para reabrir a janela e recuperar evento pulado numa execução anterior."
        ),
    )
    parser.add_argument(
        "--max-events",
        type=int,
        default=None,
        help=(
            "Teto de eventos ingeridos nesta execução (os N mais antigos do gap). Usado pela "
            "sondagem; o cache resumível faz essas chamadas contarem no lote seguinte."
        ),
    )
    parser.add_argument(
        "--call-budget",
        type=int,
        default=None,
        help=(
            "Teto de chamadas à Cito nesta execução "
            "(CLI vence CITO_CALL_BUDGET, que vence o default de 500)."
        ),
    )
    parser.add_argument(
        "--min-interval",
        type=float,
        default=0.0,
        help="Intervalo mínimo (segundos) de rate-limit entre eventos não-cacheados.",
    )
    parser.add_argument(
        "--confirmar-gasto-de-quota",
        action="store_true",
        help="Confirmação humana explícita para gastar quota real da Cito (gate da rede real).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """Entrypoint ``python -m ingestion.cito.gap_sync`` (fechamento do gap de eventos).

    Aplica o **gate humano** antes de tudo: em rede real sem ``--confirmar-gasto-de-quota``,
    aborta com ``logger.error`` + ``sys.exit(1)`` sem instanciar o cliente nem tocar a rede.
    Confirmado (ou em modo fixture), resolve o teto, abre a sessão real, roda o fechamento
    (SAVEPOINT por evento) e **commita** só no sucesso. Estourar o teto
    (``QuotaExceededError``) é capturado: o SAVEPOINT já reverteu o evento em curso, mas os
    anteriores desta execução ainda estão na transação -- por isso o commit acontece antes do
    ``sys.exit(1)``, para não jogar fora quota já paga (o cache também os preserva).

    A data corrente vem de ``datetime.now(UTC).date()``: ``date.today()`` é proibido (DTZ011).
    """
    logging.basicConfig(level=logging.INFO)
    args = _parse_args(argv)

    try:
        enforce_human_gate(fixture=args.fixture, confirmed=args.confirmar_gasto_de_quota)
    except HumanGateNotConfirmedError as exc:
        logger.error("Gate humano não confirmado: %s", exc)
        sys.exit(1)

    try:
        limit = resolve_call_budget(args.call_budget, os.environ)
    except ValueError as exc:
        logger.error("Configuração inválida: %s", exc)
        sys.exit(2)

    budget = CallBudget(limit=limit)
    client = build_cito_client(fixture=args.fixture, fixture_dir=args.fixture_dir, budget=budget)
    cache = EventStatsCache(args.cache_dir)
    catalog_cache = CatalogPageCache(args.cache_dir)

    with SessionLocal() as session:
        try:
            run_gap_sync(
                session,
                client,
                budget,
                cache,
                today=datetime.now(UTC).date(),
                date_from=args.date_from,
                catalog_cache=catalog_cache,
                max_events=args.max_events,
                min_interval_seconds=args.min_interval,
            )
        except QuotaExceededError as exc:
            session.commit()  # preserva os eventos completos desta execução (quota já paga)
            logger.error("Fechamento do gap interrompido sem escrita parcial: %s", exc)
            sys.exit(1)
        session.commit()


if __name__ == "__main__":
    main()
