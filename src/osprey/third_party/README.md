# Vendored code

`raptor_vision/` is the core of [raptor-vision](https://github.com/grayslawson/raptor-vision) (MIT), copied unchanged at the
commit in `raptor_vision/COMMIT` (`VERSION` is `0.4.0`, pinned at commit `4cfbddac8d0f99c3da2ee23eb349f82ee661b3ab`): `types`, `providers`,
`tasks`, `labels`, `label`, `geometry`, `interest`, `frigate`, `heat`, `mapstore` and `schema`. It is
standard library plus Pillow. The optional extras (`segment`, `entry`) are not copied.

It is vendored, not installed, because Osprey runs from this source tree on every install path (Docker image, Home Assistant
app, Nix package, PyPI wheel, Proxmox script) and PyPI refuses a dependency on a git URL. Vendoring needs no network at runtime
or at install time.

Update with `scripts/sync-raptor-vision.sh <tag-or-commit-sha>`. Do not edit the copy by hand; fix it upstream and sync.
