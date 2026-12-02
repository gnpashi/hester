---
name: reply-drafts
description: draft replies to the new mail that needs an answer, for the owner to check and send
---
Use it for "answer my mail", "draft replies", "what should I answer".
1. fetch unread (add "new": true when it runs on a schedule).
2. for_each: extract triage_v1. if needs_reply: draft kind "reply" with inputs [the
   email, its summary] and instructions that follow the owner's memory (tone, language,
   signature), then send_email to the email's sender, in_reply_to the email.
   The settings decide if it is sent or saved as a draft; the rules ask the owner when
   needed. Never write to anyone other than the sender.
3. Report who got a draft and one line on each one that was skipped and why.
