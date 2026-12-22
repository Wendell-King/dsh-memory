#!/usr/bin/env bash
# Install dsh-memory into the dsh "web" profile (safe to re-run).
set -euo pipefail
cd "$(dirname "$0")/.."

WITH_MODELS=0
WITH_LLM=0
for arg in "$@"; do
  case "$arg" in
    --with-models) WITH_MODELS=1 ;;
    --with-llm) WITH_LLM=1 ;;
    --help)
      echo "Usage: bash scripts/install.sh [--with-models] [--with-llm]"
      echo "  --with-models  download bge-m3 + Qwen2.5-3B (about 2.7GB)"
      echo "  --with-llm     install llama-cpp-python for local Qwen distillation"
      exit 0
      ;;
    *)
      echo "unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

if [ "$WITH_LLM" = 1 ]; then
  python3 -m pip install -e ".[llm]" >/dev/null
else
  python3 -m pip install -e . >/dev/null
fi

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

if [ "$WITH_MODELS" = 1 ]; then
  python3 scripts/download_models.py
fi

echo "installed. Restart deepseek-shell (or the dsh-go app) to load the plugin."
echo "dashboard url: $HOME/.dsh/memory/dashboard-url.txt"
