"""Outgoing-mail signature block, built from environment settings.

Appended to every mail the CRM sends (new mail and replies; in replies
it goes before the quoted original). The compose page tells the user it
is added automatically.
"""

from app.config import settings


def signature_text() -> str:
    lines = ["--", settings.company_name]
    if settings.company_phone:
        lines.append(f"Tel: {settings.company_phone}")
    lines.append(settings.company_email)
    if settings.company_website:
        lines.append(settings.company_website)
    return "\n".join(lines)


def signature_html() -> str:
    parts = [f"<p>--<br><strong>{settings.company_name}</strong>"]
    if settings.company_phone:
        parts.append(f"<br>Tel: {settings.company_phone}")
    parts.append(f"<br>{settings.company_email}")
    if settings.company_website:
        parts.append(f"<br>{settings.company_website}")
    parts.append("</p>")
    return "".join(parts)
