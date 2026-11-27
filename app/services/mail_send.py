"""Send mail through a connected account (Gmail API or SMTP).

Builds the MIME message (with signature, reply threading headers and an
optional quote PDF attachment), sends it via the provider, and stores
the outgoing copy in the local messages table.
"""

import json
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from sqlalchemy.orm import Session

from app.config import settings
from app.models import MailAccount, MailProvider, Message, MessageDirection
from app.services import gmail as gmail_api
from app.services import imap_client
from app.services.crypto import decrypt_str
from app.services.mail_sync import _gmail_access_token, get_credentials
from app.services.signature import signature_html, signature_text


def build_mime(
    from_addr: str,
    to_addrs: list[str],
    cc_addrs: list[str],
    subject: str,
    body_text: str,
    body_html: str | None = None,
    in_reply_to: str = "",
    references: str = "",
    quote_pdf: tuple[str, bytes] | None = None,
    quoted_original: str = "",
) -> EmailMessage:
    """Build the outgoing message. Signature is always appended; in a
    reply it goes before the quoted original."""
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = ", ".join(to_addrs)
    if cc_addrs:
        msg["Cc"] = ", ".join(cc_addrs)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=from_addr.split("@")[-1] if "@" in from_addr else None)
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    text = body_text.rstrip() + "\n\n" + signature_text()
    if quoted_original:
        text += "\n\n---- 原邮件 ----\n" + quoted_original
    if body_html is not None:
        html = body_html + signature_html()
        if quoted_original:
            html += "<hr><pre>" + quoted_original + "</pre>"
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
    else:
        msg.set_content(text)
    if quote_pdf is not None:
        filename, pdf_bytes = quote_pdf
        msg.add_attachment(
            pdf_bytes,
            maintype="application",
            subtype="pdf",
            filename=filename,
        )
    return msg


def send_mail(
    db: Session,
    account: MailAccount,
    to_addrs: list[str],
    cc_addrs: list[str],
    subject: str,
    body_text: str,
    body_html: str | None = None,
    in_reply_to_msg: Message | None = None,
    quote_pdf: tuple[str, bytes] | None = None,
) -> Message:
    """Send and store the outgoing copy. Raises on provider failure."""
    in_reply_to = ""
    references = ""
    quoted_original = ""
    thread_id = ""
    if in_reply_to_msg is not None:
        in_reply_to = in_reply_to_msg.message_id_header or ""
        references = (
            (in_reply_to_msg.references_header + " " + in_reply_to).strip()
            if in_reply_to
            else in_reply_to_msg.references_header
        )
        quoted_original = in_reply_to_msg.body_text or ""
        thread_id = in_reply_to_msg.thread_id or ""
    mime = build_mime(
        from_addr=account.email,
        to_addrs=to_addrs,
        cc_addrs=cc_addrs,
        subject=subject,
        body_text=body_text,
        body_html=body_html,
        in_reply_to=in_reply_to,
        references=references,
        quote_pdf=quote_pdf,
        quoted_original=quoted_original,
    )
    if account.provider == MailProvider.GMAIL:
        creds = get_credentials(account)
        access = _gmail_access_token(db, account, creds)
        sent = gmail_api.send_message(access, mime.as_bytes())
        provider_id = sent.get("id", "")
    else:
        creds = get_credentials(account)
        folders = imap_client.pick_folders(imap_client.list_folders(creds))
        imap_client.send_and_append(creds, mime, folders.get("Sent"))
        provider_id = mime["Message-ID"]
    outgoing = Message(
        account_id=account.id,
        provider_id=provider_id,
        direction=MessageDirection.OUTGOING,
        subject=subject[:500],
        sender=account.email,
        recipients=", ".join(to_addrs)[:1000],
        cc=", ".join(cc_addrs)[:1000],
        body_text=mime.get_body(preferencelist=("plain",)).get_content()
        if mime.get_body(preferencelist=("plain",)) is not None
        else body_text,
        body_html="",
        folder="Sent",
        is_read=True,
        is_deleted=False,
        thread_id=thread_id,
        message_id_header=mime["Message-ID"] or "",
        in_reply_to=in_reply_to[:255],
        references_header=references[:2000],
        attachments_json=json.dumps(
            [{"filename": quote_pdf[0], "size": len(quote_pdf[1]), "content_type": "application/pdf"}]
            if quote_pdf
            else []
        ),
    )
    db.add(outgoing)
    db.commit()
    db.refresh(outgoing)
    return outgoing


def default_from_account(db: Session) -> MailAccount | None:
    """The account used when the user does not pick one: the one whose
    email matches MAIL_DEFAULT_FROM, else the first account that can send.
    """
    account = (
        db.query(MailAccount)
        .filter(MailAccount.email == settings.mail_default_from)
        .first()
    )
    if account is not None:
        return account
    return db.query(MailAccount).filter(MailAccount.can_send == True).first()  # noqa: E712
