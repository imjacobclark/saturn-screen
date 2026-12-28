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
      description = "Seconds to show each of the eight dashboard pages before switching.";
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
    backups = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      description = "Display names and backup units with last-success markers in their state directories (up to three).";
    };
  };
  config = lib.mkIf cfg.enable {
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
  };
}
