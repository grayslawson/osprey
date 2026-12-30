class Osprey < Formula
  desc "ONVIF/RTSP controller and CLI for supported Ubiquiti PTZ cameras"
  homepage "https://github.com/grayslawson/osprey"
  url "https://github.com/grayslawson/osprey/archive/refs/tags/v0.9.0b9.tar.gz"
  version "0.9.0b9"
  sha256 "acad025ae962bb17e70f77327e7f08295b2616cef604705f38d978559ac94aa7"
  license "MIT"
  head "https://github.com/grayslawson/osprey.git", branch: "main"

  livecheck do
    url :stable
    regex(/^v?(\d+(?:\.\d+)+(?:(?:a|b|rc)\d+)?)$/i)
    strategy :github_releases
  end

  depends_on "python@3.13"

  conflicts_with "osprey-nightly", because: "both install osprey and osprey-doctor binaries"

  def install
    libexec.install "VERSION", "src", "pyunifiwire", "scripts"

    (bin/"osprey").write <<~SH
      #!/bin/sh
      set -eu
      export PYTHONPATH="#{libexec}/src:#{libexec}/pyunifiwire/src${PYTHONPATH:+:$PYTHONPATH}"
      exec "#{Formula["python@3.13"].opt_bin}/python3.13" -m osprey "$@"
    SH

    (bin/"osprey-doctor").write <<~SH
      #!/bin/sh
      set -eu
      export PATH="#{Formula["python@3.13"].opt_bin}:$PATH"
      exec "#{libexec}/scripts/osprey-doctor.sh" "$@"
    SH

    chmod 0755, bin/"osprey", bin/"osprey-doctor"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/osprey version")
    assert_match "usage: osprey", shell_output("#{bin}/osprey --help")
  end
end
