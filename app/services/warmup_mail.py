"""Warm-up mail classification for the inbox list.

e-warmup pool mail lands in the same INBOX as real mail; unmarked, it
buries genuine replies (the user's 2026-12-08 concern). A message
counts as warm-up when the mailbox itself filed it under the
E-Warmup folder, or a sender/recipient domain is a known warm-up
pool domain.

The rules stay specific — exact domains plus narrow patterns — so a
real sender is never swept in by a loose substring. To recognize a
new pool, add its domain to WARMUP_DOMAINS.

This only labels mail for display and badge counting. It never
deletes, moves, or marks anything read, and the 开发信回信 monitor
keeps its own sender/thread matching (sequence_replies.py).
"""

import re

WARMUP_FOLDER = "E-Warmup"

# Pool domains observed in the synced mailbox (2026-12-16).
WARMUP_DOMAINS = {
    "warm-up.online",
    "seedlist-warmup.org",
    "e-warmup.net",
    "email-warmup.org",
    "domain-warmup.org",
    "seedlist.info",
    "huntseed.cloud",
}

_DOMAIN_RE = re.compile(r"@([\w.-]+)")


def _domains_in(addresses: str) -> list[str]:
    return [d.lower().strip(">.") for d in _DOMAIN_RE.findall(addresses or "")]


def _is_warmup_domain(domain: str) -> bool:
    if domain in WARMUP_DOMAINS:
        return True
    if "warm-up" in domain or "-warmup." in domain:
        return True
    return domain.startswith("seedlist")


def is_warmup_message(message) -> bool:
    """True when the message is warm-up pool mail (either direction:
    incoming pool senders, or outgoing mail addressed to the pool)."""
    if (getattr(message, "folder", "") or "") == WARMUP_FOLDER:
        return True
    for field in ("sender", "recipients"):
        for domain in _domains_in(getattr(message, field, "") or ""):
            if _is_warmup_domain(domain):
                return True
    return False


def warmup_ids(messages) -> set[int]:
    return {m.id for m in messages if is_warmup_message(m)}


def count_non_warmup_unread(messages) -> int:
    """Unread count with warm-up mail left out — the sidebar badge
    should mean "real mail waiting", not pool traffic."""
    return sum(
        1 for m in messages if not m.is_read and not is_warmup_message(m)
    )
