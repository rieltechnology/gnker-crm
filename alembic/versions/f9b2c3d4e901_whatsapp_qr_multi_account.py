"""WhatsApp QR channel multi small-number accounts.

Adds whatsapp_qr_accounts (one row per throwaway number, own
enabled switch + risk confirmation), scopes conversations to an
account (unique account_id+peer_phone instead of peer_phone
alone) and drops the global provider_id unique (dedup is scoped
to the conversation now, the same provider id may appear under
two accounts).

Backfill: the legacy single account from app_settings
(whatsapp_qr_phone / _enabled / _risk_confirmed_at) becomes the
first account and owns all existing conversations. If
conversations exist without a declared phone, a disabled
placeholder account owns them so no data is lost.

Tables are recreated copy-style so the same code runs on
Postgres (production) and SQLite (tests).

Revision ID: f9b2c3d4e901
Revises: e8a1b2c3d901
"""

import sqlalchemy as sa
from alembic import op

revision = "f9b2c3d4e901"
down_revision = "e8a1b2c3d901"
branch_labels = None
depends_on = None

BLACKLISTED = {"8618046650018", "8618823763418"}


def _legacy_account(conn):
    """(phone, enabled, risk_confirmed_at) from app_settings."""
    settings = {}
    try:
        rows = conn.execute(
            sa.text(
                "SELECT key, value FROM app_settings "
                "WHERE key LIKE 'whatsapp_qr_%'"
            )
        ).fetchall()
        settings = {row[0]: row[1] for row in rows}
    except Exception:
        settings = {}
    phone = "".join(
        ch for ch in (settings.get("whatsapp_qr_phone") or "")
        if ch.isdigit()
    )
    enabled = (settings.get("whatsapp_qr_enabled") or "").lower() in (
        "true", "1", "yes", "on",
    )
    return phone, enabled, settings.get(
        "whatsapp_qr_risk_confirmed_at"
    ) or ""


