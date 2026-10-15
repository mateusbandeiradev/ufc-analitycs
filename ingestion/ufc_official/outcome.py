"""Tradução do desfecho da fonte oficial para o domínio (SPEC 012, Sprint 01).

Aqui mora o que é **domínio**, não forma de payload: o rótulo de método vira ``BoutMethod``, o
relógio ``"m:ss"`` vira segundos com a guarda de duração do round, e o vencedor sai do
``Outcome`` de cada canto. O DTO (``ingestion.ufc_official.dto``) expõe o desfecho **cru**; esta
separação é a D-P5 do plano, e segue o padrão de toda fonte do projeto -- a tradução vive fora
do DTO, como em ``ingestion.seed_bouts`` e ``ingestion.incremental``.

Nenhum ramo default (RF-05)
---------------------------
Rótulo de método desconhecido, desfecho fora do vocabulário, tempo acima da duração do round e
desfecho pela metade **levantam** ``UfcOfficialOutcomeError``. O projeto tem o precedente
contrário e é dele que esta decisão nasce: ``incremental._CITO_METHOD_BY_TOKEN`` mapeia
``"Other"`` e ``"Overturned"`` para ``NO_CONTEST``, e ``_map_cito_method`` degrada token
desconhecido para ``NO_CONTEST`` com um log que ninguém lê. Rótulo desconhecido entrando como
"sem resultado" é a mesma família do ``method=None`` que viraria ``NO_CONTEST`` por default e do
balde ``dq`` que faltava no ``EventSummaryOut`` -- quatorze ocorrências no M9, todas falhando
calando.

O ``Corner`` não é lido em nenhum ponto deste módulo (RF-06)
------------------------------------------------------------
O vencedor sai de ``Outcome == "Win"``. ``Corner`` e ``Outcome`` são campos **distintos** do
payload, e a ADR 0007 existe exatamente por isso: na Cito o canto era o desfecho renomeado, com
99,7% de vitórias do vermelho, e vazava o rótulo que o modelo tenta prever.
"""

from __future__ import annotations

from dataclasses import dataclass

from apps.bouts.enums import BoutMethod

# ``_CLOCK_PATTERN`` é importado do DTO de propósito, apesar do underscore: o **formato** do
# relógio é forma de payload e tem uma definição só, ao lado do contrato que a descreve. O que
# NÃO se reusa é o validador ``dto._para_segundos`` -- ele converte tempo de controle, que tem
# invariante oposta (ver ``ending_time_to_seconds``).
from ingestion.ufc_official.dto import (
    _CLOCK_PATTERN,
    UfcOfficialError,
    UfcOfficialFight,
    UfcOfficialFighter,
)


class UfcOfficialOutcomeError(UfcOfficialError):
    """A fonte publicou um desfecho que não se traduz.

    Rótulo de método desconhecido, desfecho fora do vocabulário, tempo fora do round, ou
    desfecho pela metade.

    Distinta de ``UfcOfficialContractError`` de propósito: a **forma** está certa (o payload tem
    as chaves e os tipos), o **conteúdo** é que não se mapeia para o domínio. As duas descendem
    de ``UfcOfficialError``, então quem consome a fonte pode tratar "a fonte não serve" de forma
    uniforme sem perder a distinção no log.
    """


# Duração de um round, em segundos. MEDIDA no acervo, não convencionada: nos rounds 2 a 5 o
# máximo de ``ending_time_seconds`` é **exatamente 300**, e as 48 lutas do UFC acima disso são
# todas de 1994-1999, era sem round de duração fixa (reconferido nos 1.355 payloads do cache,
# filtrando ``OrganizationId == 1``: 48 lutas, todas em round 1, todas entre 1994 e 1999).
# É a guarda da D-07 da SPEC 012.
_ROUND_DURATION_SECONDS = 300


def ending_time_to_seconds(value: object) -> int:
    """``"2:46"`` -> ``166``; formato inesperado ou tempo acima do round **levanta**.

    **Não é** ``dto._para_segundos``, e a diferença não é estética: aquela converte
    ``ControlTime``, tempo de controle **acumulado na luta**, que passa de 300 legitimamente
    (até 1500 numa luta de cinco rounds). Esta converte o instante **dentro do round** em que a
    luta acabou, e o teto existe porque divergência silenciosa de semântica entre fontes
    corromperia "finalização mais rápida" nos destaques -- um erro que nenhum teste de contrato
    pegaria, porque a forma estaria certa.

    O limite é **inclusivo**: ``"5:00"`` vale 300 e é o valor real de toda decisão. Padding não
    é tolerado (nada de ``strip()``): a varredura dos payloads viu o relógio sem espaço, e
    aceitar uma forma que a fonte não publica é aceitar que a forma mudou sem perceber.
    """
    if not isinstance(value, str):
        raise UfcOfficialOutcomeError(
            f"Tempo do desfecho deveria ser string 'm:ss' na fonte oficial: {value!r}."
        )
    match = _CLOCK_PATTERN.match(value)
    if match is None:
        raise UfcOfficialOutcomeError(
            f"Tempo do desfecho em formato inesperado na fonte oficial: {value!r} "
            "(esperado 'm:ss')."
        )
    seconds = int(match.group("minutes")) * 60 + int(match.group("seconds"))
    if seconds > _ROUND_DURATION_SECONDS:
        raise UfcOfficialOutcomeError(
            f"Tempo do desfecho {value!r} ({seconds}s) excede a duração do round "
            f"({_ROUND_DURATION_SECONDS}s). O tempo do desfecho é DENTRO do round, não "
            "acumulado na luta; um valor acima do teto significa que a semântica da fonte "
            "mudou."
        )
    return seconds


