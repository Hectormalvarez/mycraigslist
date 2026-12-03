## What this changes

<!-- One paragraph. If a card's text changed, say which card. -->

## Why

<!-- The behaviour this fixes or enables. A link to the ADR or story if one covers it. -->

## Checks

- [ ] `python -m pytest -q` passes (242 tests)
- [ ] One concern per commit, `type(scope): summary` in the title
- [ ] No `settings.toml`, no `data/`, no `tests/fixtures/` captured from a live run
- [ ] Card text/HTML changes are reflected in the assertions that pin them
