"""A terceira porta do gate humano de quota da Cito (SPEC 012, Sprint 02, RF-10).

O gate tinha duas portas explícitas: o modo fixture (0 quota) e a flag
``--confirmar-gasto-de-quota`` da CLI. A Sprint 02 acrescenta a terceira -- o **clique humano na
interface** --, que recebe a **identificação de quem autorizou** e a registra no log.

Este módulo cobre só a porta nova e a trava de que as duas antigas continuam intactas. Os testes
que já exercitavam o gate (``test_cito_backfill_rounds.py``, ``test_cito_gap_sync.py``) **não**
são movidos: churn sem ganho.
"""

from __future__ import annotations

import logging

import pytest

from ingestion.cito.gate import HumanGateNotConfirmedError, enforce_human_gate

# A identificação real que o endpoint passa: sem autenticação no MVP, "quem autorizou" é a
# **porta** (a interface e a rota), não uma identidade de usuário.
_AUTORIZADOR = "clique humano na interface (POST /api/v1/events/{event_id}/sync)"


def test_terceira_porta_autoriza_e_registra_quem_autorizou(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """RF-10 / CA-10: a porta da interface não levanta e o log **nomeia** quem autorizou.

    O valor da porta é a identificação, não um booleano -- é ele que vai para o log. Sem o
    registro, a porta seria indistinguível de um bypass silencioso.
    """
    with caplog.at_level(logging.INFO, logger="ingestion.cito.gate"):
        enforce_human_gate(fixture=False, confirmed=False, confirmado_pela_interface=_AUTORIZADOR)

    assert _AUTORIZADOR in caplog.text


@pytest.mark.parametrize("identificacao", ["", "   ", "\t\n"])
def test_identificacao_em_branco_levanta(identificacao: str) -> None:
    """CA-10: porta aberta sem autorizador nomeado é exatamente o que a RF-10 proíbe.

    Um ``bool`` exigiria um segundo parâmetro para o "quem", e os dois poderiam divergir. Com um
    parâmetro só, abrir a porta sem dizer quem é **impossível**.
    """
    with pytest.raises(HumanGateNotConfirmedError):
        enforce_human_gate(fixture=False, confirmed=False, confirmado_pela_interface=identificacao)


def test_rede_real_sem_nenhuma_das_portas_continua_abortando() -> None:
    """CA-10: a regra antiga permanece -- a terceira porta não é bypass, é mais uma porta."""
    with pytest.raises(HumanGateNotConfirmedError):
        enforce_human_gate(fixture=False, confirmed=False)


@pytest.mark.parametrize(("fixture", "confirmed"), [(True, False), (False, True), (True, True)])
def test_as_duas_portas_antigas_continuam_passando(fixture: bool, confirmed: bool) -> None:
    """CA-10: modo fixture e ``--confirmar-gasto-de-quota`` seguem válidos, sem a porta nova.

    É esta asserção que prova que os cinco callsites de CLI não precisaram mudar: o parâmetro
    novo é keyword-only com default ``None``.
    """
    enforce_human_gate(fixture=fixture, confirmed=confirmed)


def test_porta_da_interface_nao_registra_autorizacao_quando_nao_usada(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A passagem pelas portas antigas **não** emite o registro de autorização da interface.

    Discriminante do teste anterior: sem esta asserção, um ``logger.info`` incondicional faria o
    primeiro teste passar sem a porta nova existir de fato.
    """
    with caplog.at_level(logging.INFO, logger="ingestion.cito.gate"):
        enforce_human_gate(fixture=True, confirmed=False)

    assert "autorizado pela interface" not in caplog.text
