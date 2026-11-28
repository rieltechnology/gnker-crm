"""Gmail API client (OAuth 2.0 + Gmail REST API, via httpx).

No tokens are stored here — callers pass the account's decrypted
credentials dict and save refreshed tokens back themselves.
"""

import base64
import time
import urllib.parse

import httpx

from app.config import settings

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPE = "https://www.googleapis.com/auth/gmail.modify"


class GmailApiError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def build_auth_url(state: str) -> str:
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return AUTH_URL + "?" + urllib.parse.urlencode(params)


def exchange_code(code: str) -> dict:
    """Trade an authorization code for access + refresh tokens."""
    resp = httpx.post(
        TOKEN_URL,
        data={
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": settings.google_redirect_uri,
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise GmailApiError(f"token exchange failed: {resp.text[:300]}", resp.status_code)
    data = resp.json()
    return {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token", ""),
        "expires_at": int(time.time()) + int(data.get("expires_in", 3600)),
    }


def refresh_access_token(refresh_token: str) -> dict:
    resp = httpx.post(
        TOKEN_URL,
        data={
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise GmailApiError(f"token refresh failed: {resp.text[:300]}", resp.status_code)
    data = resp.json()
    return {
        "access_token": data["access_token"],
        "expires_at": int(time.time()) + int(data.get("expires_in", 3600)),
    }


def _headers(access_token: str) -> dict:
    return {"Authorization": f"Bearer {access_token}"}


def _check(resp: httpx.Response, what: str):
    if resp.status_code >= 400:
        raise GmailApiError(f"{what} failed ({resp.status_code}): {resp.text[:300]}", resp.status_code)
    return resp.json()


def get_profile(access_token: str) -> dict:
    resp = httpx.get(f"{API_BASE}/profile", headers=_headers(access_token), timeout=30)
    return _check(resp, "get profile")


def list_messages(access_token: str, label_ids: list[str], page_token: str | None = None, max_results: int = 100) -> dict:
    params = {"labelIds": label_ids, "maxResults": max_results}
    if page_token:
        params["pageToken"] = page_token
    resp = httpx.get(f"{API_BASE}/messages", headers=_headers(access_token), params=params, timeout=30)
    return _check(resp, "list messages")


def history_list(access_token: str, start_history_id: str, page_token: str | None = None) -> dict:
    params = {
        "startHistoryId": start_history_id,
        "historyTypes": ["messageAdded", "messageDeleted", "labelAdded", "labelRemoved"],
    }
    if page_token:
        params["pageToken"] = page_token
    resp = httpx.get(f"{API_BASE}/history", headers=_headers(access_token), params=params, timeout=30)
    return _check(resp, "history list")


def get_message_raw(access_token: str, message_id: str) -> dict:
    """Full message: base64url RFC 822 bytes + historyId + labelIds."""
    resp = httpx.get(
        f"{API_BASE}/messages/{message_id}",
        headers=_headers(access_token),
        params={"format": "raw"},
        timeout=30,
    )
    data = _check(resp, "get message")
    raw = base64.urlsafe_b64decode(data.get("raw", ""))
    return {
        "raw": raw,
        "history_id": data.get("historyId", ""),
        "label_ids": data.get("labelIds", []),
        "thread_id": data.get("threadId", ""),
    }


def send_message(access_token: str, mime_bytes: bytes) -> dict:
    raw = base64.urlsafe_b64encode(mime_bytes).decode("ascii")
    resp = httpx.post(
        f"{API_BASE}/messages/send",
        headers=_headers(access_token),
        json={"raw": raw},
        timeout=30,
    )
    return _check(resp, "send message")


def modify_message(access_token: str, message_id: str, add_labels: list[str], remove_labels: list[str]) -> dict:
    resp = httpx.post(
        f"{API_BASE}/messages/{message_id}/modify",
        headers=_headers(access_token),
        json={"addLabelIds": add_labels, "removeLabelIds": remove_labels},
        timeout=30,
    )
    return _check(resp, "modify message")


def batch_modify(access_token: str, message_ids: list[str], add_labels: list[str], remove_labels: list[str]) -> dict:
    """Gmail users.messages.batchModify — up to 1000 ids per call.

    Used by mark-all-read: one call removes UNREAD from a whole batch
    instead of one modify per message.
    """
    resp = httpx.post(
        f"{API_BASE}/messages/batchModify",
        headers=_headers(access_token),
        json={"ids": message_ids, "addLabelIds": add_labels, "removeLabelIds": remove_labels},
        timeout=60,
    )
    return _check(resp, "batch modify messages")


def trash_message(access_token: str, message_id: str) -> dict:
    resp = httpx.post(f"{API_BASE}/messages/{message_id}/trash", headers=_headers(access_token), timeout=30)
    return _check(resp, "trash message")


def untrash_message(access_token: str, message_id: str) -> dict:
    resp = httpx.post(f"{API_BASE}/messages/{message_id}/untrash", headers=_headers(access_token), timeout=30)
    return _check(resp, "untrash message")