# Mapa PRÓPRIO da fonte oficial. Deliberadamente **não** reusa o ``_CITO_METHOD_BY_TOKEN``
# (``ingestion.incremental``) nem o ``_METHOD_BY_TOKEN`` do seed: cada fonte tem o seu
# vocabulário, e aqueles dois degradam o desconhecido para ``NO_CONTEST``. Este **não tem ramo
# default**: rótulo fora do mapa levanta (RF-05).
#
# Medido nos 1.355 payloads de ``.cache/ufc_official/`` (11.735 lutas com ``Method``): 11 rótulos
# distintos. Oito dizem o que aconteceu e estão aqui; dois são ambíguos e dependem do desfecho
# (ver ``_AMBIGUOUS_NO_CONTEST_LABELS``); ``"Other"`` fica FORA de propósito -- a fonte diz "não
# especificado" (14 lutas, todas históricas), e mapeá-lo seria afirmar o que a fonte não disse.
_METHOD_BY_LABEL: dict[str, BoutMethod] = {
    "KO/TKO": BoutMethod.KO_TKO,
    "TKO - Doctor's Stoppage": BoutMethod.KO_TKO,
    "Submission": BoutMethod.SUBMISSION,
    "Decision - Unanimous": BoutMethod.DECISION,
    "Decision - Split": BoutMethod.DECISION,
    "Decision - Majority": BoutMethod.DECISION,
    "Decision": BoutMethod.DECISION,
    "DQ": BoutMethod.DQ,
}

# Rótulos que NÃO dizem o que aconteceu: só o ``Outcome`` dos cantos os desambigua. Medido:
# ``Overturned`` (73) e ``Could Not Continue`` (50) vêm com ``No Contest`` nos dois cantos em 120
# das 123 lutas. As três exceções trazem ``Draw``/``Draw`` -- uma delas do UFC (``FightId`` 12102,
# 2025-06-14) -- e **levantam**: o rótulo sozinho nunca decide, e uma premissa medida que quebrou
# é informação, não caso a acomodar.
_AMBIGUOUS_NO_CONTEST_LABELS = frozenset({"Overturned", "Could Not Continue"})

# Vocabulário COMPLETO de ``Fighters[].Outcome``, medido: ``Win`` 11.524, ``Loss`` 11.524,
# ``No Contest`` 244, ``Draw`` 178. Sondar um payload só mostra ``['Loss', 'Win']`` e esconde os
# outros dois -- a medição de arquivo único já induziu ao erro antes desta sprint. Rótulo fora
# daqui levanta: ``winner_fighter_id`` sai de ``== "Win"``, e um rótulo novo devolveria "nenhum
# vencedor", fabricando um empate em silêncio.
_WIN = "Win"
_NO_CONTEST = "No Contest"
_OUTCOME_LABELS = frozenset({_WIN, "Loss", _NO_CONTEST, "Draw"})

# Cantos por luta na fonte. Medido em 11.823 lutas dos payloads do cache: 100% têm exatamente
# dois. Fora dessa forma não há par de desfechos a interpretar.
_CORNERS_PER_BOUT = 2


@dataclass(frozen=True)
class OfficialOutcome:
    """O desfecho de uma luta, já traduzido para o domínio.

    ``winner_fighter_id`` é o ``Fighters[].FighterId`` **da fonte** (chave de junção em memória,
    nunca persistida aqui) do canto cujo ``Outcome`` é ``"Win"``; ``None`` em empate, no contest
    e luta anulada -- e nesse caso é o ``method`` que carrega a informação, porque ``BoutMethod``
    não tem ``DRAW`` (empate é ``DECISION`` com vencedor nulo).
    """

    method: BoutMethod
    round: int
    ending_time_seconds: int
    winner_fighter_id: int | None


