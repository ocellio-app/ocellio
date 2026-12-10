# Contributing

Thanks for your interest in ocellio.

## During the beta

- **Issues are welcome**: bug reports, questions and feature ideas. Please
  include the version (`/health` shows `release`), what you did, what you
  expected and what happened.
- **Pull requests are not accepted yet.** They open with version 1.0. Until
  then, describe the change in an issue — it helps more than a patch.
- Security problems: see [SECURITY.md](SECURITY.md), never a public issue.

## Developing locally

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q          # needs Docker: a disposable Postgres + pgvector via testcontainers
```

Run the app with Docker Compose as in the README quickstart. The user
interface is English and German; new texts go through the translation
catalog (`src/ocellio/web/locales/`), and the tests check that both
languages stay complete.

## License

ocellio is licensed under the [GNU Affero General Public License v3.0](LICENSE).
