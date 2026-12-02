---
name: dates
description: date math - days between dates, a date plus or minus days, which weekday a date is
---
Use it instead of counting days yourself: "how many days until 15/3", "what date is 45 days
from today", "what day of the week is 2027-01-01". Work out ISO dates from "Now:" first.
Input, one of:
  {"from": "2026-12-02", "to": "2027-03-15"}   -> days and weeks between them
  {"date": "2026-12-02", "add_days": 45}        -> the date then (negative to go back)
  {"date": "2027-01-01"}                        -> its weekday
Output: {"days": ..., "weeks": ..., "date": ..., "weekday": ...} (the fields that apply).
