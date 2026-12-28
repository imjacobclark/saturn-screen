{ config, lib, pkgs, ... }:
let
  cfg = config.services.saturn-screen;
  package = pkgs.callPackage ./package.nix { };
in {
  options.services.saturn-screen = {
    enable = lib.mkEnableOption "Saturn USB clock, weather, system status and news screen";
    brightness = lib.mkOption {
      type = lib.types.ints.between 0 100;
      default = 75;
      description = "Display brightness in percent.";
    };
    reverse = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Rotate the landscape display by 180 degrees.";
    };
    rotateSeconds = lib.mkOption {
      type = lib.types.ints.between 5 3600;
      default = 15;
      description = "Seconds to show each dashboard page before switching.";
    };
    pages = lib.mkOption {
      type = lib.types.listOf (lib.types.enum [ "clock" "system" "history" "hardware" "zfs" "storage" "markets" "network" "rebuild" "voxloom" "gpu" "backups" "services" "news" ]);
      default = [ "clock" "system" "history" "hardware" "zfs" "storage" "markets" "network" "rebuild" "voxloom" "gpu" "backups" "services" "news" ];
      description = "Pages to rotate through, in order.";
    };
    jumpToIssues = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Hold the relevant page while a monitored service is not active or a ZFS pool is unhealthy, resuming rotation once resolved.";
    };
    quietHours = lib.mkOption {
      type = lib.types.submodule {
        options = {
          enable = lib.mkOption {
            type = lib.types.bool;
            default = false;
            description = "Turn the display fully off inside the window below.";
          };
          start = lib.mkOption {
            type = lib.types.str;
            default = "23:00";
            description = "HH:MM Europe/London time when the display turns off.";
          };
          end = lib.mkOption {
            type = lib.types.str;
            default = "05:00";
            description = "HH:MM Europe/London time when the display comes back.";
          };
        };
      };
      default = { };
      description = "Night-time blackout window, evaluated on local London time.";
    };
    localApiPort = lib.mkOption {
      type = lib.types.nullOr lib.types.port;
      default = null;
      description = "Serve metrics JSON and accept alert webhooks on 127.0.0.1 at this port; null keeps the local API off.";
    };
    theme = lib.mkOption {
      type = lib.types.enum [ "midnight" "ember" "moss" ];
      default = "midnight";
      description = "Gradient palette; every theme passes the contrast gate in CI.";
    };
    voxloomUrl = lib.mkOption {
      type = lib.types.str;
      default = "http://127.0.0.1:8788/api/v1";
      description = "Local Voxloom API base URL.";
    };
    ollamaUrl = lib.mkOption {
      type = lib.types.str;
      default = "http://127.0.0.1:11434";
      description = "Local Ollama API base URL.";
    };
    monitoredServices = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      description = "Display names and systemd service units to monitor (up to six).";
    };
    healthUrls = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      description = "HTTP health endpoints keyed by monitored service display name.";
    };
    networkTargets = lib.mkOption {
      type = lib.types.listOf (lib.types.submodule {
        options = {
          host = lib.mkOption {
            type = lib.types.str;
            description = "Hostname or address to probe.";
          };
          port = lib.mkOption {
            type = lib.types.port;
            default = 443;
            description = "TCP port to connect to.";
          };
        };
      });
      default = [ { host = "1.1.1.1"; port = 443; } { host = "feeds.bbci.co.uk"; port = 443; } ];
      description = "TCP endpoints probed for reachability latency; the fastest successful probe is shown.";
    };
    backups = lib.mkOption {
      type = lib.types.attrsOf (lib.types.oneOf [
        lib.types.str
        (lib.types.submodule {
          options = {
            unit = lib.mkOption {
              type = lib.types.str;
              description = "Systemd unit performing the backup.";
            };
            staleAfterHours = lib.mkOption {
              type = lib.types.nullOr lib.types.number;
              default = null;
              description = "Flag STALE when the last recorded success is older than this many hours; leave null for event-driven backups.";
            };
          };
        })
      ]);
      default = { };
      description = "Display names mapped to a backup unit, or to { unit, staleAfterHours } for staleness judgement (up to three).";
    };
  };
  config = lib.mkMerge [
    # Assertions live inside config: NixOS declares them as an option, and modules
    # with an explicit config attribute must not introduce stray top-level ones.
    {
      assertions = [
        {
          assertion = cfg.pages != [ ] && lib.length (lib.unique cfg.pages) == lib.length cfg.pages;
          message = "services.saturn-screen.pages must be a non-empty list of distinct pages.";
        }
        {
          assertion = builtins.match "[0-1][0-9]:[0-5][0-9]|2[0-3]:[0-5][0-9]" cfg.quietHours.start != null
            && builtins.match "[0-1][0-9]:[0-5][0-9]|2[0-3]:[0-5][0-9]" cfg.quietHours.end != null;
          message = "services.saturn-screen.quietHours start and end must be valid HH:MM times.";
        }
      ];
    }
    (lib.mkIf cfg.enable {
    boot.kernelModules = [ "cdc_acm" ];
    users.groups.saturn-screen = { };
    users.users.saturn-screen = {
      isSystemUser = true;
      group = "saturn-screen";
    };
    services.udev.extraRules = ''
      SUBSYSTEM=="tty", ATTRS{idVendor}=="1a86", ATTRS{idProduct}=="5722", ATTRS{serial}=="USB35INCHIPSV2", GROUP="saturn-screen", MODE="0660", SYMLINK+="saturn-screen", ENV{ID_MM_DEVICE_IGNORE}="1"
    '';
    systemd.services.saturn-screen = {
      description = "Saturn USB clock, weather, system status and news display";
      wantedBy = [ "multi-user.target" ];
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      # Use the system's own ZFS tools so they match the loaded kernel module.
      path = [ pkgs.systemd ] ++ lib.optional config.boot.zfs.enabled config.boot.zfs.package
        ++ lib.optional (lib.elem "nvidia" config.services.xserver.videoDrivers) config.hardware.nvidia.package.bin;
      environment = {
        SATURN_VOXLOOM_URL = cfg.voxloomUrl;
        SATURN_OLLAMA_URL = cfg.ollamaUrl;
        SATURN_SERVICES = builtins.toJSON cfg.monitoredServices;
        SATURN_HEALTH_URLS = builtins.toJSON cfg.healthUrls;
        SATURN_BACKUPS = builtins.toJSON cfg.backups;
        SATURN_PAGES = builtins.toJSON cfg.pages;
        SATURN_JUMP_ISSUES = if cfg.jumpToIssues then "1" else "0";
        SATURN_QUIET_HOURS = builtins.toJSON cfg.quietHours;
        SATURN_NETWORK_TARGETS = builtins.toJSON cfg.networkTargets;
        SATURN_THEME = cfg.theme;
        SATURN_LOCAL_API_PORT = if cfg.localApiPort == null then "" else toString cfg.localApiPort;
      };
      serviceConfig = {
        ExecStartPre = "+${pkgs.systemd}/bin/udevadm trigger --action=change --settle /dev/serial/by-id/usb-Turing_UsbMonitor_USB35INCHIPSV2-if00";
        ExecStart = "${package}/bin/saturn-screen --device /dev/saturn-screen --brightness ${toString cfg.brightness} --rotate ${toString cfg.rotateSeconds}${lib.optionalString cfg.reverse " --reverse"}";
        User = "saturn-screen";
        Group = "saturn-screen";
        SupplementaryGroups = lib.optional (cfg.monitoredServices != { } || cfg.backups != { }) "systemd-journal";
        Restart = "always";
        RestartSec = 5;
        NoNewPrivileges = true;
        ProtectSystem = "strict";
        ProtectHome = true;
      };
    };
    })
  ];
}
