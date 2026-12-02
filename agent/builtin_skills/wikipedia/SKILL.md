---
name: wikipedia
description: a short summary of a topic from Wikipedia (Hebrew or English)
network: [he.wikipedia.org, en.wikipedia.org]
timeout: 30
---
Use it for general-knowledge questions: "who was Golda Meir", "what is a heat pump".
Input: {"query": "<topic>", "lang": "he" or "en"}. lang defaults to the query's language.
Output: {"title", "summary", "url"}. Report the summary briefly with the link. If it
doesn't answer the question, say so: don't make up an answer.
