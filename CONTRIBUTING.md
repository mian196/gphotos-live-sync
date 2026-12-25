# Contributing

## Run the tests locally

Use Python 3.13 or 3.14. Only these versions are supported. A virtual environment keeps the tools separate from your system Python.

```bash
python -m venv .venv
source .venv/bin/activate        # Linux and macOS
.venv\Scripts\activate           # Windows (Command Prompt or PowerShell)
python -m pip install -r requirements.txt pytest ruff
```

Run the test suite:

```bash
python -m pytest -q
```

The tests also work with the standard library runner:

```bash
python -m unittest discover -s tests -v
```

Run the same style and syntax checks as the CI workflow:

```bash
python -m ruff format --check .
python -m ruff check .
python -m compileall -q -f .
```

No test contacts Google or needs a real browser. The tests use fake APIs, a local fake HTTP server, and a local fake WebSocket server.

## Use pre-commit

Install pre-commit and add the hooks to your local Git repository:

```bash
python -m pip install pre-commit
pre-commit install
```

Run all hooks on all files before you commit:

```bash
pre-commit run --all-files
```

The hooks fix trailing whitespace and line endings, check files, run `ruff check --fix`, and run `ruff format`. Ruff settings come from `pyproject.toml`; do not add a second Ruff configuration file.

## Do not commit private data

Never commit `.gphotos-backup/`, `browser-profile/`, `Library/`, `Albums/`, cookies, browser session files, `index.sqlite3`, `sync.log`, `.env` files, or any real Google Photos backup data. They are listed in `.gitignore`. Keep test fixtures small and synthetic.
