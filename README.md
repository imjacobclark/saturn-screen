# Saturn Screen

A 480 × 320 landscape desk display with a London-local 24-hour clock and live weather for Worsley, Manchester. It rotates between its enabled pages (fourteen by default):

- **Clock**: time, date, and weather with air quality, UV index, sunset and moon phase.
- **System**: CPU and memory use, CPU package temperature, and Tesla P100 temperature.
- **History**: hour-long static sparklines of CPU load, memory and network throughput, with the current value dominant beside each chart.
- **Hardware**: kernel-visible sensor temperatures, fan speeds and drive models. SMART health needs privileges the service deliberately lacks, so it is intentionally absent.
- **ZFS**: health, used space and free space for up to four pools.
- **Storage detail**: pool read/write operations per second, ARC hit share since boot, data-error words and oldest snapshot ages.
- **Markets**: thirty-day closing charts for SPY, FTSE 100 and GBP/USD, each with the latest price dominant and the day-over-close change beneath it.
- **Network**: internet and DNS latency in milliseconds with reachable words, plus interface states and addresses.
- **Configuration**: days since activation, and whether boot matches the running configuration or a reboot applies a new kernel.
- **Voxloom**: queue totals, active titles, retry counts, determinate progress bars with estimated finish times, and reported devices.
- **GPU & inference**: GPU utilisation, VRAM, temperatures, and loaded Ollama models with unloading times and generation speed where Ollama exposes metrics.
- **Backups & scrubs**: replication service state, last confirmed success with opt-in staleness flags, restart counts, and ZFS scrub progress.
- **Service health**: systemd service state, uptime streaks, restart counts and recent errors.
- **News**: the top three BBC News headlines.

The design uses Inter, a blue-violet gradient, and translucent panels. [DESIGN.md](DESIGN.md) sets out the design rules, which are grounded in the [Apple Design System Catalog](https://github.com/mjmirza/apple-design-system).

## Install on NixOS

Add `saturn-screen.url = "github:imjacobclark/saturn-screen";` to your system flake's inputs, then add `inputs.saturn-screen.nixosModules.default` to its NixOS modules and enable the service:

```nix
services.saturn-screen = {
  enable = true;
  brightness = 75;
  reverse = false;
  rotateSeconds = 15; # time on each page
  # pages = [ "clock" "system" "zfs" ... ];  # choose and order the rotation; fourteen by default
  jumpToIssues = true; # hold a page while something needs attention
  quietHours = {
    enable = true; # display fully off overnight
    start = "23:00";
    end = "05:00";
  };
  theme = "midnight"; # midnight, ember or moss
  localApiPort = 8790; # optional loopback metrics JSON and webhook intake
};
```

Rebuild with `sudo nixos-rebuild switch --flake .#YOUR_HOST`. The service starts at boot, reconnects after unplugging, and updates weather every ten minutes. It uses Open-Meteo without an API key and keeps the last available observation if the network fails. Send it `SIGUSR1` or `SIGUSR2` (`systemctl kill -s USR1 saturn-screen.service`) to step to the next or previous page at any time.

## Preview

```sh
nix run . -- --preview clock.png
nix run . -- --preview system.png --page system
nix run . -- --preview zfs.png --page zfs
nix run . -- --preview news.png --page news
nix run . -- --preview voxloom.png --page voxloom
nix run . -- --preview gpu.png --page gpu
nix run . -- --preview backups.png --page backups
nix run . -- --preview services.png --page services
nix run . -- --preview history.png --page history
nix run . -- --preview storage.png --page storage
nix run . -- --preview markets.png --page markets
nix run . -- --preview hardware.png --page hardware
nix run . -- --preview network.png --page network
nix run . -- --preview rebuild.png --page rebuild
nix run . -- --preview clock.png --page clock --theme ember
nix run . -- --preview-all contact-sheet.png
nix run . -- --check-contrast
nix run . -- --selftest
```

The previews use sample data. The installed service uses live data and handles UK daylight saving automatically. Continuous integration renders the contact sheet on pull requests touching the renderer, fails any text measuring below 4.5:1 contrast, and warns when the upstream design catalog moves past the commit `DESIGN.md` pins (`design-pin-check.sh`).

With `localApiPort` set, the service also listens on 127.0.0.1 only: `GET /snapshot.json` returns display state, cached weather and news, history tails and recent alerts — `?deep=1` adds storage, network and configuration readings — and `POST /alert` with `{"source", "message"}` stores a webhook alert that rides above the headlines with plain-text source credit. The local API is loopback-only by design; treat it accordingly on shared hosts.

## System page

- **CPU** is the average across all cores since the previous frame, normally one rotation interval.
- **Memory** excludes the reclaimable part of the ZFS cache (ARC), which Linux otherwise reports as used.
- **CPU temp** reads AMD die/control or Intel package sensors from Linux hwmon.
- **P100 temp** reads the NVIDIA Tesla P100 temperature via the host's `nvidia-smi`, independent of GPU device order. Missing readings display a dash.

## ZFS page

- **ZFS pools** come from `zpool list`, using the host's own ZFS package. Bars show space used, and each pool is labelled with both used and free space. On RAID-Z, the percentage is of raw capacity, including parity. Pools that are unhealthy or nearly full are listed first.

Bars turn amber at 80% used and red at 90%.

## Monitoring pages

The Voxloom and Ollama URLs default to their local API endpoints. Set `services.saturn-screen.voxloomUrl` and `ollamaUrl` to override them. Voxloom reports workflow stages until its generator reports finer progress. The GPU page reads both GPU telemetry and Ollama's running-model API.

Set `services.saturn-screen.monitoredServices` to display up to six named systemd units, with optional `healthUrls` keyed by the same display names for HTTP health probes. Errors logged in the last 24 hours are shown alongside the current state. Set `services.saturn-screen.backups` to display up to three named backup units. Each backup service records a successful run in `/var/lib/<unit-name>/last-success`. Before that marker exists, a successful last invocation with a matching completion log supplies the timestamp. ZFS scan data comes from `zpool status`.

## News page

Shows the first three stories in the [BBC News RSS feed](https://feeds.bbci.co.uk/news/rss.xml), in the BBC's own order, refreshed every 15 minutes. If the feed fails, the last headlines stay up with the time they were updated, and the service retries every minute. Headlines are BBC copyright; see the [BBC's terms for RSS feeds](https://www.bbc.co.uk/usingthebbc/terms-of-use/#15metadataandrssfeeds).

## Hardware

Target: Turing-style 3.5-inch USB monitor, USB `1a86:5722`, serial `USB35INCHIPSV2`, revision A. It uses the `cdc_acm` driver and RGB565 serial protocol. The udev rule assigns a stable `/dev/saturn-screen` path and grants the service access.

Protocol reference: [Turing Smart Screen revision A](https://github.com/mathoudebine/turing-smart-screen-python/blob/main/library/lcd/lcd_comm_rev_a.py).

Weather data: [Open-Meteo](https://open-meteo.com/).

Service logs: `journalctl -u saturn-screen -f`.
