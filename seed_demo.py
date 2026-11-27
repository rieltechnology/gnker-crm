"""Optional demo seed with clearly fictional data.

Inserts a handful of made-up companies, people, opportunities, quotes and
samples so the dashboard can be viewed with data. All names are fictional
(Acme Corp, John Doe, Jane Smith, …) — no real people or companies.

OFF BY DEFAULT. It only runs when SEED_DEMO=true is set:

    SEED_DEMO=true python seed_demo.py

Never run this against a production database.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.database import Base, SessionLocal, engine  # noqa: E402
from app.models import Company, Opportunity, Person, Quote, Sample  # noqa: E402
from app.models.opportunity import OpportunityStage  # noqa: E402


def main() -> None:
    if os.environ.get("SEED_DEMO", "false").lower() not in ("1", "true", "yes"):
        print("Demo seed is disabled. Set SEED_DEMO=true to run it.")
        return

    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        if db.query(Company).count() > 0:
            print("Database already has companies; refusing to seed twice.")
            return

        acme = Company(
            name="Acme Trading Co.",
            website="https://example.com",
            country="United States",
            type="Distributor",
            source="Website",
        )
        globex = Company(
            name="Globex Retail Group",
            website="https://example.com",
            country="Germany",
            type="Retailer",
            source="Trade show",
        )
        db.add_all([acme, globex])
        db.flush()

        john = Person(
            company_id=acme.id,
            name="John Doe",
            email="john.doe@example.com",
            title="Purchasing Manager",
        )
        jane = Person(
            company_id=globex.id,
            name="Jane Smith",
            email="jane.smith@example.com",
            title="Buyer",
        )
        db.add_all([john, jane])
        db.flush()

        opp1 = Opportunity(
            company_id=acme.id,
            person_id=john.id,
            title="Demo order — 500 units",
            stage=OpportunityStage.QUOTE_SENT,
            amount=12500,
            currency="USD",
            probability=60,
        )
        opp2 = Opportunity(
            company_id=globex.id,
            person_id=jane.id,
            title="Demo inquiry — retail listing",
            stage=OpportunityStage.INQUIRY,
            amount=8000,
            currency="USD",
            probability=20,
        )
        db.add_all([opp1, opp2])
        db.flush()

        db.add(
            Quote(
                opportunity_id=opp1.id,
                quote_number="Q-2026-001",
                amount=12500,
                currency="USD",
                incoterms="FOB",
                moq=500,
                payment_terms="T/T",
            )
        )
        db.add(
            Sample(
                opportunity_id=opp1.id,
                product_name="Demo Widget",
                quantity=3,
                fee=0,
                currency="USD",
                tracking_number="DEMO123456789",
            )
        )
        db.commit()
        print("Demo seed inserted: 2 companies, 2 people, 2 opportunities, "
              "1 quote, 1 sample.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
