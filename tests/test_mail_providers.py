"""Mail beyond Gmail: folders found by their flags, sender checks from the provider's own servers."""

from agent.connectors.drafts import DraftsConfig, DraftsOutbox
from agent.connectors.eml import authserv_matches
from agent.connectors.imap import find_special
from agent.connectors.mailbox import ImapMailbox, MailboxConfig
from agent.folder import detect_authserv

LIST = [rb'(\HasNoChildren) "/" "INBOX"',
        rb'(\HasNoChildren \Drafts) "/" "Brouillons"',
        rb'(\HasNoChildren \Trash) "/" "[Gmail]/&BdAF6QXkBdQ-"',  # a translated name, in modified UTF-7
        rb'(\HasNoChildren \Archive) "." Archive',
        rb'(\HasNoChildren \Sent) "/" "Sent \"Items\""']


class Conn:
    def __init__(self, rows=LIST):
        self.rows, self.calls = rows, []
        self.capabilities = ("IMAP4REV1", "MOVE")

    def __call__(self, host, port, timeout=None):
        return self

    def login(self, user, password):
        pass

    def list(self):
        return "OK", self.rows

    def select(self, mailbox, readonly=False):
        self.calls.append(("select", mailbox))
        return "OK", [b"1"]

    def capability(self):
        return "OK", [b"IMAP4REV1 MOVE"]

    def uid(self, command, *args):
        self.calls.append(("uid", command, *args))
        if command == "SEARCH":
            return "OK", [b"5"]
        return "OK", [b""]

    def append(self, mailbox, flags, when, raw):
        self.calls.append(("append", mailbox))
        return "OK", [b""]

    def logout(self):
        pass


def test_folders_are_found_by_their_flag():
    conn = Conn()
    assert find_special(conn, r"\Drafts") == "Brouillons"
    assert find_special(conn, r"\All", r"\Archive") == "Archive"  # no All Mail: Archive
    assert find_special(conn, r"\Trash") == "[Gmail]/&BdAF6QXkBdQ-"
    assert find_special(conn, r"\Sent") == 'Sent "Items"'
    assert find_special(conn, r"\Junk") is None


def test_drafts_and_mailbox_actions_use_the_found_folders(monkeypatch):
    monkeypatch.setenv("PW", "x")
    conn = Conn()
    DraftsOutbox(DraftsConfig(host="h", user="u", password_env="PW", sender="me@x.example"), connect=conn) \
        .send_email(("a@b.example",), "hi", "body")
    assert ("append", '"Brouillons"') in conn.calls
    box = ImapMailbox(MailboxConfig(host="h", user="u", password_env="PW", archive_to="auto", trash_to="auto"),
                      connect=conn)
    box.archive("email:<m1@x>")
    box.trash("email:<m1@x>")
    moves = [c for c in conn.calls if c[:2] == ("uid", "MOVE")]
    assert [m[3] for m in moves] == ['"Archive"', '"[Gmail]/&BdAF6QXkBdQ-"']


def test_authserv_patterns():
    assert authserv_matches("mx.google.com", "mx.google.com")
    assert authserv_matches("mx3.messagingengine.com", "*.messagingengine.com")
    assert not authserv_matches("messagingengine.com.evil.example", "*.messagingengine.com")
    assert not authserv_matches("evilmessagingengine.com", "*.messagingengine.com")
    assert authserv_matches("b.example", ["a.example", "b.example"])
    assert not authserv_matches("anything", "unknown.invalid")


class Headers(Conn):
    def __init__(self, ids):
        super().__init__()
        self.ids = ids

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b" ".join(str(i).encode() for i in range(1, len(self.ids) + 1))]
        i = int(args[0]) - 1
        header = f"Authentication-Results: {self.ids[i]};\r\n dkim=pass\r\n".encode() if self.ids[i] else b""
        return "OK", [(b"1 (BODY[HEADER.FIELDS (AUTHENTICATION-RESULTS)] {n}", header), b")"]


def test_detect_authserv():
    assert detect_authserv("h", "u", "p", connect=Headers(["mx.example.net"] * 5)) == "mx.example.net"
    mixed = ["mx1.mail.example.net", "mx2.mail.example.net", "mx3.mail.example.net", "mx1.mail.example.net"]
    assert detect_authserv("h", "u", "p", connect=Headers(mixed)) == "*.example.net"
    assert detect_authserv("h", "u", "p", connect=Headers(["a.example", None])) is None  # too few to trust
    spam = ["mx.example.net", "forged.evil", "other.evil", "third.evil"]  # no agreement: trust nothing
    assert detect_authserv("h", "u", "p", connect=Headers(spam)) is None
