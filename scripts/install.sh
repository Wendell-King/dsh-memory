#!/usr/bin/env bash
# Install dsh-memory into the dsh "web" profile (safe to re-run).
set -euo pipefail
cd "$(dirname "$0")/.."

python3 -m pip install -e . --no-deps >/dev/null

PROFILE="${DSH_PROFILE:-$HOME/.dsh/profiles/web}"
STAMP="$(date +%Y%m%d-%H%M%S)"
[ -f "$PROFILE/package.json" ] && cp "$PROFILE/package.json" "$PROFILE/package.json.bak-dsh-memory-$STAMP"
[ -f "$PROFILE/cordis.patch.yml" ] && cp "$PROFILE/cordis.patch.yml" "$PROFILE/cordis.patch.yml.bak-dsh-memory-$STAMP"

dsh plugin --profile web add "$PWD/plugin"

python3 - "$PROFILE/package.json" <<'PY'
import json, sys
p = sys.argv[1]
d = json.load(open(p, encoding="utf-8"))
b = d.setdefault("dsh", {}).setdefault("profile", {}).setdefault("bundles", [])
if "dsh-memory-plugin" not in b:
    b.append("dsh-memory-plugin")
json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
PY

echo "installed. Restart deepseek-shell (or the dsh-go app) to load the plugin."
echo "dashboard url: $HOME/.dsh/memory/dashboard-url.txt"

