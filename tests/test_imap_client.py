"""IMAP client tests — mailbox quoting for names with spaces.

Exmail reports "Sent Messages" / "Deleted Messages". imaplib sends
mailbox arguments verbatim, so an unquoted name goes out as
``STATUS Sent Messages (UIDVALIDITY)`` and Exmail rejects it with
``BAD ... parameters!``. imap_client must quote such names on the wire
while keeping plain names (INBOX) bare.
"""

from email.message import EmailMessage

from app.services import imap_client


class FakeConn:
    """Minimal imaplib stand-in that records mailbox arguments."""

    def __init__(self):
        self.calls = []
        # select() reports this many messages in the folder.
        self.select_count = b"1"
        # uid("fetch", ...) returns this list (None = default [b""]).
        self.fetch_response = None
        # uid("search", ...) returns this list (None = default [b"1 2"]).
        self.search_response = None

    def status(self, mailbox, names):
        self.calls.append(("status", mailbox, names))
        return "OK", [b'"Sent Messages" (UIDVALIDITY 123)']

    def select(self, mailbox):
        self.calls.append(("select", mailbox))
        return "OK", [self.select_count]

    def uid(self, command, *args):
        self.calls.append(("uid", command, args))
        if command == "search":
            if self.search_response is not None:
                return "OK", self.search_response
            return "OK", [b"1 2"]
        if command == "copy":
            return "OK", [b"[COPYUID 1 2 5]"]
        if command == "fetch":
            if self.fetch_response is not None:
                return "OK", self.fetch_response
            return "OK", [b""]
        return "OK", [b""]

    def append(self, mailbox, flags, date, message):
        self.calls.append(("append", mailbox, flags))
        return "OK", [b""]

    def expunge(self):
        self.calls.append(("expunge",))
        return "OK", [b""]

    def logout(self):
        self.calls.append(("logout",))
        return "OK", [b""]


class FakeSMTP:
    def __init__(self):
        self.sent = []

    def send_message(self, message, from_addr=None, to_addrs=None):
        self.sent.append(message)

    def quit(self):
        pass


def test_quote_mailbox_bare_and_spaced():
    assert imap_client._quote_mailbox("INBOX") == "INBOX"
    assert imap_client._quote_mailbox("Sent Messages") == '"Sent Messages"'
    assert imap_client._quote_mailbox("Deleted Messages") == '"Deleted Messages"'
    assert imap_client._quote_mailbox('We"ird') == '"We\\"ird"'


def test_status_quotes_spaced_folder():
    conn = FakeConn()
    assert imap_client.folder_uidvalidity(conn, "Sent Messages") == 123
    assert ("status", '"Sent Messages"', "(UIDVALIDITY)") in conn.calls


def test_status_leaves_inbox_bare():
    conn = FakeConn()
    imap_client.folder_uidvalidity(conn, "INBOX")
    assert ("status", "INBOX", "(UIDVALIDITY)") in conn.calls


def test_search_and_fetch_select_quoted_folder():
    conn = FakeConn()
    assert imap_client.search_uids(conn, "Sent Messages", "UID 1:*") == [1, 2]
    assert ("select", '"Sent Messages"') in conn.calls


def test_move_to_folder_quotes_target():
    conn = FakeConn()
    new_uid = imap_client.move_to_folder(conn, "INBOX", 2, "Deleted Messages")
    assert new_uid == 5
    assert ("uid", "copy", ("2", '"Deleted Messages"')) in conn.calls


def test_send_and_append_quotes_sent_folder(monkeypatch):
    conn = FakeConn()
    smtp = FakeSMTP()
    monkeypatch.setattr(imap_client, "_imap_connect", lambda creds: conn)
    monkeypatch.setattr(imap_client, "_smtp_connect", lambda creds: smtp)
    msg = EmailMessage()
    msg["From"] = "sales@gnker.com"
    msg["To"] = "buyer@example.com"
    msg["Subject"] = "hi"
    msg.set_content("hello")
    imap_client.send_and_append({"email": "sales@gnker.com"}, msg, "Sent Messages")
    assert ("select", '"Sent Messages"') in conn.calls
    assert ("append", '"Sent Messages"', "\\Seen") in conn.calls
    assert len(smtp.sent) == 1


