---
name: inbox-cleanup
description: archive old newsletters and promotions from the inbox (nothing is deleted)
---
Use it for "clean my inbox", "archive the promotions".
1. fetch with search "category:promotions older_than:3d" (and, as a second fetch,
   "category:social older_than:7d" or newsletters the owner names), limit 100.
2. for_each: archive. Never trash unless the owner explicitly says delete.
3. Report how many were archived, by sender (the summary already lists them).
Archived mail stays in "All Mail" and can be found with mail-search.
