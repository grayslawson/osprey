#!/bin/sh
# Mirror the Home Assistant add-on into the Home Assistant app repository.
#
#   scripts/sync-ha-apps.sh <upstream-checkout> <app-repository-checkout>
#   scripts/sync-ha-apps.sh --edge <version> <upstream-checkout> <app-repository-checkout>
#
# Home Assistant reads an app repository from the root of a Git repository:
# a repository.yaml file at the root and one directory per add-on, named after
# the add-on slug.  The Osprey repository keeps the add-on in
# homeassistant/addon/osprey/, which is a source copy rather than an app
# repository, so the add-on has to be mirrored into a repository of its own
# for Home Assistant to list it.
#
# The mirror is a copy, not a link: the app repository vendors the application
# source under the add-on directory so it can be built on its own.
#
# The script is idempotent.  Running it twice leaves the same tree, so a
# workflow can run it and commit only when something changed.
set -eu

edge=0
edge_version=
if [ "${1:-}" = "--edge" ]; then
  edge=1
  edge_version="${2:?usage: sync-ha-apps.sh --edge <version> <upstream-checkout> <app-repository-checkout>}"
  shift 2
fi

upstream="${1:?usage: sync-ha-apps.sh [--edge <version>] <upstream-checkout> <app-repository-checkout>}"
target="${2:?usage: sync-ha-apps.sh [--edge <version>] <upstream-checkout> <app-repository-checkout>}"

if [ "$edge" -eq 1 ]; then
  version="$edge_version"
  addon="$target/osprey-edge"
else
  version="$(tr -d '[:space:]' < "$upstream/VERSION")"
  addon="$target/osprey"
fi

# The Supervisor builds an add-on with its own directory as the build context,
# so the vendored source lives inside it.
rm -rf "$target/src" "$addon/src"
mkdir -p "$addon/src"
cp -R "$upstream/src/osprey" "$addon/src/osprey"
cp -R "$upstream/pyunifiwire" "$addon/src/pyunifiwire"
rm -rf "$addon/src/pyunifiwire/tests"
find "$addon/src" -name __pycache__ -type d -prune -exec rm -rf {} +
printf '%s\n' "$version" > "$addon/VERSION"
cp "$upstream/LICENSE" "$addon/LICENSE"
cp "$upstream/NOTICE" "$addon/NOTICE"
cp "$upstream/homeassistant/addon/osprey/run.sh" "$addon/run.sh"
cp "$upstream/homeassistant/addon/osprey/assist-config.py" "$addon/assist-config.py"
if [ "$edge" -eq 1 ]; then
  {
    printf '%s\n\n' '> [!WARNING]'
    printf '%s\n\n' '> This is the **Osprey Nightly** add-on tracking unreleased `main` snapshots. Expect rough edges and breaking changes. For stable releases, install **Osprey** instead.'
    cat "$upstream/homeassistant/addon/osprey/README.md"
  } > "$addon/README.md"
  {
    printf '%s\n\n' '> [!WARNING]'
    printf '%s\n\n' '> This documentation covers the **Osprey Nightly** (`osprey_edge`) channel.'
    cat "$upstream/homeassistant/addon/osprey/DOCS.md"
  } > "$addon/DOCS.md"
else
  cp "$upstream/homeassistant/addon/osprey/README.md" "$addon/README.md"
  cp "$upstream/homeassistant/addon/osprey/DOCS.md" "$addon/DOCS.md"
fi
cp "$upstream/homeassistant/addon/osprey/CHANGELOG.md" "$addon/CHANGELOG.md"
rm -rf "$addon/translations"
cp -R "$upstream/homeassistant/addon/osprey/translations" "$addon/translations"
chmod 0755 "$addon/run.sh"

# The manifest's version follows the release (or nightly .devYYYYMMDD build);
# the Supervisor pulls the image at that version, so the version is written
# rather than copied.
if [ "$edge" -eq 1 ]; then
  awk -v version="$version" '
    /^name:/ { print "name: Osprey (Nightly)"; next }
    /^slug:/ { print "slug: osprey_edge"; next }
    /^stage:/ { print "stage: experimental"; next }
    /^panel_title:/ { print "panel_title: Osprey (Nightly)"; next }
    /^version:/ { print "version: \"" version "\""; next }
    { print }
  ' "$upstream/homeassistant/addon/osprey/config.yaml" > "$addon/config.yaml"
else
  awk -v version="$version" '
    /^version:/ { print "version: \"" version "\""; next }
    { print }
  ' "$upstream/homeassistant/addon/osprey/config.yaml" > "$addon/config.yaml"
fi

cp "$upstream/packaging/homeassistant-repo/repository.yaml" "$target/repository.yaml"

# Same image as the upstream add-on, with the copy paths rewritten for the
# vendored layout.
sed -e 's|^COPY src /opt/osprey/src$|COPY src/osprey /opt/osprey/src/osprey|' \
    -e 's|^COPY pyunifiwire /opt/osprey/pyunifiwire$|COPY src/pyunifiwire /opt/osprey/pyunifiwire|' \
    -e 's|^COPY homeassistant/addon/osprey/run.sh /run.sh$|COPY run.sh /run.sh|' \
    -e 's|^COPY homeassistant/addon/osprey/assist-config.py |COPY assist-config.py |' \
    "$upstream/homeassistant/addon/osprey/Dockerfile" > "$addon/Dockerfile"
if grep -q '^COPY \(src /\|pyunifiwire\|homeassistant\)' "$addon/Dockerfile"; then
  echo "sync-ha-apps.sh: an upstream COPY line was not rewritten" >&2
  exit 1
fi

echo "Synced the Osprey $version add-on into $target."
