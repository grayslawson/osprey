{
  description = "Osprey UniFi G5 PTZ ONVIF/RTSP controller";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      eachSystem = f: nixpkgs.lib.genAttrs systems (system:
        f (import nixpkgs { inherit system; }));
    in {
      packages = eachSystem (pkgs: {
        default = pkgs.callPackage ./package.nix { };
      });
      # `nix flake check` builds the package; the module is evaluated for each system.
      checks = eachSystem (pkgs: {
        package = self.packages.${pkgs.stdenv.hostPlatform.system}.default;

        # Evaluates the module in a real NixOS configuration, with Assist on, and checks
        # the units it renders: no VM, so it runs wherever the package builds.
        nixos-module =
          let
            system = nixpkgs.lib.nixosSystem {
              inherit (pkgs.stdenv.hostPlatform) system;
              modules = [
                self.nixosModules.default
                {
                  services.osprey = {
                    enable = true;
                    host = "192.0.2.10";
                    adminPasswordFile = "/run/secrets/osprey-admin";
                    assist = {
                      enable = true;
                      settings.capabilities.quality.mode = "observe";
                      secretFiles.mqtt-password = "/run/secrets/osprey-mqtt";
                    };
                  };
                  boot.loader.grub.enable = false;
                  fileSystems."/" = { device = "/dev/null"; fsType = "ext4"; };
                  system.stateVersion = "26.05";
                }
              ];
            };
            units = system.config.systemd.units;
            controller = pkgs.writeText "osprey.service" units."osprey.service".text;
            assist = pkgs.writeText "osprey-assist.service" units."osprey-assist.service".text;
            assistConfig = system.config.systemd.services.osprey-assist.environment.OSPREY_ASSIST_CONFIG;
          in
          pkgs.runCommand "osprey-nixos-module" { } ''
            # The controller opens the token door and Assist is loaded with that token.
            grep -q 'OSPREY_ASSIST_TOKEN_FILE=/var/lib/osprey/assist-token' ${controller}
            grep -q '^Requires=osprey.service' ${assist}
            grep -q '^LoadCredential=assist-token:/var/lib/osprey/assist-token' ${assist}
            grep -q '^LoadCredential=mqtt-password:/run/secrets/osprey-mqtt' ${assist}
            grep -q '^ExecStart=.* assist run' ${assist}
            grep -q '^DynamicUser=true' ${assist}
            # Assist's settings: the module's defaults, the user's key merged in, no secret inline.
            grep -q '"mode":"observe"' ${assistConfig}
            grep -q '"token_file":"/run/credentials/osprey-assist.service/assist-token"' ${assistConfig}
            ! grep -q 'osprey-mqtt' ${assistConfig}
            touch $out
          '';
      });
      nixosModules.default = import ./nix/osprey.nix;
    };
}
