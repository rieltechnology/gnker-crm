"""ORM models. Importing this package registers every model on Base."""

from app.models.acquisition import (  # noqa: F401
    AcquisitionCandidate,
    AcquisitionLead,
    CandidateAIFit,
    CandidateStatus,
    CustomsSourceState,
    LeadStatus,
    OutreachSend,
    OutreachSequence,
    OutreachTemplate,
    SequenceStatus,
)
from app.models.app_settings import AppSetting  # noqa: F401
from app.models.company import Company  # noqa: F401
from app.models.document import Document, DocumentCategory, DocumentFolder  # noqa: F401
from app.models.documents import (  # noqa: F401
    DocSequence,
    ProformaInvoice,
    SalesContract,
)
from app.models.external_link import ExternalLinkPlatform, LinkSiteAccount  # noqa: F401
from app.models.mail import MailAccount, MailProvider, Message, MessageDirection  # noqa: F401
from app.models.whatsapp import (  # noqa: F401
    WhatsappAccount,
    WhatsappBroadcast,
    WhatsappBroadcastRecipient,
    WhatsappConversation,
    WhatsappMessage,
    WhatsappTemplate,
    WhatsappWebhookEvent,
)
from app.models.whatsapp_qr import (  # noqa: F401
    WhatsappQrAccount,
    WhatsappQrConversation,
    WhatsappQrMessage,
    WhatsappQrOutreach,
)
from app.models.messenger import (  # noqa: F401
    MessengerAccount,
    MessengerConversation,
    MessengerMessage,
    MessengerWebhookEvent,
)
from app.models.note import Note, NoteType  # noqa: F401
from app.models.opportunity import Opportunity  # noqa: F401
from app.models.person import Person  # noqa: F401
from app.models.product import Product  # noqa: F401
from app.models.product_asset import (  # noqa: F401
    CertificateType,
    ProductAsset,
    ProductAssetType,
)
from app.models.quote import Quote, QuoteLineItem  # noqa: F401
from app.models.quote_request import ExactModel, PriceTier, QuoteRequest  # noqa: F401
from app.models.sample import Sample  # noqa: F401
from app.models.site import Site, UserSite  # noqa: F401
from app.models.tag import CustomerTag  # noqa: F401
from app.models.platform_export import (  # noqa: F401
    ApiToken,
    ExportLog,
    FeeRate,
    SourcingPlatformCopy,
    SourcingPlatformPrice,
)
from app.models.sourcing import (  # noqa: F401
    SourcingImage,
    SourcingItem,
    SupplierCandidate,
)
from app.models.task import Task  # noqa: F401
from app.models.user import User, UserRole  # noqa: F401
from app.models.audit import AuditLog  # noqa: F401
from app.models.functional import (  # noqa: F401
    InternalConversation,
    InternalMember,
    InternalMessage,
    Notification,
    ReplyTemplate,
    SavedView,
    UndoAction,
    UserPreference,
)
from app.models.engagement import AiDraftLog, Segment  # noqa: F401
from app.models.visitor_stats import (  # noqa: F401
    VisitorAccount,
    VisitorCache,
    VisitorLogCountry,
    VisitorLogDaily,
    VisitorLogDailyIp,
    VisitorLogPage,
    VisitorLogReferrer,
    VisitorLogState,
)
from app.models.workflow import Workflow, WorkflowRun  # noqa: F401
from app.models.web_chat import (  # noqa: F401
    WebChatConversation,
    WebChatMessage,
)
from app.models.wp_sync import WpSyncLog  # noqa: F401

__all__ = [
    "Company",
    "Person",
    "Opportunity",
    "AppSetting",
    "AcquisitionCandidate",
    "AcquisitionLead",
    "CandidateAIFit",
    "CandidateStatus",
    "CustomsSourceState",
    "LeadStatus",
    "OutreachTemplate",
    "OutreachSequence",
    "OutreachSend",
    "SequenceStatus",
    "Quote",
    "QuoteLineItem",
    "QuoteRequest",
    "PriceTier",
    "ExactModel",
    "ProformaInvoice",
    "SalesContract",
    "DocSequence",
    "Product",
    "ProductAsset",
    "ProductAssetType",
    "CertificateType",
    "Note",
    "NoteType",
    "Sample",
    "CustomerTag",
    "AiDraftLog",
    "Segment",
    "Task",
    "MailAccount",
    "MailProvider",
    "Message",
    "MessageDirection",
    "WhatsappAccount",
    "WhatsappBroadcast",
    "WhatsappBroadcastRecipient",
    "WhatsappConversation",
    "WhatsappMessage",
    "WhatsappTemplate",
    "WhatsappWebhookEvent",
    "WhatsappQrAccount",
    "WhatsappQrConversation",
    "WhatsappQrMessage",
    "WhatsappQrOutreach",
    "MessengerAccount",
    "MessengerConversation",
    "MessengerMessage",
    "MessengerWebhookEvent",
    "Document",
    "DocumentCategory",
    "DocumentFolder",
    "ExternalLinkPlatform",
    "LinkSiteAccount",
    "SourcingItem",
    "SourcingImage",
    "SupplierCandidate",
    "ApiToken",
    "FeeRate",
    "SourcingPlatformPrice",
    "ExportLog",
    "Workflow",
    "WorkflowRun",
    "VisitorAccount",
    "VisitorCache",
    "VisitorLogState",
    "VisitorLogDaily",
    "VisitorLogDailyIp",
    "VisitorLogPage",
    "VisitorLogReferrer",
    "VisitorLogCountry",
]
