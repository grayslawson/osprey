# NixOS VM test: boots a machine with services.osprey and its Assist unit, checks both start and that
# LoadCredential hands Assist the controller's token. Needs KVM; run with
#   nix build .#packages.x86_64-linux.nixos-vm-test -L      (docs/nixos.md)
{ pkgs, module }:
pkgs.testers.runNixOSTest {
  name = "osprey";
  nodes.machine = { config, ... }: {
    imports = [ module ];
    services.osprey = {
      enable = true;
      host = "192.168.1.1";   # the test network's address of the first node
      adminPasswordFile = "/run/secrets/osprey-admin";
      assist = {
        enable = true;
        secretFiles.mqtt-password = "/run/secrets/osprey-mqtt";
      };
    };
    # Root-only secret files, as a secret manager would provide them.
    systemd.tmpfiles.rules = [
      "d /run/secrets 0700 root root -"
      "f /run/secrets/osprey-admin 0400 root root - test-admin-password"
      "f /run/secrets/osprey-mqtt 0400 root root - test-mqtt-password"
    ];
  };
  testScript = { nodes, ... }: ''
    machine.wait_for_unit("osprey.service")
    machine.wait_for_unit("osprey-assist.service")
    machine.wait_for_open_port(${toString nodes.machine.services.osprey.ports.onvif})
    machine.wait_for_open_port(${toString nodes.machine.services.osprey.assist.port})

    # The controller answers (503 on /healthz is right: no camera is attached), and the secret reached it through LoadCredential, not the environment.
    machine.succeed("curl -sS -o /dev/null http://192.168.1.1:${toString nodes.machine.services.osprey.ports.onvif}/healthz")
    machine.succeed("ls /run/credentials/osprey.service/admin-password")
    machine.fail("systemctl show osprey.service -p Environment | grep test-admin-password")

    # Assist got the controller's token and its MQTT secret as credentials, readable only inside its unit.
    machine.succeed("cmp /var/lib/osprey/assist-token /run/credentials/osprey-assist.service/assist-token")
    machine.succeed("grep -q test-mqtt-password /run/credentials/osprey-assist.service/mqtt-password")
    machine.succeed("systemctl is-active osprey.service osprey-assist.service")

    # Assist waited for the token: it started once, with no failed first attempt and restart.
    machine.succeed("test \"$(systemctl show osprey-assist.service -p NRestarts --value)\" = 0")
  '';
}
