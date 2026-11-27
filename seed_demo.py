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
from app.models import (  # noqa: E402
    Company,
    Note,
    Opportunity,
    Person,
    Product,
    Quote,
    QuoteLineItem,
    Sample,
    SourcingPlatformPrice,
)
from app.models.note import NoteType  # noqa: E402
from app.models.opportunity import OpportunityStage  # noqa: E402
from app.models.sourcing import SourcingItem, SourcingStatus, SupplierCandidate  # noqa: E402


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
        db.flush()
        demo_quote = (
            db.query(Quote).filter(Quote.quote_number == "Q-2026-001").first()
        )
        widget = Product(
            name="Demo Widget",
            sku="DEMO-WIDGET",
            category="Demo",
            spec="Fictional demo product, standard size.",
            unit="pc",
            default_price=25.00,
            currency="USD",
        )
        gadget = Product(
            name="Demo Gadget",
            sku="DEMO-GADGET",
            category="Demo",
            spec="Fictional demo gadget, mini size.",
            unit="pc",
            default_price=15.00,
            currency="USD",
        )
        db.add_all([widget, gadget])
        db.flush()
        db.add_all(
            [
                QuoteLineItem(
                    quote_id=demo_quote.id,
                    product_id=widget.id,
                    description="Demo Widget",
                    quantity=400,
                    unit_price=25.00,
                    amount=10000.00,
                ),
                QuoteLineItem(
                    quote_id=demo_quote.id,
                    product_id=gadget.id,
                    description="Demo Gadget",
                    quantity=100,
                    unit_price=25.00,
                    amount=2500.00,
                ),
            ]
        )
        db.add(
            Note(
                company_id=acme.id,
                person_id=john.id,
                opportunity_id=opp1.id,
                type=NoteType.CALL,
                content="Fictional demo note: called John Doe to confirm the "
                "500-unit order and the FOB terms.",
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

        # Fictional sourcing examples (Demo Store is not a real platform).
        item1 = SourcingItem(
            sku="DEMO-001",
            title="Demo Widget Pro",
            source_platform="Demo Store",
            source_url="https://example.com/products/demo-widget-pro",
            source_price=29.99,
            source_currency="USD",
            supplier_platform="1688",
            supplier_url="https://example.com/supplier/demo-widget-pro",
            supplier_price=12.50,
            supplier_currency="USD",
            cost_price=10.50,
            cost_currency="USD",
            status=SourcingStatus.CONFIRMED,
        )
        item1.images = ["https://example.com/images/demo-widget-pro.jpg"]
        item2 = SourcingItem(
            sku="DEMO-002",
            title="Demo Gadget Mini",
            source_platform="Demo Store",
            source_url="https://example.com/products/demo-gadget-mini",
            source_price=19.99,
            source_currency="USD",
            status=SourcingStatus.PENDING,
        )
        item2.images = ["https://example.com/images/demo-gadget-mini.jpg"]
        db.add_all([item1, item2])
        db.flush()
        db.add(
            SupplierCandidate(
                sourcing_item_id=item1.id,
                platform="1688",
                url="https://example.com/supplier/demo-widget-pro",
                price=12.50,
                currency="USD",
                note="Fictional demo supplier link.",
                is_best=True,
            )
        )
        # Fictional per-platform price rows (phase 4): DEMO-001 was
        # collected from "Demo Store", so it may export to any platform.
        db.add(
            SourcingPlatformPrice(
                sourcing_item_id=item1.id,
                platform="Walmart",
                price=24.99,
                currency="USD",
                quantity=10,
                shipping_estimate=2.50,
                fulfillment_mode="自发",
                target_margin_pct=30,
                fx_rate=1.0,
            )
        )
        db.commit()
        print("Demo seed inserted: 2 companies, 2 people, 2 opportunities, "
              "1 quote (2 lines), 1 sample, 2 products, 1 note, "
              "2 sourcing items.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
