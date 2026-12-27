{ config, lib, pkgs, ... }:
let
  cfg = config.services.saturn-screen;
  package = pkgs.callPackage ./package.nix { };
in {
  options.services.saturn-screen = {
    enable = lib.mkEnableOption "Saturn USB clock and weather screen";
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
      description = "Saturn USB clock and weather display";
      wantedBy = [ "multi-user.target" ];
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      serviceConfig = {
        ExecStartPre = "+${pkgs.systemd}/bin/udevadm trigger --action=change --settle /dev/serial/by-id/usb-Turing_UsbMonitor_USB35INCHIPSV2-if00";
        ExecStart = "${package}/bin/saturn-screen --device /dev/saturn-screen --brightness ${toString cfg.brightness}${lib.optionalString cfg.reverse " --reverse"}";
        User = "saturn-screen";
        Group = "saturn-screen";
        Restart = "always";
        RestartSec = 5;
        NoNewPrivileges = true;
        ProtectSystem = "strict";
        ProtectHome = true;
      };
    };
  };
}
