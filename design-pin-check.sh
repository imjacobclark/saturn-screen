#!/usr/bin/env bash
# Compare the design catalog's master branch with the commit DESIGN.md pins.
set -euo pipefail
pin=$(grep -oE '[0-9a-f]{40}' DESIGN.md | head -n1)
latest=$(curl -sf 'https://api.github.com/repos/mjmirza/apple-design-system/commits?per_page=1' \
  | grep -m1 '"sha"' | grep -oE '[0-9a-f]{40}')
if [ -z "$pin" ] || [ -z "$latest" ]; then
  echo "::warning::Could not compare design pins (network unavailable or page layout changed)"
  exit 0
fi
if [ "$pin" = "$latest" ]; then
  echo "Design pin current: $pin"
else
  echo "::warning::Design catalog moved: pinned $pin, master is $latest. Re-read the changed docs before merging UI work."
  exit 1
fi