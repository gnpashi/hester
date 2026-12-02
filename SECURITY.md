# Security

Hester reads people's email and can act on it, so security bugs matter more
than any other kind. Thank you for looking.

## Reporting a vulnerability

Please report privately, not in a public issue:

- GitHub: the repository's **Security** tab, **Report a vulnerability**
  (private vulnerability reporting).

Include what an attacker controls (usually: the text of an email someone
receives), what they get (data leaving, an action taken, a rule bypassed),
and a way to reproduce it: a plan, an `.eml` file, or a test. You'll get an
answer within a week. Fixes are released as soon as they are ready, and you
are credited unless you prefer not to be.

## What counts

The design is in [SPEC.md](SPEC.md) and the README's "What it does not
protect against". In short, these are the promises; breaking any of them is
a vulnerability:

1. **Email content can't choose actions.** The planner never sees email
   content; text in an email can't make Hester send, archive, delete, run a
   command, write a skill or a memory, or schedule anything.
2. **Labels can't be laundered.** Every value carries where it came from,
   through models, files, skills, scripts, loops and conditions. Data that
   came from an email is routed as email data, always.
3. **The router decides what leaves.** Nothing goes out, by email, HTTP, a
   skill's network access or a file, unless a rule allows it or the owner
   approved that exact action. Deny rules can't be overridden by approval.
4. **Only the owner approves.** Only the owner's own Telegram chat can
   answer an approval question, and no answer means no.
5. **Scripts run only as approved.** A skill's script runs only if the owner
   approved that exact code and those permissions, in the sandbox.
6. **Secrets stay in `.env`.** Keys and passwords never reach a model, a log
   or a Telegram message, nor a skill script in the `docker` or `host`
   sandbox. (The `subprocess` sandbox, for a personal computer, relies on
   the approved code instead: see the README's Skills section.)

Out of scope: an attacker who already controls the owner's server, Telegram
account or `.env`; denial of service by sending lots of mail; the model
writing a poor summary or reply (that's quality, not security, as long as
the promises above hold).

## Supported versions

Only the latest version on `main` gets fixes.
