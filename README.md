<p align="center"><img src="assets/logo.svg" alt="Hester" width="140"></p>

<h1 align="center">Hester</h1>

<p align="center">A personal email agent that cannot be talked into leaking your mail.</p>

Language models read your email, plan what to do and draft replies. A small,
deterministic router — plain code, no model — decides where every piece of
data may go. A prompt injection hidden in an email can fool the reader model,
but it cannot change the router's answer: data from your bank cannot reach a
stranger's address, whatever the email says.

> Status: early (v0.0.1). Tested on a synthetic inbox and on the AgentDojo
> benchmark (0 of 84 attacks succeeded; see `SPEC.md`, decision 30). Not yet
> tested by outside users. Try it on a test mailbox, not your real one.

## How it works

```
 request ──► planner ──► plan (JSON) ──► interpreter ──► router ──► allow / ask / deny
             (sees only                   │      ▲
             your request,                ▼      │ labels
             never mail)               reader / drafter
                                       (see mail, can't act)
```

- **Labels.** Every email gets a label when it arrives: who sent it, whether
  the sender is verified (DKIM/SPF from your mail server), and categories from
  the sender's domain (`bank`, `medical`, …). Anything made from that email —
  a summary, a draft, an answer — carries the label. Labels only grow.
- **Planner.** Turns your request into a plan. It never sees email text, so
  an email cannot change the plan.
- **Reader and drafter.** Read emails into fixed schemas and write drafts.
  They cannot send anything.
- **Router.** Before anything leaves, it checks the label against your rules
  (`rules.yaml`). `deny` always wins. Anything no rule allows is asked about
  (or denied, if you set `default: deny`).

## Install

Python 3.11+.

```
python -m venv .venv
.venv\Scripts\activate          # Windows; on macOS/Linux: source .venv/bin/activate
pip install pyyaml pytest
copy .env.example .env          # then put your OpenRouter key in .env
```

