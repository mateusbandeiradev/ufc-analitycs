"""Gate humano de gasto de quota da Cito -- regra de segurança compartilhada.

Nenhum comando de ingestão toca a Cito real sem confirmação humana explícita
(``--confirmar-gasto-de-quota``): o free tier é de 500 requisições por mês, e uma execução
descuidada consome o ciclo inteiro. O gate aborta **antes** da primeira unidade de quota --
antes mesmo de instanciar o cliente ou abrir a sessão.

Promovido de ``ingestion.cito.backfill_rounds`` (M5, Slice 05) para módulo próprio no M6
(Slice 03), quando nasceu o segundo callsite (``ingestion.cito.sync_catalog``). A função foi
movida como está, sem generalização: as alternativas eram duplicar a regra em dois módulos
ou o comando novo importar um símbolo privado de um módulo de backfill sem relação com ele.

Três portas desde a SPEC 012 (Sprint 02, RF-10)
-----------------------------------------------
A regra continua **uma só**; o que cresceu foi o número de portas explícitas: o modo fixture, a
flag ``--confirmar-gasto-de-quota`` da CLI e o **clique humano na interface**. A terceira recebe
a identificação de quem autorizou e a registra no log -- não é bypass e não reusa o nome
``fixture``, que já carrega duas semânticas.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class HumanGateNotConfirmedError(RuntimeError):
    """Execução contra a rede real exigida sem a confirmação humana explícita do gasto de quota."""


def enforce_human_gate(
    *, fixture: bool, confirmed: bool, confirmado_pela_interface: str | None = None
) -> None:
    """Rede real sem NENHUMA das portas aborta ANTES de qualquer fetch.

    Três portas, todas explícitas: o modo fixture (JSON local, 0 quota), a flag
    ``--confirmar-gasto-de-quota`` da CLI e o **clique humano na interface** (RF-10).

    A terceira porta recebe a **identificação** de quem autorizou, não um booleano: a RF-10 pede
    registro de quem autorizou, e um ``bool`` exigiria um segundo parâmetro para o "quem" --
    dois parâmetros que poderiam divergir, abrindo a porta com autorizador vazio. Com um só,
    é impossível abrir a porta sem dizer quem, e identificação em branco **levanta**.

    **Limitação declarada:** o MVP não tem autenticação, então "quem" é a **porta** (a interface
    e a rota), não uma identidade de usuário -- e é por isso que o nome do parâmetro fala da
    interface. Não se finge identidade que não existe.

    O parâmetro é keyword-only com default ``None``, então os callsites de CLI não mudam.
    """
    if confirmado_pela_interface is not None:
        if not confirmado_pela_interface.strip():
            raise HumanGateNotConfirmedError(
                "A porta da interface exige a identificação de quem autorizou o gasto de quota; "
                "identificação em branco é porta aberta sem autorizador nomeado (RF-10). "
                "Nenhuma chamada foi disparada."
            )
        logger.info(
            "Gasto de quota da Cito autorizado pela interface: %s. Terceira porta explícita do "
            "gate (RF-10), não bypass.",
            confirmado_pela_interface,
        )
        return
    if not fixture and not confirmed:
        raise HumanGateNotConfirmedError(
            "A execução contra a Cito real exige --confirmar-gasto-de-quota; "
            "nenhuma chamada foi disparada."
        )
