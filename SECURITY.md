# Security

Hester keeps people's mail and personal data and hands it to AI apps, so
security bugs matter more than any other kind. Thank you for looking.

## Reporting a vulnerability

Please report privately, not in a public issue:

- GitHub: the repository's **Security** tab, **Report a vulnerability**
  (private vulnerability reporting).

Include what an attacker controls (usually: the text of an email or an
invitation someone receives, or an app that was tricked), what they get (data reaching an app
that shouldn't have it, a rule bypassed), and a way to reproduce it: an
`.eml` file, an MCP call, or a test. You'll get an
answer within a week. Fixes are released as soon as they are ready, and you
are credited unless you prefer not to be.

## What counts

The promises are in [docs/SECURITY-MODEL.md](docs/SECURITY-MODEL.md); breaking
any of them is a vulnerability:

1. An app gets only what a rule allows for that app, that collection and that
   item's label. No allow rule overrides a deny rule; a deny rule's own
   `except` list lets through only the app and categories it names.
2. Labels can't be laundered: a record made from an email, or an answer about
   one, is routed as that email.
3. No app can change rules, categories or permissions, or act as the owner.
4. Mail bodies, and the text of invitations from others, never go to an app.
5. Secrets stay in `.env`: never sent to an app, a model or a log.
6. Only the owner can sign in to the website.
7. Nothing an app does sends an email: `mail_draft` only saves a draft.

Out of scope: an attacker who already controls the owner's server or `.env`;
what an app does with data the owner allowed it to see; denial of service by
sending lots of mail.

## Supported versions

Only the latest version on `main` gets fixes.
