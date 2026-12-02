---
name: skill-creator
description: how to create a good skill when the owner asks for a new one
---
Use it when the owner asks to make, teach or save a skill, a procedure or a routine.
Decide what kind of skill it is:
  A. Instructions only (most skills, all mail skills): numbered steps written with the
     plan steps above - fetch (with Gmail "search" and "folder"), for_each, extract,
     draft, if, act (send_email, archive, label, remind, write_file), skill, report.
     No script. It can do everything the agent can, under the same rules.
  B. A script: only for exact computation or a public web service. Python 3 standard
     library, JSON in on stdin, JSON out on stdout, no files, no secrets, no mail
     access. Everything that changes between uses (a city, a site, a date) comes in
     the input. network: the exact hosts, ["*"] only if it must reach any site the
     owner names, omitted if none.
Before creating: check the skills above. If one already does it, use it, or change
it only if the owner asked for a change.
Write it with save_skill:
  name: short, lowercase-with-dashes, in English, e.g. "weekly-report".
  description: one line saying when to use it (the planner chooses skills by it).
  instructions: when to use it, then numbered steps with the exact searches and
     fields, what to report, and what it must never do. Use the owner's preferences
     from the memory. Keep it under 30 lines.
After saving, report what the skill does and how to use it (e.g. "say: weekly
report"). A script only runs after the owner reads and approves it.
