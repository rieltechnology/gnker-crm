"""Professional B2B translation through the existing AI chain.

One prompt standard for mail and website-chat translation, written
to professional business-translator level — native-grade phrasing in
the target language's B2B conventions, never word-for-word machine
translation. The editable glossary (workbench presets page) is
injected into every prompt so industry terms stay consistent:
presentation remote, all-in-one PC, OEM/ODM, MOQ, sample, lead
time, quotation, partner factories (never "own factory"), warranty.

Quality boundary: output quality is capped by the model behind
ai_chain; the prompt standard + glossary + hard rules keep wording,
tone and business facts consistent, and a human always reviews
outbound text before it is sent (chat agent replies are the one
exception by design — see web_chat router; the Chinese original is
kept next to the sent translation for audit).
"""

from sqlalchemy.orm import Session

from app.services.language import english_name

MAX_TRANSLATE_CHARS = 12000
SUBJECT_MARKER = "[[SUBJECT]]"
BODY_MARKER = "[[BODY]]"


class TranslateError(Exception):
    """User-facing translation failure (Chinese message)."""


def _glossary_block(db: Session | None) -> str:
    try:
        from app.services.web_chat_presets import glossary_text

        text = glossary_text(db)
    except Exception:  # noqa: BLE001 — glossary must never break mail
        text = ""
    if not text:
        return ""
    return (
        "\n\nMandatory glossary — use these exact industry terms "
        "(translate the concept with the target language's standard "
        "trade wording, keep the English term where the note says "
        "so):\n" + text
    )


def professional_prompt(db: Session | None, target_code: str) -> str:
    target = english_name(target_code)
    return f"""You are a senior professional business translator for a B2B trading company (presentation remotes and all-in-one PCs, OEM/ODM). Translate the text into {target} to native professional standard.

Quality standard — this is professional translation, not machine translation:
- Understand the intent first, then express it the way a native {target} business writer would. Never translate word-for-word; never keep source-language sentence structure or idioms literally.
- Tone: professional, polite, concise B2B correspondence. Natural greetings and sign-offs in {target} conventions.
- Faithful and complete: do not summarize, omit, soften, or add anything. Do not add promises, prices, discounts, delivery commitments, or explanations of your own.
- Keep product model names, quantities, prices already stated in the original, email addresses, URLs, dates, numbers and proper nouns exactly as written.
- Keep paragraph breaks, lists and quoted-reply structure (leading ">" markers) readable.
- Industry terms follow the mandatory glossary below when present.{_glossary_block(db)}"""


def _split(text: str) -> tuple[str, str]:
    text = (text or "").strip()
    if SUBJECT_MARKER in text and BODY_MARKER in text:
        subject = text.split(SUBJECT_MARKER, 1)[1].split(BODY_MARKER, 1)[0]
        body = text.split(BODY_MARKER, 1)[1]
        return subject.strip(), body.strip()
    return "", text


def translate_text(
    db: Session, text: str, target_code: str
) -> str:
    """Translate one block of text; raises TranslateError on failure."""
    from app.services import ai_chain

    text = (text or "").strip()
    if not text:
        return ""
    try:
        out = ai_chain.complete(
            [
                {
                    "role": "system",
                    "content": professional_prompt(db, target_code)
                    + "\n\nOutput ONLY the translation, nothing else.",
                },
                {"role": "user", "content": text[:MAX_TRANSLATE_CHARS]},
            ],
            max_tokens=3000,
            temperature=0.2,
            db=db,
        )
    except Exception as exc:  # noqa: BLE001
        raise TranslateError(
            "翻译失败：AI 服务暂时不可用，请稍后重试。"
        ) from exc
    out = (out or "").strip()
    if not out:
        raise TranslateError("翻译失败：AI 没有返回译文，请稍后重试。")
    return out


def translate_subject_body(
    db: Session, subject: str, body: str, target_code: str
) -> tuple[str, str]:
    """Translate subject+body in one call, markers keep them apart."""
    from app.services import ai_chain

    user = (
        f"{SUBJECT_MARKER}\n{subject}\n{BODY_MARKER}\n{body}"
    )[:MAX_TRANSLATE_CHARS]
    try:
        text = ai_chain.complete(
            [
                {
                    "role": "system",
                    "content": professional_prompt(db, target_code)
                    + "\n\nOutput EXACTLY this format and nothing else:\n"
                    + f"{SUBJECT_MARKER}\n<translated subject>\n"
                    + f"{BODY_MARKER}\n<translated body>",
                },
                {"role": "user", "content": user},
            ],
            max_tokens=3000,
            temperature=0.2,
            db=db,
        )
    except Exception as exc:  # noqa: BLE001
        raise TranslateError(
            "翻译失败：AI 服务暂时不可用，请稍后重试。原文不受影响。"
        ) from exc
    out_subject, out_body = _split(text)
    if not out_body and not out_subject:
        raise TranslateError("翻译失败：AI 没有返回译文，请稍后重试。")
    return out_subject or subject, out_body or body


def translate_chat_text(
    db: Session, text: str, target_code: str,
    context: list[tuple[str, str]] | None = None,
) -> str:
    """Translate one WhatsApp/chat message to professional standard.

    Same senior-translator prompt + editable glossary as mail
    (professional_prompt), plus chat register rules and recent
    conversation context so pronouns, ellipsis and follow-ups stay
    coherent. Context lines are (speaker, text) and are reference
    ONLY — never translated or echoed. Numbers, model names,
    quantities and terms already stated stay exact; nothing is
    added (no prices, discounts, certifications or commitments
    that are not in the original).
    """
    from app.services import ai_chain

    text = (text or "").strip()
    if not text:
        return ""
    target = english_name(target_code)
    system = professional_prompt(db, target_code) + f"""

Chat register (WhatsApp B2B conversation, not a formal letter):
- Concise and natural for chat, still professional and courteous; match the other party's formality level without becoming casual or slangy.
- Use the conversation context below ONLY to resolve references, ellipsis and terminology consistently. Translate ONLY the final message; never repeat or summarize the context.
- Keep emoji, line breaks and punctuation intent as in the original.
- Output ONLY the {target} translation of the final message, nothing else."""
    messages = [{"role": "system", "content": system}]
    if context:
        lines = "\n".join(
            f"{speaker}: {body}" for speaker, body in context[-6:]
            if (body or "").strip()
        )
        if lines:
            messages.append({
                "role": "user",
                "content": (
                    "Conversation context (reference only, do not "
                    "translate):\n" + lines[:4000]
                ),
            })
    messages.append({
        "role": "user",
        "content": text[:MAX_TRANSLATE_CHARS],
    })
    try:
        out = ai_chain.complete(
            messages, max_tokens=1500, temperature=0.2, db=db,
        )
    except Exception as exc:  # noqa: BLE001
        raise TranslateError(
            "翻译失败：AI 服务暂时不可用，请稍后重试。原文不受影响。"
        ) from exc
    out = (out or "").strip()
    if not out:
        raise TranslateError("翻译失败：AI 没有返回译文，请稍后重试。")
    return out
