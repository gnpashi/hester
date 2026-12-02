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
- **Several requests at once.** Send the next request without waiting: each
  one runs on its own (up to 4 at a time), and its answer and approval
  questions come as a reply to the message that started it. A server task
  waiting for your approval doesn't hold up "what came today?". If you turn
  on topics for the bot's chat in Telegram, each topic is its own
  conversation.
- **Reminders.** "Remind me tomorrow at 9 to call the bank", "every day at
  18:00 ...", "in 20 minutes ...". They come to the chat (and topic) where
  you asked. `/reminders` lists them, each with its own `/cancel_<n>`. The
  time always comes from your request; a reminder's text can come from an
  email ("remind me about Dana's email on Sunday"), and then it carries the
  unverified-sender warning when it goes off.
- **Scheduled tasks.** "Every morning at 7 tell me what came in since
  yesterday", "on Sunday at 9 archive the newsletters". At that time the
  request runs by itself, as if you had typed it, and goes through the same
  rules and approvals. They are listed under `/reminders` with a
  `/cancel_<n>` each.
- **Memory.** "Remember that my accountant is dana@example.com", "when I say
  'morning routine' I mean: what came in, and my reminders for today". The
  planner sees these facts on every request. `/memory` lists them, each with
  its own `/forget_<n>`, or ask "forget that ...". She also remembers on her
  own lasting things your requests say ("send it to Dana, my accountant"),
  and the reply shows each one with its `/forget_<n>`. Only your own words go in:
  nothing an email says can be remembered or scheduled, because both are
  instructions the agent follows later.

## Files

"Save today's senders in contacts.json", "log my weight 80.5 in
health/weight.json", "what's in contacts.json?". The agent writes JSON (and
.txt, .md, .csv) in the `files/` folder next to the config, and can read it
back to answer or update it.

- The file name is always plain text from your request, kept inside
  `files/` (no `..`, no absolute paths, at most two folders deep, 1 MB a file).
- **The label stays with the data.** `files/.labels.json` remembers which
  emails each file's content came from. Reading the file gives that label
  back, so writing bank mail to a file and emailing the file later is still
  blocked by the bank rule. Writing email data to a file is routed like any
  other action (it asks unless a rule allows `write_file`); your own values
  are written without asking.

## Skills

A skill is a procedure you give the agent: instructions in your words, and
optionally a small Python script. "Make a skill called weather that gets the
forecast for a city from api.open-meteo.com", or "make a skill
'morning-routine': what came in since yesterday and my reminders for today".
Then just ask ("what's the weather in Haifa?") and the planner uses it.

**Built in** (in `agent/builtin_skills/`, ready to use, no approval needed
since they come with the code you installed):

| Skill | What | Reaches |
|---|---|---|
| `mail-search` | find mail anywhere (old, archived, sent) and answer from it | nothing |
| `attachments` | find files people sent, by sender, type or topic | nothing |
| `receipts` | invoices and receipts into `receipts.json`, with totals | nothing |
| `reply-drafts` | draft replies to new mail that needs an answer | nothing |
| `inbox-cleanup` | archive old promotions and newsletters (never deletes) | nothing |
| `sent-followups` | what you sent that may still wait for an answer | nothing |
| `person-summary` | what's going on with one person, both ways | nothing |
| `skill-creator` | how to make a good new skill when you ask for one | nothing |
| `calculator` | exact arithmetic: "15% of 340" | nothing |
| `dates` | days between dates, a date plus N days, weekdays | nothing |
| `weather` | now and up to 7 days, any city (Hebrew or English) | Open-Meteo |
| `wikipedia` | a short summary of a topic, Hebrew or English | Wikipedia |
| `exchange-rates` | "100 dollars in shekels" (ECB daily rates) | Frankfurter |
| `shabbat-times` | candle lighting, havdalah, parasha, holidays | Open-Meteo, Hebcal |
| `site-check` | ping a site: up or down, status, response time (public sites only) | the site you name |
| `morning-routine` | instructions only: new mail since last evening, what needs a reply | nothing |

The mail skills are instructions only: they use the same steps as any
request (search, read, draft, archive), under the same rules and approvals.
They work because fetch can search the whole mailbox with Gmail's own
syntax (`from:dana has:attachment older_than:1y`) and read sent mail and
all mail, not only the last two days of the inbox.

None of them needs a key. What you ask them (a city, a topic) goes to that
service; their answers count as untrusted web data. Turn them all off with
`skills: {builtin: false}` in the config. Your own skills can't take their
names.

Each skill is a folder `skills/<name>/` with `SKILL.md` (a description, what
the script may reach, then the instructions) and an optional `script.py`
that reads JSON on stdin and prints its answer. You can write them by hand
too. `/skills` lists them.

What keeps a script safe:

- **You read and approve the exact code.** A new or changed script is sent
  to you in full in Telegram (or `python -m agent skills approve <name>` for
  one you wrote by hand). The approval is tied to a hash of the code and its
  permissions: change either, and it won't run until you approve it again.
  There is no "approve always" for code.
- **Only your words make or change skills.** Nothing an email says can
  create a skill or edit its instructions.
- **Data goes in as data.** Input is JSON on stdin, never part of a command
  line, so email text can't become code.
- **Labels go through.** The answer carries the labels of what went in, so a
  script can't wash email data. A script that uses the network adds a "web"
  label: its answer is treated like untrusted mail.
