# Development

[← Documentation](../README.md#documentation)

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
python -m ruff check .
node --check server/static/app.js
```

CI runs the same checks. The tests need no network and no Proxmox: the collector's `pct` calls and the GitHub requests
are replaced by fakes.

The dependencies are pinned to exact versions (`server/requirements.txt`), and Dependabot proposes their updates every
week.

## Languages

The interface is available in English and French. The language is taken from the `lang` cookie (set by the selector of
the Options menu), then from the browser's `Accept-Language`, then defaults to English.

Translations live in `server/i18n.py`. Adding a language means adding one dictionary to `STRINGS`, its code to
`SUPPORTED` and its name to `LANGUAGE_NAMES`; a test checks that every key exists in all languages. Technical output
(console, job results, collector messages) is always in English, except the recognized causes of a failed update.

## Versions

The project follows [Semantic Versioning](https://semver.org). The single source of truth is the `VERSION` file. The
collector and the web service both read it and report their version (page footer, `--version`, `/api/status`), and the
page warns when they differ. `deploy.ps1 -Action status` compares the deployed files with your local copy.

## Releasing

1. On a `release/X.Y.Z` branch, move the notes of `## [Unreleased]` in `CHANGELOG.md` under a new `## [X.Y.Z] - date`
   heading, update the comparison links at the end of the file, and update `VERSION`.
2. Open a pull request named `Release X.Y.Z` and merge it.
3. Tag the merge commit: `git switch main && git pull && git tag vX.Y.Z && git push origin vX.Y.Z`.

The `release` workflow checks that the tag matches `VERSION` and publishes a GitHub release with the changelog notes.
