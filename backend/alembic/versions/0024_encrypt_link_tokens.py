"""keep share and QR-upload link tokens encrypted, find shares by hash

Revision ID: 0024_encrypt_link_tokens
Revises: 0023_encrypt_note_bodies
Create Date: 2026-12-25 18:00:00
"""
import hashlib
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

from app.services.encryption_service import TEXT_PREFIX, decrypt_text, encrypt_text

revision: str = "0024_encrypt_link_tokens"
down_revision: str | None = "0023_encrypt_note_bodies"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (("shares", "shares.public_token", 128), ("transfer_sessions", "transfer_sessions.public_token", 96))


def upgrade() -> None:
    bind = op.get_bind()
    op.add_column("shares", sa.Column("token_hash", sa.String(length=64), nullable=True))
    for share_id, token in bind.execute(sa.text("SELECT id, public_token FROM shares")).all():
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        bind.execute(sa.text("UPDATE shares SET token_hash = :digest WHERE id = :id"), {"digest": digest, "id": share_id})
    op.alter_column("shares", "token_hash", nullable=False)
    op.create_index(op.f("ix_shares_token_hash"), "shares", ["token_hash"], unique=True)

    for table, purpose, _ in TABLES:
        op.drop_index(op.f(f"ix_{table}_public_token"), table_name=table)
        op.alter_column(table, "public_token", type_=sa.Text())
        for row_id, token in bind.execute(sa.text(f"SELECT id, public_token FROM {table} WHERE public_token IS NOT NULL")).all():
            if not token.startswith(TEXT_PREFIX):
                bind.execute(sa.text(f"UPDATE {table} SET public_token = :token WHERE id = :id"), {"token": encrypt_text(token, purpose), "id": row_id})


def downgrade() -> None:
    bind = op.get_bind()
    for table, purpose, length in TABLES:
        for row_id, token in bind.execute(sa.text(f"SELECT id, public_token FROM {table} WHERE public_token IS NOT NULL")).all():
            if token.startswith(TEXT_PREFIX):
                bind.execute(sa.text(f"UPDATE {table} SET public_token = :token WHERE id = :id"), {"token": decrypt_text(token, purpose), "id": row_id})
        op.alter_column(table, "public_token", type_=sa.String(length=length))
        op.create_index(op.f(f"ix_{table}_public_token"), table, ["public_token"], unique=True)
    op.drop_index(op.f("ix_shares_token_hash"), table_name="shares")
    op.drop_column("shares", "token_hash")
