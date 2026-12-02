---
name: sent-followups
description: what the owner sent in the last weeks that may still be waiting for an answer
---
Use it for "who didn't answer me", "what am I waiting on".
1. fetch folder "sent", search "newer_than:14d older_than:2d", limit 30.
2. for_each: extract answer_v1, question: "Does this email ask the recipient for
   something or wait for an answer? If yes: whom, and what, in one line."
3. fetch folder "inbox" with search "newer_than:14d", limit 100: the replies that came.
   Report the sent emails that wait for an answer, with recipient and date, and say
   that the owner should check which of them were already answered (the replies list
   is under it, newest first). Don't send reminders unless the owner asks.
