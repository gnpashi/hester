---
name: attachments
description: find files people sent (PDFs, documents, images) by sender, type or topic
---
Use it for "find the contract Dana sent", "the PDF from the bank last month".
1. fetch folder "all", search "has:attachment" plus what the owner said:
   from:<who>, filename:pdf / filename:docx / filename:xlsx, words, newer_than:<time>.
   limit 10.
2. Report for each email: sender, date, subject and its attachments' file names
   (the email's "attachments" field). Text attachments can be summarized with extract.
The files stay in Gmail: tell the owner which email to open.
