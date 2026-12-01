"""Split external link platforms by site (CSOMALL vs GNKER).

Revision ID: 7f85bab6e70c
Revises: abcd486cbf97
Create Date: 2026-12-01

Twenty kept the site as a structured enum (suoShuZhanDian:
CSOMALL / GNKER / QI_TA) but the gnker-crm migration folded it
into the notes text ("所属站点：…"), so the /links page could not
tell a CSOMALL listing from a GNKER one. This adds a structured
`site` column and backfills it from the Twenty evidence:

- 48 rows were CSOMALL in Twenty -> the column default covers them.
- 3 rows were GNKER in Twenty (Twenty UUIDs e3928d24 环球资源,
  def3401e 中国制造网, e8900798 EC21), migrated to gnker-crm ids
  49 / 50 / 51 (mapping /opt/gnker-crm/migration/mapping-twenty.json,
  verified against the live DB 2026-12-01) -> set to GNKER here.
- No live row had QI_TA or a NULL site, so nothing is left
  unassigned and nothing is guessed.
"""

revision = "7f85bab6e70c"
down_revision = "abcd486cbf97"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    # Postgres needs the enum type to exist before the column can use
    # it; Alembic does not create it for add_column. SQLite has no
    # native enums, so create it only on Postgres (the test round-trip
    # runs on SQLite and must stay untouched).
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        sa.Enum("CSOMALL", "GNKER", name="linksite").create(bind)
    op.add_column(
        "external_link_platforms",
        sa.Column(
            "site",
            sa.Enum("CSOMALL", "GNKER", name="linksite"),
            nullable=False,
            server_default="CSOMALL",
        ),
    )
    # GNKER rows, identified by the Twenty migration mapping (see the
    # module docstring). Every other row keeps the CSOMALL default.
    op.execute(
        sa.text(
            "UPDATE external_link_platforms SET site = 'GNKER' "
            "WHERE id IN (49, 50, 51)"
        )
    )


def downgrade() -> None:
    op.drop_column("external_link_platforms", "site")
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        sa.Enum("CSOMALL", "GNKER", name="linksite").drop(bind)
