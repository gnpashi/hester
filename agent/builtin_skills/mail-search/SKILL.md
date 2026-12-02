---
name: mail-search
description: find emails anywhere in the mailbox (old, archived, sent) and answer questions from them
---
Use it for "find the email from the plumber", "what did the bank say about the loan",
"when is my flight" - anything older than today or not in the inbox.
1. Turn the request into one Gmail search: from:, to:, subject:, has:attachment,
   filename:pdf, newer_than:30d / older_than:1y, words and "exact phrases", OR, -word.
   Use folder "all" (archived mail too) unless the owner means the inbox; "sent" for
   mail the owner sent. limit 10 to 20.
2. for_each result: extract with schema answer_v1 and the owner's question in the
   owner's words.
3. Report the answers that are relevant, each with the sender and date. If nothing
   matched, report that and the search you used, so the owner can refine it.
Read-only: never reply, archive or change anything here.
