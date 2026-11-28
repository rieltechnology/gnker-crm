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

    def status(self, mailbox, names):
        self.calls.append(("status", mailbox, names))
        return "OK", [b'"Sent Messages" (UIDVALIDITY 123)']

    def select(self, mailbox):
        self.calls.append(("select", mailbox))
        return "OK", [b"1"]

    def uid(self, command, *args):
        self.calls.append(("uid", command, args))
        if command == "search":
            return "OK", [b"1 2"]
        if command == "copy":
            return "OK", [b"[COPYUID 1 2 5]"]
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
