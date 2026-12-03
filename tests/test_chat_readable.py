"""What the owner reads in Telegram: bold that renders, a warning that names
only the senders that are unverified, and follow-ups about earlier mail."""

from agent.approvals.telegram import TelegramApprover, bold_html
from agent.labels import Label, Origin
from agent.summary import unverified_senders


def test_bold_renders_and_nothing_else_gets_through():
    assert bold_html("**Dana**: the meeting") == "<b>Dana</b>: the meeting"
    evil = '**x** <a href="https://evil.example">click</a> & <b>y</b>'
    out = bold_html(evil)
    assert out.startswith("<b>x</b> ") and "<a" not in out and "&lt;a href" in out and "&amp;" in out
    assert bold_html("2 ** 3 and a ** b") == "2 ** 3 and a ** b"  # not bold: spaces inside


class Api:
    def __init__(self, fail_html=False):
        self.sent, self.fail_html = [], fail_html

    def __call__(self, method, params):
        if self.fail_html and params.get("parse_mode"):
            raise RuntimeError("Bad Request: can't parse entities")
        self.sent.append(params)
        return {"message_id": 1}


def test_say_sends_bold_as_html_and_plain_text_as_before():
    api = Api()
    TelegramApprover(call=api, chat_id=1).say("**Dana** wants Tuesday <3")
    TelegramApprover(call=api, chat_id=1).say("Done.")
    assert api.sent[0]["parse_mode"] == "HTML" and api.sent[0]["text"] == "<b>Dana</b> wants Tuesday &lt;3"
    assert "parse_mode" not in api.sent[1] and api.sent[1]["text"] == "Done."


def test_say_falls_back_to_plain_text():
    api = Api(fail_html=True)
    TelegramApprover(call=api, chat_id=1).say("**Dana** wants Tuesday")
    assert api.sent == [{**api.sent[0], "text": "**Dana** wants Tuesday"}] and "parse_mode" not in api.sent[0]


def test_the_warning_names_only_unverified_senders():
    label = Label.of(Origin("email:1", sender="noreply@github.com", sender_verified=True)) | Label.of(
        Origin("email:2", sender="mallory@evil.example", sender_verified=False))
    d = label.to_dict()
    assert d["sender_verified"] is False and d["senders"] == ["mallory@evil.example", "noreply@github.com"]
    assert unverified_senders(d) == ["mallory@evil.example"]
    # a reminder saved before this change has only the full list
    assert unverified_senders({"senders": ["a@x.example"], "sender_verified": False}) == ["a@x.example"]
