---
name: receipts
description: collect invoices and receipts from mail into receipts.json (vendor, amount, date)
---
Use it for "collect my receipts", "what did I pay this month", "save the invoices".
1. fetch with folder "all", search:
   "(חשבונית OR קבלה OR invoice OR receipt OR "order confirmation") newer_than:31d"
   (change the time to what the owner asked), limit 50.
2. for_each: extract with schema answer_v1, question:
   "Is this an invoice or receipt? If yes: vendor, total amount with currency, date, and
   what it was for, in one line."
3. if the extract is relevant: write_file "receipts.json" mode append, data: the
   extract's "answer". Then report the lines, and a total per currency (use the
   calculator skill for the sum).
