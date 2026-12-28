# Releasing

## 1. Prerequisites

- PyPI Trusted Publisher configured
- Write access to repository

## 2. Version management

This project uses [hatch-vcs](https://github.com/ofek/hatch-vcs) for automatic
version management. The package version is derived from git tags, so there is
no need to manually update `pyproject.toml`.

- Tag format: `vX.Y.Z` (e.g., `v0.2.0`)
- Package version: `X.Y.Z` (e.g., `0.2.0`)

## 3. Release process

After the reviewed changes land on `main`, start with a clean working tree.

```sh
git switch main
git pull --ff-only origin main
git status --short --branch
git log -1 --oneline
```

Continue only if HEAD is the reviewed commit on origin/main, CI passed,
and there are no local changes.

Run the local checks in [Contributing](CONTRIBUTING.md).

Check for local changes after the checks.

```sh
git status --short
```

If the output is empty, replace `vX.Y.Z` with the requested version.
Push only if tag creation succeeds.

```sh
git tag vX.Y.Z
git push --no-follow-tags origin refs/tags/vX.Y.Z
```

If the push fails, check the remote tag and workflow run before retrying.
Never move or delete a published tag.

## 4. What happens automatically

When a tag matching `v*.*.*` is pushed, the Release workflow automatically:

1. Creates a GitHub Release with auto-generated release notes
2. Builds the package using `uv build`
3. Publishes to PyPI via Trusted Publishers

Confirm the GitHub Release and PyPI both show the requested version before
announcing it. A successful GitHub Release alone does not confirm publication
to PyPI.

## 5. PyPI Trusted Publisher setup

Configure at <https://pypi.org/manage/account/publishing/>

| Field       | Value                       |
| ----------- | --------------------------- |
| Owner       | `i9wa4`                     |
| Repository  | `jupyter-databricks-kernel` |
| Workflow    | `release.yaml`              |
| Environment | `pypi`                      |
