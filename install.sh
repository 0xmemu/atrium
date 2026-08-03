#!/usr/bin/env sh
# Install Atrium as a global opencode agent, available in every project.
set -e
DEST="${XDG_CONFIG_HOME:-$HOME/.config}/opencode/agents"
mkdir -p "$DEST"
cp agents/atrium.md "$DEST/atrium.md"
echo "installed: $DEST/atrium.md"
echo
echo "Next:"
echo "  1. Set Atrium's model — edit the 'model:' line in $DEST/atrium.md"
echo "     Run 'opencode models' to see the IDs your gateway exposes."
echo "  2. Verify it loaded:  opencode agent list | grep atrium"
echo "  3. Inspect its resolved permissions:  opencode debug agent atrium"