def translate_outcome(fight: UfcOfficialFight) -> OfficialOutcome | None:
    """Traduz o desfecho da luta; ``None`` quando a fonte ainda não o publicou.

    ``None`` é ausência legítima -- ``Result.Method`` nulo é a fonte dizendo "esta luta ainda não
    aconteceu" (13 de 13 lutas de ``event_live_1335``). Nunca é degradação: rótulo desconhecido,
    desfecho fora do vocabulário, tempo acima da duração do round e desfecho pela metade levantam
    ``UfcOfficialOutcomeError``.

    A ordem é load-bearing: com ``Method`` nulo, nada mais é inspecionado. Sem isso, uma luta
    agendada cujo ``Outcome`` a fonte publicasse de forma estranha derrubaria a sincronização de
    um card que ainda não tem desfecho nenhum.

    O ``Corner`` **não é lido** em nenhum ponto deste caminho (RF-06). Os dois são campos
    distintos do payload e a ADR 0007 existe por isso: na Cito o canto era o desfecho renomeado,
    com 99,7% de vitórias do vermelho.
    """
    label = fight.result.method_label
    if label is None:
        return None

    if fight.result.ending_round is None or fight.result.ending_time is None:
        raise UfcOfficialOutcomeError(
            f"Desfecho pela metade na luta {fight.fight_id} da fonte oficial: método {label!r} "
            f"com round {fight.result.ending_round!r} e tempo {fight.result.ending_time!r}. "
            "Os três sempre vêm juntos (medido em 11.735 lutas); faltar um significa que a "
            "forma mudou."
        )

    outcome_labels = _outcome_labels(fight)
    return OfficialOutcome(
        method=_method_from(label, outcome_labels, fight_id=fight.fight_id),
        round=fight.result.ending_round,
        ending_time_seconds=ending_time_to_seconds(fight.result.ending_time),
        winner_fighter_id=_winner_fighter_id(fight),
    )


def _outcome_labels(fight: UfcOfficialFight) -> tuple[str, ...]:
    """Os rótulos de desfecho dos cantos, já validados contra o vocabulário fechado (D-P2)."""
    if len(fight.fighters) != _CORNERS_PER_BOUT:
        raise UfcOfficialOutcomeError(
            f"A luta {fight.fight_id} da fonte oficial tem {len(fight.fighters)} cantos "
            f"(esperado {_CORNERS_PER_BOUT}); sem o par não há desfecho a interpretar."
        )
    labels: list[str] = []
    for fighter in fight.fighters:
        label = fighter.outcome.label
        if label not in _OUTCOME_LABELS:
            raise UfcOfficialOutcomeError(
                f"Desfecho desconhecido na luta {fight.fight_id} da fonte oficial: {label!r}; "
                f"esperado um de {sorted(_OUTCOME_LABELS)}. O vencedor sai deste rótulo, então "
                "um valor novo devolveria 'nenhum vencedor' e fabricaria um empate."
            )
        labels.append(label)
    return tuple(labels)


def _method_from(label: str, outcome_labels: tuple[str, ...], *, fight_id: int) -> BoutMethod:
    """Aplica o mapa e a regra dos rótulos ambíguos. **Sem ramo default.**

    A tradução é ``(rótulo, desfechos) -> método``, nunca rótulo sozinho: ``Overturned`` e
    ``Could Not Continue`` não dizem o que aconteceu, e só os desfechos dos cantos os decidem.
    """
    method = _METHOD_BY_LABEL.get(label)
    if method is not None:
        return method
    if label in _AMBIGUOUS_NO_CONTEST_LABELS:
        if all(outcome == _NO_CONTEST for outcome in outcome_labels):
            return BoutMethod.NO_CONTEST
        raise UfcOfficialOutcomeError(
            f"O método {label!r} da luta {fight_id} não diz o que aconteceu, e os desfechos "
            f"{list(outcome_labels)} não o desambiguam (esperado {_NO_CONTEST!r} nos dois "
            "cantos). O rótulo sozinho nunca decide."
        )
    raise UfcOfficialOutcomeError(
        f"Método desconhecido na luta {fight_id} da fonte oficial: {label!r}. Nenhum rótulo "
        "fora do mapa é traduzido: mapeá-lo por default gravaria um desfecho que a fonte não "
        "afirmou no rótulo que o modelo treina."
    )


def _winner_fighter_id(fight: UfcOfficialFight) -> int | None:
    """O ``FighterId`` do canto que **venceu**, ou ``None`` -- derivado do ``Outcome`` (RF-06).

    Mais de um ``"Win"`` levanta: medido zero vezes em 11.735 lutas, e a alternativa (escolher o
    primeiro da lista) gravaria o vencedor errado em metade dos casos.
    """
    vencedores = [fighter for fighter in fight.fighters if _venceu(fighter)]
    if len(vencedores) > 1:
        raise UfcOfficialOutcomeError(
            f"A luta {fight.fight_id} da fonte oficial tem {len(vencedores)} cantos com "
            f"{_WIN!r}; escolher um deles gravaria o vencedor errado."
        )
    return vencedores[0].fighter_id if vencedores else None


def _venceu(fighter: UfcOfficialFighter) -> bool:
    """``Outcome == "Win"`` -- e **nunca** o ``Corner``."""
    return fighter.outcome.label == _WIN
