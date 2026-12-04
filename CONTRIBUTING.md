# Contributing to `agy-sync`

Contributions are welcome! Because `agy-sync` operates on local Antigravity conversation stores, data safety is the highest priority.

## Golden Safety Rules

1. **Never write to `~/.gemini/` in tests or dev scripts.** All write tests must run strictly inside isolated pytest `tmp_path` fixtures.
2. **Preserve zero runtime dependencies.** `src/agy_sync/` must use only the Python 3.10+ standard library.
3. **Keep source stores strictly read-only.** Source SQLite connections must always use `mode=ro` and `PRAGMA query_only = ON`.
4. **Never perform raw `bytes.replace()` on variable-length protobuf strings.** Use the wire-aware rewriters in `src/agy_sync/protobuf.py` so enclosing varint length prefixes remain valid.

## Development Setup

```bash
git clone https://github.com/hduc-le/agy-sync.git
cd agy-sync
uv sync
```

## Verification Before Opening a PR

Run all checks locally and ensure they pass cleanly:

```bash
uv run ruff check .
uv run pyright
uv run pytest -v
```

## Pull Request Checklist

- [ ] Added or updated tests in `tests/` covering the change (using `tmp_path`, never touching `~/.gemini/`).
- [ ] `uv run ruff check .` passes with zero warnings.
- [ ] `uv run pyright` passes with zero errors.
- [ ] `uv run pytest -v` passes completely.
- [ ] Updated `README.md` or `docs/DESIGN.md` if CLI flags or storage behavior changed.