- **The network is an action.** A script that declares hosts (`network:
  [api.open-meteo.com]`) sends its input there, so the rules decide, like for
  an email: asked by default when the input came from your mail, with
  "approve always" making a rule for that host. A script that must reach
  whatever site you name (like a ping) declares `network: ["*"]` ("ANY
  website" in the approval); then anything from your mail sent through it
  is always asked about.
- **No silent changes.** The agent changes a skill only when you ask. A
  changed script, or new permissions, need your approval again, and the
  question says what changed.
- **A sandbox.** `skills.sandbox` in the config:
  - `docker`: a throwaway container per run, no network unless declared,
    read-only, no capabilities, 128 MB, user nobody.
  - `host`: the same container, started by `hostd.py` on the server. This is
    the default when server commands are on. Use it on a server: inside
    Hester's own container a script could read her folder.
  - `subprocess`: the default otherwise, for your own computer. A plain
    Python process with no keys in its environment, an empty folder and a
    time limit. It does not block the network or files: there, the
    approved code is the protection.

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

**A new install asks about everything.** Its rules (`agent/starter_rules/`)
allow nothing and only deny: bank and medical data never leave, and bank or
medical mail is never trashed. `own_data: ask` means even what you write
yourself ("email Bob that I'm late") is asked about before it is sent. Each
"Always approve" adds one narrow rule to `rules/auto.yaml`, so Hester asks
less as you teach her. When you trust her with your own words, set
`own_data: allow`. Saving files, reminders and running skills on your own
words are never asked about: nothing leaves.

`rules/` is the routing map, split by topic. All files load together: a
`deny` in any file wins over an `allow` in any other, and `default` and
`own_data` are each set in one file only. Rules name your own words as the
category `own`. The `rules/` folder in this repo is a fuller example set
(used by the tests). Examples:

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

## Your own Hester on a server (one command)

On a fresh Linux VPS (Ubuntu/Debian):

```
curl -fsSL https://raw.githubusercontent.com/gnpashi/hester/main/install.sh | bash
```

Choose **1. Just me**. A wizard in the terminal walks you through it, and
checks each answer before saving it:

1. your Gmail address and an **app password** (with the links; a real login
   to Gmail checks it);
2. an **OpenRouter key** (checked with OpenRouter) and the model;
3. a **Telegram bot** from @BotFather (checked with Telegram);
4. a link that opens your bot with a one-time code: press Start, and Hester
   greets you. Only whoever opens that link becomes the owner.

Hester then runs in one locked-down container (no ports, no capabilities,
read-only system, 256 MB). Everyday commands, in `~/hester`:

```
./hester status | logs | log | rules list | setup | update | stop | start
```

Running the install command again updates Hester and keeps your keys, rules
and memory. Without the installer: see the top of `docker-compose.single.yml`,
or without Docker, `python -m agent setup` then `python -m agent bot`.

### Commands on your server (optional)

`./hester commands on` (or "yes" during the install) lets you manage the
server from Telegram:

> You: the website is down, fix it
> Hester: Server task, step 1: is nginx running? `systemctl status nginx` → [Approve once] [Reject]
> You: Approve
> Hester: step 2: `systemctl restart nginx` → Approve
> Hester: nginx had stopped; I restarted it and it's up. Commands: …

Server work goes to a **separate server agent** that works in steps (run a
command, read the output, choose the next), up to 12 commands a task. It
never sees email: it gets only your request and the server's own output.

Why an email can never do this:
- The command must be fixed text the planner wrote from **your** message. It
  can't contain anything from an email, by construction.
- A command inside a loop over emails, or after an "if" on what an email said,
  is refused.
- **Every** command is asked in Telegram with its exact text. There is no
  "approve always", and no rule can let one run by itself.
- It runs through a small service on the server (`hostd.py`, as root) that
  only Hester's container can reach, and that keeps its own record of every
  command: `./hester commands log`. `./hester commands off` turns it off.

Hester's container itself still sees only its own folder.

## A server for several people (self-hosted)

The same install command; choose **2. A server for several people**
(needs Docker 26+). It asks for the address for invite links (optional), your name and an admin
password, then starts everything. Running it again updates Hester and keeps
all agents, keys and memory. By hand: see the top of `docker-compose.yml`.

The admin page is private: `ssh -L 8080:127.0.0.1:8080 you@server`, then open
http://localhost:8080.

**What runs, and why it's split this way:**

- **`hester-admin`**, the admin page. You create agents there (Gmail address,
  model and limits, OpenRouter key, Telegram bot token), start and stop them,
  edit rules and see crashes. It starts **one container per agent** through
  `docker-proxy`. Never public.
- **One container per agent** (`hester-agent-<name>`): it sees only its own
  folder, runs as a regular user with no capabilities and a read-only root,
  has 256 MB / half a CPU / 128 processes, and sits on an egress-only network
  where agents can't reach each other. No secrets in its environment.
- **`hester-join`**, the invite pages, the only public part (HTTPS by Caddy
  when you give an address). It has **no Docker access**: it only saves the
  person's Gmail app password and Telegram chat, and the admin side starts
  their container.

**Adding a person:** create the agent → **Create invite link** → send it.
The link opens a step-by-step guide: they create a Gmail app password (checked
against Gmail before it's saved), agree to where their mail goes, open their
bot from the page and press Start. Their Hester starts by itself. The link
is valid 7 days, stored only as a hash, and dies once setup is done. Only
whoever opened the bot through that link can become its owner.

**Good to know:**
- The admin password is set on the command line only, stored as a scrypt
  hash; 5 wrong passwords lock that address for 15 minutes.
- Keys are never shown again after they're saved.
- The admin page shows crashes and logs, not what people asked or got.
- Each person needs their **own Telegram bot** (from @BotFather).
- Their mail passes through your server and on to OpenRouter. The invite page
  tells them so and asks them to agree.
- Whoever controls `hester-admin` can create containers, which on Docker means
  control of the server. That's why it's never public.

Without Docker (development): `python -m agent admin password --home ./hester-home`,
then `python -m agent admin serve --home ./hester-home` (each bot is a local
process). A single folder also still works by itself:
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
