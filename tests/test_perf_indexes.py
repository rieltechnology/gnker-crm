"""Performance indexes exist in model metadata (migration c7d2f5a91b03
creates the same set on existing databases)."""

from app.database import Base
import app.models  # noqa: F401 — registers every model

EXPECTED = {
    "opportunities": {"ix_opportunities_stage_updated", "ix_opportunities_company_id"},
    "quotes": {"ix_quotes_opportunity_id"},
    "samples": {"ix_samples_opportunity_id"},
    "tasks": {"ix_tasks_related", "ix_tasks_status_due"},
    "messages": {"ix_messages_account_folder", "ix_messages_thread", "ix_messages_received"},
    "people": {"ix_people_company_id"},
    "notes": {"ix_notes_company_id", "ix_notes_opportunity_id"},
}


def test_perf_indexes_declared():
    for table_name, expected in EXPECTED.items():
        table = Base.metadata.tables[table_name]
        actual = {index.name for index in table.indexes}
        assert expected <= actual, f"{table_name}: missing {expected - actual}"
