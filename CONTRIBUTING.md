# Contributing

Thank you for helping. Hester keeps people's mail and data, so every change is
held to the security model in [docs/SECURITY-MODEL.md](docs/SECURITY-MODEL.md):
labels go with the data everywhere, and the router decides what each app gets.

## Before you start

- **Security problems:** don't open an issue. See [SECURITY.md](SECURITY.md).
- **Bigger changes:** open an issue first, so we agree on the approach before
  you write it.

## Making a change

```
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install "pyyaml>=6,<7" "anthropic>=2,<3" tzdata "cryptography>=44" pytest
python -m pytest -q
```

- Every change comes with tests. A change that touches what an app can get,
  or how labels flow, comes with a test that an email or a tricked app can't
  abuse it.
- No new dependencies without a good reason: the image ships with four.
- Keep the docs in step: the README for users, docs/SECURITY-MODEL.md for the
  security model.

## License and the contributor agreement

Hester is licensed under the [GNU AGPL-3.0](LICENSE).

To keep the project able to change its licensing later (for example, to
offer a commercial license alongside the AGPL), contributions are accepted
under a **Contributor License Agreement**: you keep the copyright to your
work, and grant the project's maintainer a perpetual, worldwide,
non-exclusive, royalty-free license to use, modify and relicense it, and you
confirm that you have the right to grant this. The CLA is signed once, on
your first pull request.
