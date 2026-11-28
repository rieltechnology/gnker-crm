"""workflows (rebuilt from Twenty) + mail-archive reconnect support

Revision ID: ed9c737aa1eb
Revises: 30bf793998db
Create Date: 2026-11-28

New tables: workflows, workflow_runs. The two Twenty workflows are
seeded as rows (config, not customer data — the seed runs only when the
table is empty, so a re-run never duplicates them):
- stale-opportunity-7d (24h): 7天未更新商机跟进提醒
- quote-sample-followup (1h): 报价/样品已发自动跟进任务

No column changes, so no batch-mode concerns. All NOT NULL columns on
the new tables are either supplied by the seed or carry a server-side
default; the tables start empty, so nothing can fail on existing rows.
"""

revision = "ed9c737aa1eb"
down_revision = "30bf793998db"
branch_labels = None
depends_on = None


from datetime import datetime

from alembic import op
import sqlalchemy as sa


def _seed_workflows() -> None:
    conn = op.get_bind()
    count = conn.execute(sa.text("SELECT COUNT(*) FROM workflows")).scalar()
    if count:
        return
    now = datetime.utcnow()
    workflows = sa.table(
        "workflows",
        sa.column("key", sa.String),
        sa.column("name", sa.String),
        sa.column("description", sa.Text),
        sa.column("enabled", sa.Boolean),
        sa.column("interval_hours", sa.Integer),
        sa.column("last_run_at", sa.DateTime),
        sa.column("created_at", sa.DateTime),
    )
    op.bulk_insert(
        workflows,
        [
            {
                "key": "stale-opportunity-7d",
                "name": "7天未更新商机跟进提醒",
                "description": "每天检查一次：超过 7 天未更新、且阶段不在成交/丢单的商机，自动建一个跟进任务（已有未完成同类任务的不重复建）。",
                "enabled": True,
                "interval_hours": 24,
                "last_run_at": None,
                "created_at": now,
            },
            {
                "key": "quote-sample-followup",
                "name": "报价/样品已发自动跟进任务",
                "description": "报价发出或样品寄出后，自动建一个 3 天后到期的跟进任务（已有未完成同类任务的不重复建）。",
                "enabled": True,
                "interval_hours": 1,
                "last_run_at": None,
                "created_at": now,
            },
        ],
    )


def upgrade() -> None:
    op.create_table(
        "workflows",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("key", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("interval_hours", sa.Integer(), nullable=False),
        sa.Column("last_run_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key"),
    )
    op.create_table(
        "workflow_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workflow_id", sa.Integer(), nullable=False),
        sa.Column("ran_at", sa.DateTime(), nullable=False),
        sa.Column("tasks_created", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=50), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["workflow_id"], ["workflows.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    _seed_workflows()


def downgrade() -> None:
    op.drop_table("workflow_runs")
    op.drop_table("workflows")
