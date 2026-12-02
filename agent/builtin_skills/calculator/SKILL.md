---
name: calculator
description: exact arithmetic (percentages, sums, unit math) instead of guessing numbers
---
Use it whenever an answer needs a calculation: "15% of 340", "split 1,280 between 3",
"how much is 3 payments of 449.90".
Input: {"expr": "<expression>"}, e.g. {"expr": "340 * 15 / 100"}.
Allowed: numbers, + - * / // % **, parentheses, and round, abs, min, max, sqrt, floor, ceil.
Output: {"expr": ..., "result": <number>}.
