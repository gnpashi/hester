---
name: person-summary
description: everything going on with one person or company - the recent mail both ways, summarized
---
Use it for "what's going on with Dana", "summarize my mail with the accountant".
The owner's memory may say who someone is ("Dana is my accountant: dana@x.com").
1. fetch folder "all", search "from:<address or name> OR to:<address or name>
   newer_than:90d", limit 20.
2. draft kind "summary" with inputs: the emails (their subject and body), instructions:
   "What is open, what was agreed, what the owner owes or is owed, with dates. Short."
3. Report the summary.
