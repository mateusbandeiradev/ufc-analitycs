"""bout_status ganha ``cancelled``: luta agendada que não vai acontecer.

Revision ID: d4b8e2c61f07
Revises: c7e1a4f8b920
Create Date: 2026-12-10

Correção da SPEC 012, decidida pelo humano em 2026-12-10. Caso real: no evento 808
(``UFC Fight Night: Buckley vs. Malott``) duas lutas foram trocadas de adversário de última
hora. O card persistido ficou com ``Horth x Cerminara`` e ``Urbina x Leblanc`` agendadas, e o
card oficial publicou ``Cerminara x Stiller`` e ``Leblanc x Galanti``, já realizadas.

A luta antiga **não aconteceu**, mas não pode ser apagada nem reaproveitada:

- apagar levaria junto as predições registradas para ela (``bout_predictions``);
- trocar o canto faria uma predição de ``Horth x Cerminara`` ser avaliada contra outra luta,
  contaminando o registro de acerto.

O terceiro estado é a forma honesta de guardá-la. Todo leitor de luta realizada já filtra
``status = 'completed'`` (guarda única das features, histórico, head-to-head), então a luta
cancelada sai de tudo isso sem mudança neles.

O downgrade recria o tipo
-------------------------
O Postgres não remove valor de enum. O downgrade renomeia o tipo, cria o de dois valores,
converte a coluna e dropa o antigo. Ele **recusa** quando existe luta ``cancelled``: convertê-la
para ``scheduled`` ressuscitaria uma luta que não vai acontecer, e para ``completed``
fabricaria uma luta realizada sem desfecho.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import text

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4b8e2c61f07"
down_revision: str | Sequence[str] | None = "c7e1a4f8b920"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Acrescenta ``cancelled`` ao fim de ``bout_status``.

    ``ALTER TYPE ... ADD VALUE`` roda fora da transação da migration: o valor novo não pode ser
    usado na mesma transação que o criou.
    """
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE bout_status ADD VALUE IF NOT EXISTS 'cancelled'")


def downgrade() -> None:
    """Devolve ``bout_status`` aos dois valores; recusa se houver luta cancelada."""
    canceladas = op.get_bind().scalar(
        text("SELECT count(*) FROM bouts WHERE status::text = 'cancelled'")
    )
    if canceladas:
        raise RuntimeError(
            f"{canceladas} luta(s) com status 'cancelled'. Reverter exigiria reescrevê-las como "
            "'scheduled' (ressuscita luta que não vai acontecer) ou 'completed' (fabrica luta "
            "realizada sem desfecho). Decida o destino delas antes do downgrade."
        )
    op.execute("ALTER TYPE bout_status RENAME TO bout_status_old")
    op.execute("CREATE TYPE bout_status AS ENUM ('completed', 'scheduled')")
    op.execute(
        "ALTER TABLE bouts ALTER COLUMN status TYPE bout_status USING status::text::bout_status"
    )
    op.execute("DROP TYPE bout_status_old")
