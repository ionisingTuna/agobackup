# Contributing

Bug reports, feature requests and pull requests are all welcome.

## Getting set up

```bash
git clone https://github.com/palavido-dev/agobackup.git
cd agobackup
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env          # edit AGOBACKUP_SECRET_KEY
agobackup serve --reload
```

```bash
pytest                        # tests
ruff check .                  # lint
ruff check . --fix            # autofix
```

The test suite needs no ArcGIS Online account: portal responses are mocked
with `httpx.MockTransport`, and `tests/test_backup_run.py` exercises a full
snapshot end to end against a fake portal.

## What this project cares about

**Being honest about ArcGIS Online's limits.** Item IDs cannot be preserved.
Export requires owner-or-admin. View layers cannot be exported. Accounts using
SAML or enforced MFA cannot run unattended. The UI says all of this out loud
rather than failing mysteriously later. Please keep that up — a warning in the
interface is worth more than a paragraph in the docs.

**Never losing data quietly.** Retention has safety rails (an all-zero policy
keeps everything; the newest snapshot is never pruned) and lives in
`backup/retention.py` as pure functions with no I/O so it can be tested
exhaustively. Changes there need tests. Anything destructive should be
previewable first.

**Staying small.** New runtime dependencies need a real justification. In
particular: no Node build step, no message broker, and not the `arcgis`
package.

## Conventions

- Python 3.11+, formatted and linted by ruff (line length 100)
- SQLAlchemy 2.0 style (`Mapped[...]` / `mapped_column`)
- Schema changes need an Alembic migration:
  `alembic revision --autogenerate -m "what changed"` — this is a backup tool,
  so an upgrade must never drop somebody's history
- Comments explain *why*, particularly where ArcGIS behaviour is surprising.
  The odd-looking code is usually odd for a reason worth recording.

## Pull requests

Small and focused beats large and sweeping. Include tests for behaviour
changes. If a PR changes what the UI tells people about ArcGIS Online's
constraints, say so in the description — accuracy there is a feature.

## Licence

By contributing you agree your work is licensed under AGPL-3.0-or-later.
