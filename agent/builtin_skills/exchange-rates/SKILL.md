---
name: exchange-rates
description: currency exchange rates and conversions (European Central Bank rates, daily)
network: [api.frankfurter.dev]
timeout: 30
---
Use it for "how much is 100 dollars in shekels", "the euro rate today".
Input: {"from": "USD", "to": "ILS", "amount": 100}. Codes: ISO 4217 (USD, EUR, ILS, GBP, ...);
"to" may be a list. amount defaults to 1.
Output: {"date", "from", "amount", "rates": {"ILS": <amount in ILS>, ...}}.
The rates are the bank's daily reference rates, not what a bank or card will charge.
