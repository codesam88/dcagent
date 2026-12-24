# Contributing

## Development setup

```bash
make setup-dev   # installs uv and all project/dev dependencies
```

## Checks

- `make check` — offline checks (syntax, lint, unit tests, pre-commit).
- `make test-online` — live integration tests against a chatmail relay.
- `make test` — both.

Open a pull request against `main`. CI must pass before merging.

## Releases

Releases are built from tags (`v*`) by `.github/workflows/release.yml`, which
publishes multi-arch `.pyz` and `.deb` assets. Notable changes belong in
`CHANGELOG.md`.
