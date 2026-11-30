#!/bin/sh
# Refresh src/osprey/third_party/raptor_vision from raptor-vision. Usage: scripts/sync-raptor-vision.sh <tag-or-commit-sha>
# A tag (v0.3.0) or a full commit SHA; the SHA that was copied is recorded in COMMIT next to VERSION.
set -eu

ref=${1:?usage: sync-raptor-vision.sh <tag-or-sha>}
repo_dir=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
dest=$repo_dir/src/osprey/third_party/raptor_vision
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

git clone --quiet https://github.com/grayslawson/raptor-vision.git "$work/src"
git -C "$work/src" checkout --quiet "$ref"
sha=$(git -C "$work/src" rev-parse HEAD)
version=$(sed -n 's/^version = "\(.*\)"/\1/p' "$work/src/pyproject.toml" | head -n1)
rm -rf "$dest"
mkdir -p "$dest"
# Standard library plus Pillow only; segment, refine, entry and owl need numpy, onnx or torch and are not copied.
for module in __init__ types providers tasks labels label geometry interest frigate heat mapstore schema; do
	cp "$work/src/src/raptor_vision/$module.py" "$dest/$module.py"
done
cp "$work/src/LICENSE" "$dest/LICENSE"
printf '%s\n' "$version" >"$dest/VERSION"
printf '%s\n' "$sha" >"$dest/COMMIT"
echo "raptor_vision $version ($sha) vendored into src/osprey/third_party/raptor_vision"
