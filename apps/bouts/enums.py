"""Enums do app de lutas."""

from __future__ import annotations

from enum import StrEnum


class BoutMethod(StrEnum):
    """Método de encerramento da luta.

    Empate é representado por ``winner_id`` nulo com o ``method`` que o produziu
    (tipicamente ``DECISION``); no contest usa ``NO_CONTEST``. Não há valor
    ``DRAW`` -- o empate mora na nulabilidade do vencedor, não no método.
    """

    KO_TKO = "ko_tko"
    SUBMISSION = "submission"
    DECISION = "decision"
    DQ = "dq"
    NO_CONTEST = "no_contest"


class BoutStatus(StrEnum):
    """A luta já aconteceu, ou está apenas agendada?

    Existe porque ``bouts`` passou a comportar luta **sem** resultado (card por vir, M9):
    sem esta coluna, a pipeline de features e o histórico do lutador tratariam uma luta que
    ainda não ocorreu como se fosse passado. ``COMPLETED`` é o default do model -- é ele que
    preserva a semântica de toda escrita que existia antes da coluna.

    ``CANCELLED`` é a luta agendada que **não aconteceu** naquele evento: a fonte oficial
    publicou um dos lutadores contra outro adversário (troca de última hora), ou encerrou o
    evento sem nenhum dos dois no card (luta riscada ou remarcada). Ela não é
    apagada porque pode ter predições registradas, e não é reaproveitada porque a predição
    seria avaliada contra outra luta. Todo leitor de luta realizada filtra ``COMPLETED``, então
    ela fica fora de features, histórico e head-to-head sem mudança neles.
    """

    COMPLETED = "completed"
    SCHEDULED = "scheduled"
    CANCELLED = "cancelled"


class Corner(StrEnum):
    """Canto do lutador na luta."""

    RED = "red"
    BLUE = "blue"