def upgrade() -> None:
    conn = op.get_bind()
    op.create_table(
        "whatsapp_qr_accounts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "site_id", sa.Integer(), nullable=False, server_default="1"
        ),
        sa.Column("label", sa.String(length=80), server_default=""),
        sa.Column("phone", sa.String(length=30), nullable=False),
        sa.Column(
            "enabled", sa.Boolean(), nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "risk_confirmed_at", sa.String(length=40), server_default=""
        ),
        sa.Column("last_error", sa.Text(), server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["site_id"], ["sites.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("phone"),
    )
    op.create_index(
        "ix_whatsapp_qr_accounts_site_id",
        "whatsapp_qr_accounts", ["site_id"],
    )

    conv_count = conn.execute(
        sa.text("SELECT COUNT(*) FROM whatsapp_qr_conversations")
    ).scalar() or 0
    phone, enabled, confirmed_at = _legacy_account(conn)
    account_id = None
    if phone and phone not in BLACKLISTED:
        conn.execute(
            sa.text(
                "INSERT INTO whatsapp_qr_accounts "
                "(site_id, label, phone, enabled, risk_confirmed_at,"
                " last_error) VALUES (1, :label, :phone, :enabled,"
                " :confirmed, '')"
            ),
            {
                "label": f"小号 {phone[-4:]}",
                "phone": phone,
                "enabled": enabled,
                "confirmed": confirmed_at,
            },
        )
        account_id = conn.execute(
            sa.text(
                "SELECT id FROM whatsapp_qr_accounts WHERE phone = :p"
            ),
            {"p": phone},
        ).scalar()
    elif conv_count:
        conn.execute(
            sa.text(
                "INSERT INTO whatsapp_qr_accounts "
                "(site_id, label, phone, enabled, risk_confirmed_at,"
                " last_error) VALUES (1, :label, '0000000000',"
                " :enabled, '', :err)"
            ),
            {
                "label": "历史小号（待核对号码）",
                "enabled": False,
                "err": "多小号升级时未找到原小号号码，会话先归到此"
                       "占位账号且保持关闭，核对号码后删除重建。",
            },
        )
        account_id = conn.execute(
            sa.text(
                "SELECT id FROM whatsapp_qr_accounts "
                "WHERE phone = '0000000000'"
            )
        ).scalar()

    # Recreate conversations scoped to an account.
    op.create_table(
        "whatsapp_qr_conversations_new",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "site_id", sa.Integer(), nullable=False, server_default="1"
        ),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("peer_phone", sa.String(length=30), nullable=False),
        sa.Column("peer_name", sa.String(length=255), server_default=""),
        sa.Column("unread", sa.Integer(), server_default="0"),
        sa.Column("last_message_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["site_id"], ["sites.id"]),
        sa.ForeignKeyConstraint(
            ["account_id"], ["whatsapp_qr_accounts.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "account_id", "peer_phone",
            name="uq_whatsapp_qr_conv_account_peer",
        ),
    )
    if conv_count:
        conn.execute(
            sa.text(
                "INSERT INTO whatsapp_qr_conversations_new "
                "(id, site_id, account_id, peer_phone, peer_name,"
                " unread, last_message_at, created_at) "
                "SELECT id, site_id, :aid, peer_phone, peer_name,"
                " unread, last_message_at, created_at "
                "FROM whatsapp_qr_conversations"
            ),
            {"aid": account_id},
        )
    # Recreate messages without the global provider_id unique.
    op.create_table(
        "whatsapp_qr_messages_new",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("conversation_id", sa.Integer(), nullable=False),
        sa.Column("direction", sa.String(length=20), nullable=False),
        sa.Column("body_text", sa.Text(), server_default=""),
        sa.Column("provider_id", sa.String(length=255), nullable=True),
        sa.Column(
            "status", sa.String(length=30), server_default="received"
        ),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["whatsapp_qr_conversations_new.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    conn.execute(
        sa.text(
            "INSERT INTO whatsapp_qr_messages_new "
            "(id, conversation_id, direction, body_text, provider_id,"
            " status, created_at) "
            "SELECT id, conversation_id, direction, body_text,"
            " provider_id, status, created_at "
            "FROM whatsapp_qr_messages"
        )
    )
    op.drop_table("whatsapp_qr_messages")
    op.drop_table("whatsapp_qr_conversations")
    op.rename_table(
        "whatsapp_qr_conversations_new", "whatsapp_qr_conversations"
    )
    op.rename_table("whatsapp_qr_messages_new", "whatsapp_qr_messages")
    op.create_index(
        "ix_whatsapp_qr_conversations_site_id",
        "whatsapp_qr_conversations", ["site_id"],
    )
    op.create_index(
        "ix_whatsapp_qr_conversations_account_id",
        "whatsapp_qr_conversations", ["account_id"],
    )
    op.create_index(
        "ix_whatsapp_qr_messages_conversation_id",
        "whatsapp_qr_messages", ["conversation_id"],
    )
    op.create_index(
        "ix_whatsapp_qr_messages_provider_id",
        "whatsapp_qr_messages", ["provider_id"],
    )
    op.create_index(
        "ix_whatsapp_qr_messages_created_at",
        "whatsapp_qr_messages", ["created_at"],
    )
    # Keep Postgres sequences ahead of copied ids.
    if conn.dialect.name == "postgresql":
        for table in (
            "whatsapp_qr_accounts",
            "whatsapp_qr_conversations",
            "whatsapp_qr_messages",
        ):
            conn.execute(
                sa.text(
                    "SELECT setval(pg_get_serial_sequence(:t, 'id'),"
                    " COALESCE((SELECT MAX(id) FROM " + table + "), 1))"
                ),
                {"t": table},
            )


def downgrade() -> None:
    """Lossy: keeps the first conversation per peer phone."""
    conn = op.get_bind()
    op.create_table(
        "whatsapp_qr_conversations_old",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "site_id", sa.Integer(), nullable=False, server_default="1"
        ),
        sa.Column("peer_phone", sa.String(length=30), nullable=False),
        sa.Column("peer_name", sa.String(length=255), server_default=""),
        sa.Column("unread", sa.Integer(), server_default="0"),
        sa.Column("last_message_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["site_id"], ["sites.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("peer_phone"),
    )
    conn.execute(
        sa.text(
            "INSERT INTO whatsapp_qr_conversations_old "
            "(id, site_id, peer_phone, peer_name, unread,"
            " last_message_at, created_at) "
            "SELECT id, site_id, peer_phone, peer_name, unread,"
            " last_message_at, created_at "
            "FROM whatsapp_qr_conversations WHERE id IN "
            "(SELECT MIN(id) FROM whatsapp_qr_conversations "
            " GROUP BY peer_phone)"
        )
    )
    op.create_table(
        "whatsapp_qr_messages_old",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("conversation_id", sa.Integer(), nullable=False),
        sa.Column("direction", sa.String(length=20), nullable=False),
        sa.Column("body_text", sa.Text(), server_default=""),
        sa.Column("provider_id", sa.String(length=255), nullable=True),
        sa.Column(
            "status", sa.String(length=30), server_default="received"
        ),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["whatsapp_qr_conversations_old.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider_id"),
    )
    conn.execute(
        sa.text(
            "INSERT INTO whatsapp_qr_messages_old "
            "(id, conversation_id, direction, body_text, provider_id,"
            " status, created_at) "
            "SELECT id, conversation_id, direction, body_text,"
            " provider_id, status, created_at "
            "FROM whatsapp_qr_messages WHERE conversation_id IN "
            "(SELECT id FROM whatsapp_qr_conversations_old)"
        )
    )
    op.drop_table("whatsapp_qr_messages")
    op.drop_table("whatsapp_qr_conversations")
    op.rename_table(
        "whatsapp_qr_conversations_old", "whatsapp_qr_conversations"
    )
    op.rename_table("whatsapp_qr_messages_old", "whatsapp_qr_messages")
    # Index names the previous revision's downgrade expects.
    op.create_index(
        "ix_whatsapp_qr_conversations_site_id",
        "whatsapp_qr_conversations", ["site_id"],
    )
    op.create_index(
        "ix_whatsapp_qr_messages_conversation_id",
        "whatsapp_qr_messages", ["conversation_id"],
    )
    op.create_index(
        "ix_whatsapp_qr_messages_created_at",
        "whatsapp_qr_messages", ["created_at"],
    )
    op.drop_table("whatsapp_qr_accounts")
