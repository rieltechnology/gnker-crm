"""ORM models. Importing this package registers every model on Base."""

from app.models.company import Company  # noqa: F401
from app.models.document import Document  # noqa: F401
from app.models.external_link import ExternalLinkPlatform  # noqa: F401
from app.models.mail import MailAccount, Message  # noqa: F401
from app.models.opportunity import Opportunity  # noqa: F401
from app.models.person import Person  # noqa: F401
from app.models.quote import Quote  # noqa: F401
from app.models.sample import Sample  # noqa: F401
from app.models.sourcing import SourcingItem, SupplierCandidate  # noqa: F401
from app.models.task import Task  # noqa: F401

__all__ = [
    "Company",
    "Person",
    "Opportunity",
    "Quote",
    "Sample",
    "Task",
    "MailAccount",
    "Message",
    "Document",
    "ExternalLinkPlatform",
    "SourcingItem",
    "SupplierCandidate",
]
