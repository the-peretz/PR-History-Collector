# Contributing

Start by reading the [architecture](docs/architecture.md) and [code of conduct](CODE_OF_CONDUCT.md). Open an issue for discussion or submit a pull request from your fork. Follow the [security reporting guide](SECURITY.md) for sensitive issues.

Browse the [good first issues](https://github.com/the-peretz/PR-History-Collector/labels/good%20first%20issue) to find a small task. A good first change is a clearer setup example or a regression test for a failed collection. Describe the behavior you expect, reproduce it with synthetic inputs, then make the smallest change that passes the test. Include a migration note for changes to settings, stored data or permissions.

## Check the collector

Use uv and Python 3.12 from the repository root. The initial sync needs network
access. After that, lint and test offline without GitHub or AWS credentials.
Pytest disables sockets and uses simulated services.

```sh
uv sync --locked --all-extras --python 3.12
uv run --offline --frozen ruff check src tests
uv run --offline --frozen --all-extras pytest -q
```

For a secret scan of the test directory, set `PYTHONDONTWRITEBYTECODE=1`
before running pytest in a clean checkout. Python bytecode caches can contain
complete synthetic credentials from the redaction tests.

Build and inspect the wheel, then check that its CLI entry point imports in
an isolated environment. These steps may download dependencies. The import
check leaves the collector idle.

```sh
uv build --wheel
python3 -m zipfile -l dist/pr_collector-0.1.2-py3-none-any.whl
uv run --isolated --no-project --with dist/pr_collector-0.1.2-py3-none-any.whl python -I -c 'from collector.__main__ import main; assert callable(main)'
```

## Before review

- Include a short explanation, tests run and any checks skipped. For provider changes cover missing settings, failure and recovery. Keep real credentials, repository data, state and rendered infrastructure out of fixtures and logs.
- Use a disposable database only for the optional [pgvector test](docs/providers.md#postgresql). For deployment changes follow the [deployment checks](docs/deployment.md). Keep workflow permissions narrow and untrusted code away from secrets.
- Confirm you have the right to contribute your changes under the [Apache 2.0 license](LICENSE), including employer permission where needed. Identify third-party material, source, terms and required notices. Leave out material with unclear rights.
- Check the staged diff for secrets and identifying details. Report sensitive findings [privately](SECURITY.md).
