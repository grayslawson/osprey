# Hardened NixOS module for hosting the Osprey opt-in telemetry collector,
# Observatory dashboard, and optional periodic GitHub issue triage timer
# behind Traefik or Caddy with automatic TLS.
#
# Usage:
#   imports = [ ./deploy/telemetry/vps-nixos-module.nix ];
#   services.ospreyTelemetry = {
#     enable = true;
#     domain = "telemetry.example.com";
#     proxy = "traefik"; # or "caddy"
#     acmeEmail = "admin@example.com";
#     githubTokenFile = config.sops.secrets.OSPREY_GH_TOKEN.path;
#   };
{ config, lib, pkgs, ... }:

let
  cfg = config.services.ospreyTelemetry;
  stateDir = "/var/lib/osprey-telemetry";
  collectorUrl = "http://127.0.0.1:${toString cfg.port}";
  dashboardUrl = "http://127.0.0.1:${toString cfg.dashboard.port}";
in
{
  options.services.ospreyTelemetry = {
    enable = lib.mkEnableOption "Osprey opt-in telemetry collector";

    domain = lib.mkOption {
      type = lib.types.str;
      example = "telemetry.example.com";
      description = "Public FQDN routed by Traefik or Caddy to the ingest collector.";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 8096;
      description = "Local loopback port for the Python stdlib ingest server.";
    };

    maxRequestsPerMinute = lib.mkOption {
      type = lib.types.int;
      default = 60;
      description = "In-memory per-IP request cap per minute (IPs are never logged or persisted).";
    };

    proxy = lib.mkOption {
      type = lib.types.enum [ "traefik" "caddy" ];
      default = "traefik";
      description = "Reverse proxy terminating TLS in front of the collector.";
    };

    traefikCertResolver = lib.mkOption {
      type = lib.types.str;
      default = "letsencrypt-http";
      description = "Traefik ACME certResolver name.";
    };

    enableHttpChallengeResolver = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Register a Traefik HTTP-01 ACME certResolver when proxy = \"traefik\".";
    };

    acmeEmail = lib.mkOption {
      type = lib.types.str;
      default = "admin@example.com";
      description = "ACME registration email used when enableHttpChallengeResolver is true.";
    };

    traefikEntryPoint = lib.mkOption {
      type = lib.types.str;
      default = "websecure";
      description = "Traefik HTTPS entrypoint name.";
    };

    githubTokenFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      example = lib.literalExpression "config.sops.secrets.OSPREY_GH_TOKEN.path";
      description = "Path to a fine-grained GitHub token (Issues: read & write). Loaded via systemd LoadCredential so it never enters the Nix store.";
    };

    pythonPackage = lib.mkOption {
      type = lib.types.package;
      default = pkgs.python313;
      description = "Python 3.13+ interpreter used to run the zero-dependency collector and dashboard.";
    };

    dashboard = {
      enable = lib.mkEnableOption "Osprey Telemetry Observatory Dashboard (bound to loopback by default)";

      port = lib.mkOption {
        type = lib.types.port;
        default = 8097;
        description = "Local loopback port for the Observatory Dashboard server.";
      };

      domain = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "telemetry-ui.example.com";
        description = "Optional domain to expose the dashboard behind the reverse proxy. Leave null to keep loopback-only (SSH tunnel).";
      };

      trafficCacheSec = lib.mkOption {
        type = lib.types.int;
        default = 600;
        description = "Cache TTL in seconds for GitHub release and traffic API stats.";
      };
    };

    triage = {
      enable = lib.mkEnableOption "periodic GitHub issue triage timer (runs scripts/triage-telemetry.py)";

      interval = lib.mkOption {
        type = lib.types.str;
        default = "30m";
        description = "Systemd OnUnitActiveSec interval for running telemetry triage.";
      };

      windowHours = lib.mkOption {
        type = lib.types.int;
        default = 168;
        description = "Rolling lookback window in hours for crash aggregation.";
      };

      crashMin = lib.mkOption {
        type = lib.types.int;
        default = 3;
        description = "Minimum crash occurrences required before opening/updating a GitHub issue.";
      };

      maxNewPerRun = lib.mkOption {
        type = lib.types.int;
        default = 5;
        description = "Maximum new telemetry-auto GitHub issues created per run.";
      };
    };
  };

  config = lib.mkIf cfg.enable {
    # Shared group lets DynamicUser collector, dashboard, and triage share 0750 stateDir safely.
    users.groups.osprey-telemetry = {};

    systemd.services.osprey-telemetry = {
      description = "Osprey Opt-In Telemetry Collector";
      after = [ "network.target" ];
      wantedBy = [ "multi-user.target" ];

      environment = {
        OSPREY_TELEMETRY_HOST = "127.0.0.1";
        OSPREY_TELEMETRY_PORT = toString cfg.port;
        OSPREY_TELEMETRY_DIR = stateDir;
        OSPREY_TELEMETRY_RPM = toString cfg.maxRequestsPerMinute;
        OSPREY_TRUST_PROXY = "1";
      };

      serviceConfig = {
        ExecStart = "${cfg.pythonPackage}/bin/python3 ${./ingest_server.py}";
        Restart = "on-failure";
        RestartSec = "5s";
        DynamicUser = true;
        SupplementaryGroups = [ "osprey-telemetry" ];
        StateDirectory = "osprey-telemetry";
        StateDirectoryMode = "0750";
        UMask = "0027";
        NoNewPrivileges = true;
        PrivateTmp = true;
        PrivateDevices = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        RestrictAddressFamilies = [ "AF_INET" "AF_INET6" ];
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        LockPersonality = true;
        CapabilityBoundingSet = "";
        SystemCallArchitectures = "native";
        MemoryMax = "128M";
        LoadCredential = lib.optional (cfg.githubTokenFile != null) "gh-token:${toString cfg.githubTokenFile}";
      };
    };

    systemd.services.osprey-telemetry-dashboard = lib.mkIf cfg.dashboard.enable {
      description = "Osprey Telemetry Observatory Dashboard";
      after = [ "network.target" "osprey-telemetry.service" ];
      wantedBy = [ "multi-user.target" ];

      environment = {
        OSPREY_DASHBOARD_HOST = "127.0.0.1";
        OSPREY_DASHBOARD_PORT = toString cfg.dashboard.port;
        OSPREY_LOCAL_TELEMETRY_DIR = stateDir;
        OSPREY_TRAFFIC_CACHE_SEC = toString cfg.dashboard.trafficCacheSec;
      };

      serviceConfig = {
        ExecStart = "${cfg.pythonPackage}/bin/python3 ${./dashboard/server.py}";
        Restart = "on-failure";
        RestartSec = "5s";
        DynamicUser = true;
        SupplementaryGroups = [ "osprey-telemetry" ];
        ReadOnlyPaths = [ stateDir ];
        NoNewPrivileges = true;
        PrivateTmp = true;
        PrivateDevices = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        RestrictAddressFamilies = [ "AF_INET" "AF_INET6" ];
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        LockPersonality = true;
        CapabilityBoundingSet = "";
        SystemCallArchitectures = "native";
        MemoryMax = "128M";
        LoadCredential = lib.optional (cfg.githubTokenFile != null) "gh-token:${toString cfg.githubTokenFile}";
      };
    };

    systemd.services.osprey-telemetry-triage = lib.mkIf (cfg.triage.enable && cfg.githubTokenFile != null) {
      description = "Osprey Telemetry GitHub Issue Triage";
      after = [ "network-online.target" "osprey-telemetry.service" ];
      wants = [ "network-online.target" ];

      environment = {
        OSPREY_TRIAGE_WINDOW_HOURS = toString cfg.triage.windowHours;
        OSPREY_TRIAGE_CRASH_MIN = toString cfg.triage.crashMin;
        OSPREY_TRIAGE_MAX_NEW_PER_RUN = toString cfg.triage.maxNewPerRun;
      };

      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${cfg.pythonPackage}/bin/python3 ${../../scripts/triage-telemetry.py} --dir ${stateDir} --sync-github";
        DynamicUser = true;
        SupplementaryGroups = [ "osprey-telemetry" ];
        StateDirectory = "osprey-telemetry";
        StateDirectoryMode = "0750";
        UMask = "0027";
        NoNewPrivileges = true;
        PrivateTmp = true;
        PrivateDevices = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        RestrictAddressFamilies = [ "AF_INET" "AF_INET6" ];
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        LockPersonality = true;
        CapabilityBoundingSet = "";
        SystemCallArchitectures = "native";
        MemoryMax = "128M";
        LoadCredential = [ "gh-token:${toString cfg.githubTokenFile}" ];
      };
    };

    systemd.timers.osprey-telemetry-triage = lib.mkIf (cfg.triage.enable && cfg.githubTokenFile != null) {
      description = "Periodic Osprey Telemetry GitHub Issue Triage";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "5m";
        OnUnitActiveSec = cfg.triage.interval;
        Persistent = true;
      };
    };

    services.traefik = lib.mkIf (cfg.proxy == "traefik") {
      staticConfigOptions.certificatesResolvers = lib.mkIf cfg.enableHttpChallengeResolver {
        "${cfg.traefikCertResolver}".acme = {
          email = cfg.acmeEmail;
          storage = "/var/lib/traefik/acme-http.json";
          httpChallenge.entryPoint = "web";
        };
      };

      dynamicConfigOptions.http = {
        middlewares.osprey-telemetry-ratelimit.rateLimit = {
          average = 20;
          burst = 40;
          period = "1m";
        };

        routers = lib.mkMerge [
          {
            osprey-telemetry = {
              rule = "Host(`${cfg.domain}`)";
              entryPoints = [ cfg.traefikEntryPoint ];
              middlewares = [ "osprey-telemetry-ratelimit" ];
              service = "osprey-telemetry";
              tls.certResolver = cfg.traefikCertResolver;
            };
          }
          (lib.mkIf (cfg.dashboard.enable && cfg.dashboard.domain != null) {
            osprey-telemetry-dashboard = {
              rule = "Host(`${cfg.dashboard.domain}`)";
              entryPoints = [ cfg.traefikEntryPoint ];
              service = "osprey-telemetry-dashboard";
              tls.certResolver = cfg.traefikCertResolver;
            };
          })
        ];

        services = lib.mkMerge [
          {
            osprey-telemetry.loadBalancer.servers = [ { url = collectorUrl; } ];
          }
          (lib.mkIf (cfg.dashboard.enable && cfg.dashboard.domain != null) {
            osprey-telemetry-dashboard.loadBalancer.servers = [ { url = dashboardUrl; } ];
          })
        ];
      };
    };

    services.caddy = lib.mkIf (cfg.proxy == "caddy") {
      enable = true;
      virtualHosts = lib.mkMerge [
        {
          "${cfg.domain}".extraConfig = ''
            request_body {
              max_size 16KB
            }
            reverse_proxy ${collectorUrl}
          '';
        }
        (lib.mkIf (cfg.dashboard.enable && cfg.dashboard.domain != null) {
          "${cfg.dashboard.domain}".extraConfig = ''
            reverse_proxy ${dashboardUrl}
          '';
        })
      ];
    };
  };
}
