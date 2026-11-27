"""Initial revision (skeleton).

Empty on purpose: the first real schema is generated from the models with

    alembic revision --autogenerate -m "create initial tables"

and then applied with `alembic upgrade head`.
"""

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
