# NixOS

`flake.nix` exports `packages.<system>.default` and `nixosModules.default`.
The package builds from the source tree, with its version from `VERSION`. The
module runs Osprey as a hardened `DynamicUser` systemd service:

- State (certificate, presets, patrols, `frigate.json`) lives in
  `/var/lib/osprey`, which systemd creates and owns.
- The configuration is generated into the Nix store and is read-only.
- Admin, ONVIF and RTSP passwords are read from files with `LoadCredential`,
  so they never enter the store.
- Both units (`osprey.service`, `osprey-assist.service`) score 1.2 in
  `systemd-analyze security --offline=true` (target: 2.0 or lower). What is left is what a network service that
  streams video needs: the host network, Internet and local sockets, and the controller's netlink socket.
  `nix flake check` verifies the hardening directives are present. Boot test on a host:
  `systemd-analyze security osprey.service`.
- The package wrapper puts `openssl` and `ffmpeg` on the service's `PATH`.

Add the flake to a NixOS host configuration:

```nix
{
  inputs.osprey.url = "github:grayslawson/osprey/v0.9.0b8";

  outputs = { self, nixpkgs, osprey, ... }: {
    nixosConfigurations.example = nixpkgs.lib.nixosSystem {
      system = "x86_64-linux";
      modules = [
        osprey.nixosModules.default
        ({ config, ... }: {
          services.osprey = {
            enable = true;
            host = "192.0.2.10";                 # address reachable by the camera and clients
            openFirewall = true;                 # optional; see below
            adminPasswordFile = config.sops.secrets.osprey-admin.path;
            rtspPasswordFile = config.sops.secrets.osprey-rtsp.path;
            ports.onvif = 8000;
            ports.rtsp = 8554;
          };
          # A password file needs its user name, or Osprey refuses to start.
          systemd.services.osprey.environment.OSPREY_RTSP_USERNAME = "osprey";
        })
      ];
    };
  };
}
```

## Options

| Option | Purpose |
|---|---|
| `enable` | Start the service. |
| `host` | Concrete LAN address the camera and clients use. Wildcards are rejected by an assertion. |
| `announce` | Send and answer WS-Discovery on UDP 3702 (default `true`). |
| `stateDirectory` | Name of the state directory under `/var/lib`. Read-only, `osprey`. |
| `ports.*` | Listener ports; defaults are control 7442, ingest 7550, snapshot 7444, RTSP 8554, ONVIF 8000, discovery 3702. |
| `adminPasswordFile`, `onvifPasswordFile`, `rtspPasswordFile` | Paths to secret files, usually from sops-nix or agenix. Each is loaded through `LoadCredential`. The module has no user name options: set `OSPREY_RTSP_USERNAME` and `OSPREY_ONVIF_USERNAME` (use `frigate`, see [Frigate](frigate-integration.md#manual-control-and-autotracking)) in `systemd.services.osprey.environment`. |
| `openFirewall` | Open the TCP ports for control, ingest, snapshot, RTSP, and ONVIF, and UDP for discovery. Default `false`. |
| `package` | Override the Osprey package. |

The module has no options for MQTT or the
[media persona](protect-dual-adoption.md) yet, and its generated
configuration is read-only, so neither can be enabled through it. Patrols set
up in the console work, because they are saved in the state directory.

## Assist

```nix
services.osprey.assist = {
  enable = true;                                   # a second unit, osprey-assist.service
  settings.capabilities.quality.mode = "observe";  # osprey-assist.json, merged key by key
  secretFiles.mqtt-password = config.sops.secrets.osprey-mqtt.path;
};
```

The controller opens its token door and Assist is loaded with the token through
`LoadCredential`, so the token stays private to Osprey's own user. Assist listens
on `127.0.0.1:8090` (`assist.port`) and keeps its data in `/var/lib/osprey-assist`.
Refer to a secret file from `settings` as `/run/credentials/osprey-assist.service/<name>`.
Every key of `settings` is in [Assist](assist.md).

## Networking

The camera dials `host` on TCP 7442, 7550, and 7444. Clients use TCP 8000 and
8554 and multicast UDP 3702. `services.osprey.host` must be the host's LAN
address, never a bridge or loopback address. With `openFirewall = false`, open
the same ports in your own firewall policy.

The module does not manage camera credentials, adoption, Frigate, or Protect.

## Checks

Evaluate and build without contacting a camera:

```sh
nix flake check               # builds the package and a NixOS configuration with Assist on,
                              # then checks the units the module renders
nixos-rebuild dry-build --flake .#example
```

The flake also has a VM test, `packages.<system>.nixos-vm-test` (`nix/vm-test.nix`): it boots a machine with
`services.osprey` and Assist, waits for both units, checks the controller answers (with no camera attached `/healthz` says 503), and checks that `LoadCredential` hands
Assist the controller's token and its secret files. It needs KVM, so it is a package, not a check: `nix flake check` passes
without KVM. It also asserts Assist started once (`NRestarts=0`). Run it with:

```sh
nix build .#packages.x86_64-linux.nixos-vm-test -L
```

CI runs it in `.github/workflows/nixos-vm.yml` on GitHub-hosted runners, which offer `/dev/kvm`.

Keep the flake input pinned with a lock file and review Osprey releases before
updating it. Use your deployment's secret manager for admin, camera, and ONVIF
credentials; never put those values in the flake.
