#!/bin/sh
# Point the Homebrew formula at a release (or nightly pre-release).
#
#   scripts/sync-homebrew-tap.sh <upstream-checkout> <tap-checkout> <version>
#   scripts/sync-homebrew-tap.sh --nightly <upstream-checkout> <tap-checkout> <version> <tag>
#
# The formula installs the launcher scripts from the release's source archive,
# so the checksum belongs to that archive and is computed from it rather than
# copied from anywhere.  The script is idempotent: running it twice for the
# same version leaves the same formula.
set -eu

nightly=0
if [ "${1:-}" = "--nightly" ]; then
  nightly=1
  shift
fi

upstream="${1:?usage: sync-homebrew-tap.sh [--nightly] <upstream-checkout> <tap-checkout> <version> [tag]}"
target="${2:?usage: sync-homebrew-tap.sh [--nightly] <upstream-checkout> <tap-checkout> <version> [tag]}"
version="${3:?usage: sync-homebrew-tap.sh [--nightly] <upstream-checkout> <tap-checkout> <version> [tag]}"
tag="${4:-v${version}}"

case "$version" in
  *[!0-9A-Za-z.+-]*) echo "Invalid version: $version" >&2; exit 1 ;;
esac
case "$tag" in
  *[!0-9A-Za-z._+-]*) echo "Invalid tag: $tag" >&2; exit 1 ;;
esac

archive_url="https://github.com/grayslawson/osprey/archive/refs/tags/${tag}.tar.gz"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
curl -fsSL -o "$tmp/archive.tar.gz" "$archive_url"

if command -v sha256sum >/dev/null 2>&1; then
  checksum="$(sha256sum "$tmp/archive.tar.gz" | cut -d' ' -f1)"
elif command -v shasum >/dev/null 2>&1; then
  checksum="$(shasum -a 256 "$tmp/archive.tar.gz" | cut -d' ' -f1)"
else
  echo "no sha256sum or shasum to checksum the archive with" >&2
  exit 1
fi

mkdir -p "$target/Formula"
if [ "$nightly" -eq 1 ]; then
  cat > "$target/Formula/osprey-nightly.rb" <<EOF
class OspreyNightly < Formula
  desc "ONVIF/RTSP controller and CLI for supported Ubiquiti PTZ cameras (nightly)"
  homepage "https://github.com/grayslawson/osprey"
  url "${archive_url}"
  version "${version}"
  sha256 "${checksum}"
  license "MIT"

  depends_on "python@3.13"

  conflicts_with "osprey", because: "both install osprey and osprey-doctor binaries"

  def install
    libexec.install "VERSION", "src", "pyunifiwire", "scripts"

    (bin/"osprey").write <<~SH
      #!/bin/sh
      set -eu
      export PYTHONPATH="#{libexec}/src:#{libexec}/pyunifiwire/src\${PYTHONPATH:+:\$PYTHONPATH}"
      exec "#{Formula["python@3.13"].opt_bin}/python3.13" -m osprey "\$@"
    SH

    (bin/"osprey-doctor").write <<~SH
      #!/bin/sh
      set -eu
      export PATH="#{Formula["python@3.13"].opt_bin}:\$PATH"
      exec "#{libexec}/scripts/osprey-doctor.sh" "\$@"
    SH

    chmod 0755, bin/"osprey", bin/"osprey-doctor"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/osprey version")
    assert_match "usage: osprey", shell_output("#{bin}/osprey --help")
  end
end
EOF
  echo "Pointed the nightly tap formula at Osprey ${version} (${tag}, ${checksum})."
else
  awk -v version="$version" -v url="$archive_url" -v checksum="$checksum" '
    /^  version "/ { print "  version \"" version "\""; next }
    /^  url "/ { print "  url \"" url "\""; next }
    /^  sha256 "/ { print "  sha256 \"" checksum "\""; next }
    { print }
  ' "$upstream/packaging/homebrew/osprey.rb" > "$target/Formula/osprey.rb"
  echo "Pointed the tap formula at Osprey ${version} (${checksum})."
fi
