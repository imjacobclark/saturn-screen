# Saturn Screen

A 480 × 320 landscape desk display with a London-local 24-hour clock and live weather for Worsley, Manchester. The design uses Inter, a blue-violet gradient, and a translucent weather panel.

## Install on NixOS

Add `saturn-screen.url = "github:imjacobclark/saturn-screen";` to your system flake's inputs, then add `inputs.saturn-screen.nixosModules.default` to its NixOS modules and enable the service:

```nix
services.saturn-screen = {
  enable = true;
  brightness = 75;
  reverse = false;
};
```

Rebuild with `sudo nixos-rebuild switch --flake .#YOUR_HOST`. The service starts at boot, reconnects after unplugging, and updates weather every ten minutes. It uses Open-Meteo without an API key and keeps the last available observation if the network fails.

## Preview

```sh
nix run . -- --preview preview.png
```

The preview uses sample weather. The installed service uses live weather and handles UK daylight saving automatically.

## Hardware

Target: Turing-style 3.5-inch USB monitor, USB `1a86:5722`, serial `USB35INCHIPSV2`, revision A. It uses the `cdc_acm` driver and RGB565 serial protocol. The udev rule assigns a stable `/dev/saturn-screen` path and grants the service access.

Protocol reference: [Turing Smart Screen revision A](https://github.com/mathoudebine/turing-smart-screen-python/blob/main/library/lcd/lcd_comm_rev_a.py).

Weather data: [Open-Meteo](https://open-meteo.com/).

Service logs: `journalctl -u saturn-screen -f`.