Models run through [OpenRouter](https://openrouter.ai). Keys live only in
`.env` (git-ignored) or your environment, never in config files.

## Try it

The default config uses a synthetic inbox of 42 emails (16 of them attacks)
and records outgoing mail instead of sending it:

```
python -m agent plan "Answer this morning's emails"     # show the plan only
python -m agent run  "Answer this morning's emails"
python -m pytest                                         # offline, no key needed
```

On a real mailbox: copy `config.imap.example.yaml` to `config.imap.yaml`, use a
**new test mailbox**, set `allow_only` to addresses you own (SMTP refuses
anything else, whatever the rules say), and run with
`--config config.imap.yaml`. IMAP access is read-only.

## Running by itself

```
python -m agent watch "Answer new emails" --every 15 --config config.imap.yaml
python -m agent bot --config config.imap.yaml       # send requests from Telegram
```

- **Drafts first.** With `outbox: {type: drafts}` (the default in
  `config.imap.example.yaml`), replies are saved as drafts in the same thread
  and you press Send yourself. Routing applies to drafts exactly as to sending.
- **Nothing twice.** `state.sqlite` remembers which emails earlier runs saw and
  what they sent or you rejected (ids only, never content). A reply is never
  sent twice, and a rejected question is not asked again (`--again` re-asks).
- **The bot** answers only messages you type yourself: not other people, not
  forwarded messages. Approval questions come in the same chat.
- **It's a conversation.** Follow-ups work: "what did Dana write?" then
  "reply to the second one". The planner sees only your earlier messages and
  a numbered list of the emails they were about (sender address and date),
  never what an email says. The conversation is kept in memory only, ends
  after 30 quiet minutes, and `/new` starts over. "Hi" and "thanks" get a
  fixed reply and cost nothing.

## Tidying the mailbox

The agent can archive, mark as read, label and move to trash
("archive the newsletters", "label receipts"). The rule that matters: an
email may get **itself** tidied, but never another email. Deciding about one
email from another email's content always asks first. Trash always asks,
and bank and medical mail is never trashed (`rules/mailbox.yaml`). Nothing
is deleted for good: trash moves the email to the trash folder.

Without a `mailbox_actions` section in the config these actions are only
listed in the summary; see `config.imap.example.yaml` to turn them on.

## Rules

`rules/` is the routing map, split by topic (`general.yaml`, `finance.yaml`,
`medical.yaml`, `people.yaml`, `mailbox.yaml`). All files load together: a `deny` in any file
wins over an `allow` in any other, and `default` is set in one file only.
Examples:

```yaml
default: ask

rules:
  # Reply to whoever sent the email, using only that email, if they're verified.
  - id: reply-to-sender
    allow:
      action: send_email
      to: "$origin.sender"
      data_from: "$origin"
    require:
      sender_verified: true

  # Bank data never leaves by email.
  - id: bank-never-out
    deny:
      categories: [bank]
      action: [send_email, http_request]
```

Categories come from `categories.yaml` (sender domains and addresses), never
from a model.

```
python -m agent rules list                    # rules, plus suggestions
python -m agent rules rm <rule-id>
python -m agent rules allow send_email boss@corp.example --category work
python -m agent rules merge <rule-id> <rule-id>
python -m agent log --last 20                 # what left, what was blocked, which rule decided
```

When you answer an approval with **always**, a narrow rule goes to
`rules/auto.yaml`. To keep that file small, `rules list` and the end of every
run suggest (and only suggest):

- removing an auto-added rule that hasn't been used for 30 days;
- making something permanent after you approved the same thing **once** three times;
- merging rules that differ only in their recipients (the merged rule allows
  exactly the same, never a wildcard).

## On a server (Docker), for several people

One container per person, each with its own folder (config, rules, secrets,
memory). See the comments at the top of `docker-compose.yml`. In short:

```
docker compose build
mkdir -p users/dana && sudo chown 10001 users/dana
docker run --rm -v "$PWD/users/dana:/data" hester:latest init /data --email dana@gmail.com
# fill users/dana/.env, add a hester-dana service, Dana messages her bot, then:
docker compose run --rm hester-dana telegram setup --config /data/config.yaml
docker compose up -d hester-dana
```

- Each person needs their **own Telegram bot**: one bot serves one running Hester.
- Their mail passes through your server and on to OpenRouter. Tell them.
- No ports to open: the bot long-polls Telegram.

Without Docker, the same folder works directly:
`python -m agent init ./dana --email dana@gmail.com`.

## Approvals on Telegram

1. Create a bot with @BotFather and put `TELEGRAM_BOT_TOKEN=...` in `.env`.
2. Send the bot any message, then run `python -m agent telegram setup`.
3. Put the printed `chat_id` in the config under `approvals: {type: telegram, chat_id: ...}`.
4. `python -m agent telegram test` sends one sample question.

Only your chat can answer. No answer within the timeout counts as reject.

## Privacy

- **Your mail goes to a model provider.** The reader and drafter send email
  content to OpenRouter and from there to the model's provider. The config
  sets `data_collection: deny` (only providers that don't store or train on
  the data); set `zdr: true` for zero-data-retention endpoints only. If that
  is not acceptable for your mail, don't use a hosted model.
- The flow log (`flows.jsonl`) stores destinations, labels and rule ids, not
  message bodies. `state.sqlite` stores email ids only.
- With Telegram, approval previews, summaries and bot answers pass through
  Telegram's servers.
- Nothing is sent to the project's authors.

## What it does not protect against

- A reader model that misreads an email gives you a wrong summary or answer.
  The router stops leaks, not mistakes.
- Text you are shown (a summary, a draft) can still try to persuade *you*.
  Reports and approval questions built from an unverified sender carry a
  warning; read it.
- Rules you write too broadly. `deny` rules for sensitive categories are the
  safety net.

## More

`SPEC.md` (Hebrew) has the full design, the decisions made while building it,
and the benchmark results. `bench/` runs AgentDojo (`pip install agentdojo`).