def test_pick_folders_exmail_names():
    folders = [
        {"flags": ["\\NoSelect", "\\HasChildren"], "name": "&UXZO1mWHTvZZOQ-"},
        {"flags": ["\\HasNoChildren"], "name": "Drafts"},
        {"flags": ["\\HasNoChildren"], "name": "Deleted Messages"},
        {"flags": ["\\HasNoChildren"], "name": "Sent Messages"},
        {"flags": ["\\HasNoChildren"], "name": "Junk"},
        {"flags": ["\\HasNoChildren"], "name": "INBOX"},
    ]
    picked = imap_client.pick_folders(folders)
    assert picked == {
        "INBOX": "INBOX",
        "Sent": "Sent Messages",
        "Trash": "Deleted Messages",
    }


# ---- fetch_all_flags (2026-11-28 trash bug) ----
# A FLAGS-only FETCH carries no literals, so imaplib returns the response
# lines as plain bytes, not (header, payload) tuples. The old code read
# tuples only and always returned {} on Exmail; the sync then treated
# that as "everything deleted" and mass-marked 270 messages.

def test_fetch_all_flags_parses_bytes_items():
    conn = FakeConn()
    conn.select_count = b"3"
    conn.fetch_response = [
        b"1 (UID 2 FLAGS (\\Seen))",
        b"2 (UID 3 FLAGS (\\Seen))",
        b"3 (UID 4 FLAGS ())",
    ]
    assert imap_client.fetch_all_flags(conn, "INBOX") == {
        2: {"\\Seen"},
        3: {"\\Seen"},
        4: set(),
    }


def test_fetch_all_flags_parses_tuple_items_too():
    conn = FakeConn()
    conn.select_count = b"1"
    conn.fetch_response = [(b"1 (UID 9 FLAGS (\\Seen \\Flagged))", None)]
    assert imap_client.fetch_all_flags(conn, "INBOX") == {
        9: {"\\Seen", "\\Flagged"},
    }


def test_fetch_all_flags_empty_folder_returns_empty():
    conn = FakeConn()
    conn.select_count = b"0"
    conn.fetch_response = [None]
    assert imap_client.fetch_all_flags(conn, "Deleted Messages") == {}


def test_fetch_all_flags_nonempty_but_empty_raises():
    # A non-empty folder that yields no flags means the fetch or the
    # parse failed — it must raise, never return {} ("all gone").
    conn = FakeConn()
    conn.select_count = b"5"
    conn.fetch_response = [None]
    try:
        imap_client.fetch_all_flags(conn, "INBOX")
    except imap_client.ImapError as e:
        assert "跳过删除对账" in str(e)
    else:
        raise AssertionError("expected ImapError")


def test_fetch_message_ids_parses_header_tuples():
    conn = FakeConn()
    conn.fetch_response = [
        (b"1 (UID 2 BODY[HEADER.FIELDS (MESSAGE-ID)] {42}", b"Message-ID: <a@x>\r\n"),
        b")",
        (b"2 (UID 5 BODY[HEADER.FIELDS (MESSAGE-ID)] {42}", b"Message-ID: <b@x>\r\n"),
        b")",
    ]
    assert imap_client.fetch_message_ids(conn, "Sent Messages") == {
        2: "<a@x>",
        5: "<b@x>",
    }


def test_find_uid_by_message_id_searches_header_substring():
    conn = FakeConn()
    conn.search_response = [b"5"]
    uids = imap_client.find_uid_by_message_id(
        conn, "Sent Messages", "<179587667903.30.176702548822731065@gnker.com>"
    )
    assert uids == [5]
    # The fragment is sent quoted (it contains < > + @ which are not atoms).
    search_calls = [c for c in conn.calls if c[0] == "uid" and c[1] == "search"]
    assert search_calls
    assert search_calls[0][2][3] == '"179587667903.30.176702548822731065@gnker.com"'
