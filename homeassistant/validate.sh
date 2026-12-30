#!/bin/sh
set -eu

root="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
manifest="$root/addon/osprey/config.yaml"
repo="$root/addon/repository.json"
test -s "$manifest"
test -s "$repo"
test -x "$root/addon/osprey/run.sh"
test -s "$root/../packaging/homeassistant-repo/repository.yaml"
grep -q '^name: Osprey$' "$manifest"
grep -q '^slug: osprey$' "$manifest"
grep -q '^stage: ' "$manifest"
grep -q '^image: ghcr.io/grayslawson/{arch}-osprey-addon$' "$manifest"
grep -q '^url: https://github.com/grayslawson/osprey$' "$manifest"
grep -q '^host_network: true$' "$manifest"
grep -q '"url": "https://github.com/grayslawson/osprey"' "$repo"
python3 -m json.tool "$repo" >/dev/null
# The files the app store reads: the introduction, the documentation tab, the
# changelog and the Configuration tab labels.
test -s "$root/addon/osprey/README.md"
test -s "$root/addon/osprey/DOCS.md"
test -s "$root/addon/osprey/CHANGELOG.md"
test -s "$root/addon/osprey/translations/en.yaml"
# Every option in config.yaml must have a matching translation in en.yaml (and vice versa).
python3 - "$manifest" "$root/addon/osprey/translations/en.yaml" <<'PY'
import sys

def section_keys(path, section):
    keys = set()
    in_section = False
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.rstrip("\r\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(line) - len(line.lstrip(" "))
            if indent == 0:
                in_section = stripped == f"{section}:"
                continue
            if in_section and indent == 2 and ":" in stripped:
                keys.add(stripped.split(":", 1)[0].strip())
    return keys

options = section_keys(sys.argv[1], "options")
translations = section_keys(sys.argv[2], "configuration")
missing = sorted(options - translations)
extra = sorted(translations - options)
if missing or extra:
    if missing:
        print(f"Missing translations for options: {', '.join(missing)}", file=sys.stderr)
    if extra:
        print(f"Translations for unknown options: {', '.join(extra)}", file=sys.stderr)
    sys.exit(1)
PY
# The add-on manifest version must match the release version, or the release
# workflow refuses to build the add-on image.
version="$(tr -d '[:space:]' < "$root/../VERSION")"
manifest_version="$(awk -F: '/^version:/ {sub(/[[:space:]]*#.*/, "", $2); gsub(/[^0-9A-Za-z.+-]/, "", $2); print $2; exit}' "$manifest")"
if [ "$manifest_version" != "$version" ]; then
  echo "Home Assistant manifest version ($manifest_version) does not match VERSION ($version)" >&2
  exit 1
fi
# The Supervisor pulls <image>:<version> and refuses a manifest whose image
# carries a tag ("Docker image must not contain a tag"), so the version above
# is the pin and the image line must stay untagged.
if grep -q '^image:.*:[^/]*$' "$manifest"; then
  echo "Home Assistant image must not carry a tag; the Supervisor appends the version" >&2
  exit 1
fi
# The Assist approval blueprint: an automation blueprint with a trigger and an action.
bp="$root/blueprints/automation/osprey/assist_approve.yaml"
grep -q '^  domain: automation$' "$bp"
grep -q '^trigger:' "$bp"
grep -q '^action:' "$bp"
echo 'Home Assistant add-on static checks passed.'
