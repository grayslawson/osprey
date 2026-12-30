# Versioning and Release Train

Osprey, Kestrel, and `raptor-vision` share a single PEP 440 + Conventional
Commits versioning standard, automated Release PRs, and a daily nightly train.

## Single source of truth

- `VERSION` holds the release version (e.g. `0.9.0b8` or `1.0.0`).
- `scripts/bump_version.py` computes the next release or nightly version and
  synchronizes every manifest and versioned URL atomically.
- `scripts/validate-repo.sh` and `homeassistant/validate.sh` fail if any
  manifest or current install URL drifts from `VERSION`.

## Version scheme

All releases follow **PEP 440** (compatible with PyPI, `docker/metadata-action`
`type=pep440`, and Home Assistant `AwesomeVersion`):

| Channel | Pattern | Example | Moves `latest`? |
| --- | --- | --- | --- |
| Final release | `MAJOR.MINOR.PATCH` | `0.9.0` | Yes |
| Pre-release | `MAJOR.MINOR.PATCH(a\|b\|rc)N` | `0.9.0b9` | No |
| Nightly snapshot | `<next_release>.devYYYYMMDD` | `0.9.0b9.dev20261230` | No |

Nightly versions always increment the upcoming pre-release or patch number
before appending `.devYYYYMMDD`, guaranteeing strict PEP 440 ordering:

```text
0.9.0b8  <  0.9.0b9.dev20261230  <  0.9.0b9  <  0.9.0  <  0.9.1.dev20261231  <  0.9.1
```

## Automated workflows

| Workflow | Trigger | What it does |
| --- | --- | --- |
| `pr-title.yml` | Pull requests | Enforces Conventional Commit PR titles (`feat`, `fix`, `perf`, `security`, `docs`, `build`, `packaging`, `chore`, `ci`, `test`, `style`, `refactor`). |
| `release-pr.yml` | Push to `main`, manual | Opens or refreshes a single `chore(release): prepare vX.Y.Z` PR using `scripts/bump_version.py` and pinned `git-cliff` (`cliff.toml`). Skips `chore(release):` commits to avoid loops. |
| `release.yml` | Tag push `v*` | Runs tests, builds wheel/sdist, builds & cosign-signs multi-arch GHCR images, optionally publishes to PyPI/npm via OIDC Trusted Publishing, creates the GitHub Release, builds the HA add-on image, and optionally dispatches companion repos. |
| `nightly.yml` | Daily `03:17 UTC`, manual | Skips if `main` has not moved since the last `nightly-*` tag. Stamps `VERSION` inside the ephemeral build workspace only, pushes `:nightly`, `:<nightly_ver>`, and `:sha-<short>` images, builds the HA add-on nightly image (`nightly: true`), publishes an immutable `nightly-YYYYMMDD` pre-release (`--latest=false`), prunes nightly releases beyond 14 runs, and optionally dispatches companion repos. |

## Nightly schedule across the linked repos

1. **`raptor-vision`** — `03:05 UTC` (`nightly-YYYYMMDD` wheel/sdist pre-release)
2. **`osprey`** — `03:17 UTC` (container, wheel/sdist, HA add-on nightly image, `nightly-YYYYMMDD`)
3. **`kestrel`** — `03:37 UTC` (container, wheel/sdist with built UI, `nightly-YYYYMMDD`)
4. **`osprey-ha-apps`** — `05:23 UTC` (or immediate `repository_dispatch`)
5. **`homebrew-osprey`** — `05:41 UTC` (or immediate `repository_dispatch`)

## Cross-repository links

- **`raptor-vision` → `osprey`:** vendored under
  `src/osprey/third_party/raptor_vision/` with `VERSION` and `COMMIT` marker
  files. Update them deliberately when adopting a new `raptor-vision` tag.
- **`raptor-vision` → `kestrel`:** pinned by git tag in Kestrel's
  `pyproject.toml` (`raptor-vision[...] @ git+https://github.com/grayslawson/raptor-vision@vX.Y.Z`).
- **`osprey` → `osprey-ha-apps`:** `osprey/` tracks the latest non-nightly
  release tag; `osprey-edge/` (`slug: osprey_edge`) tracks the latest
  `nightly-*` pre-release.
- **`osprey` → `homebrew-osprey`:** `Formula/osprey.rb` tracks releases (with
  `head` for live `main` and `livecheck`); `Formula/osprey-nightly.rb` tracks
  immutable `nightly-*` tags.

## Optional secrets and variables

| Name | Type | Effect |
| --- | --- | --- |
| `PUBLISH_PYPI` | Repo variable (`true`) | Enables PyPI OIDC Trusted Publishing in `release.yml`. |
| `PUBLISH_NPM` | Repo variable (`true`) | Enables npm OIDC Trusted Publishing in `release.yml`. |
| `CROSS_REPO_TOKEN` | Repo secret (fine-grained PAT) | Sends `repository_dispatch` events (`osprey-release` / `osprey-nightly`) to `osprey-ha-apps` and `homebrew-osprey` immediately instead of waiting for daily cron sync. |

## Local CLI usage

```sh
python3 scripts/bump_version.py next-release --from-commits
python3 scripts/bump_version.py next-nightly
python3 scripts/bump_version.py set 0.9.0b9 --dry-run
python3 scripts/bump_version.py nuget 0.9.0b9.dev20261230
```
