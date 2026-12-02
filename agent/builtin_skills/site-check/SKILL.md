---
name: site-check
description: ping a website - is it up, its HTTP status and how fast it answered
network: ["*"]
timeout: 40
---
Use it when the owner writes "ping <site>", "is example.com up", "check my site".
Input: {"url": "example.com"} or {"url": ["a.com", "b.org"]} (up to 5).
Output: {"results": [{"url", "up", "status", "ms", "final_url" or "error"}]}.
Report briefly: up or down, the status and the time. Only public sites: addresses
inside a private network are refused.
