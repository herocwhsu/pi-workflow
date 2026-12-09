#!/usr/bin/env bash
# setup-host.sh — Bootstrap Pi + pi-workflow on macOS or Linux.
#
# What it does:
#   1. Checks that `pi` is installed (prints install command if missing).
#   2. Merges `kiro-claude` and `kiro-codex` providers into ~/.pi/agent/models.json
#      (using macOS Keychain, Linux secret-tool, or $KIRO_PROXY_KEY — no hardcoded secrets).
#   3. Installs this package into Pi (local path by default, or git URL via --git <url>).
#   4. Optionally links Pi-native global rules (~/.pi/agent/AGENTS.md) from
#      templates/AGENTS.md (--with-rules).
#
# Usage:
#   bash scripts/setup-host.sh
#   bash scripts/setup-host.sh --skip-models
#   bash scripts/setup-host.sh --with-rules
#   bash scripts/setup-host.sh --git git:github.com/<user>/pi-workflow

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PI_AGENT_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
TEMPLATE="$REPO_DIR/scripts/models.kiro.template.json"
MODELS_FILE="$PI_AGENT_DIR/models.json"

SKIP_MODELS=0
WITH_RULES=0
PACKAGE_SPEC="$REPO_DIR"
KEY_MODE="auto" # auto | keychain | secret-tool | env

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-models) SKIP_MODELS=1; shift ;;
    --with-rules)  WITH_RULES=1; shift ;;
    --git)         PACKAGE_SPEC="$2"; shift 2 ;;
    --key-mode)    KEY_MODE="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,20p' "$0" | sed 's/^# \?//'
      exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

detect_key_expr() {
  local mode="$1"
  if [[ "$mode" == "auto" ]]; then
    if [[ "$(uname -s)" == "Darwin" ]] && command -v security >/dev/null 2>&1; then
      mode="keychain"
    elif command -v secret-tool >/dev/null 2>&1; then
      mode="secret-tool"
    else
      mode="env"
    fi
  fi

  case "$mode" in
    keychain)
      printf '%s' '!security find-generic-password -s "agent-skills-setup:kiro-gateway" -a "proxy-key" -w'
      ;;
    secret-tool)
      printf '%s' '!secret-tool lookup service agent-skills-setup:kiro-gateway account proxy-key'
      ;;
    env)
      printf '%s' '$KIRO_PROXY_KEY'
      ;;
    *)
      echo "Invalid --key-mode: $mode (use auto|keychain|secret-tool|env)" >&2
      exit 1
      ;;
  esac
}

mkdir -p "$PI_AGENT_DIR"

if [[ "$SKIP_MODELS" -eq 0 ]]; then
  KEY_EXPR="$(detect_key_expr "$KEY_MODE")"
  python3 - "$TEMPLATE" "$MODELS_FILE" "$KEY_EXPR" <<'PY'
import json, pathlib, sys

template_path, models_path, key_expr = sys.argv[1:]
tpl = json.loads(pathlib.Path(template_path).read_text())

for provider in tpl["providers"].values():
    if provider.get("apiKey") == "__KIRO_API_KEY_EXPR__":
        provider["apiKey"] = key_expr

target = pathlib.Path(models_path)
if target.exists():
    existing = json.loads(target.read_text())
else:
    existing = {"$schema": tpl["$schema"], "providers": {}}

existing.setdefault("$schema", tpl["$schema"])
existing.setdefault("providers", {})
for name, cfg in tpl["providers"].items():
    existing["providers"][name] = cfg

target.write_text(json.dumps(existing, indent=2) + "\n")
print(f"[setup-host] Updated {target} with providers: {', '.join(tpl['providers'].keys())}")
PY
fi

if [[ "$WITH_RULES" -eq 1 ]]; then
  RULES_SRC="${PI_WORKFLOW_RULES:-$REPO_DIR/templates/AGENTS.md}"
  RULES_DST="$PI_AGENT_DIR/AGENTS.md"
  if [[ -f "$RULES_SRC" ]]; then
    if [[ ! -e "$RULES_DST" ]]; then
      ln -s "$RULES_SRC" "$RULES_DST"
      echo "[setup-host] Linked $RULES_DST -> $RULES_SRC"
    else
      echo "[setup-host] $RULES_DST already exists; leaving untouched."
    fi
  else
    echo "[setup-host] Rules source not found: $RULES_SRC (skipped)"
  fi
fi

if ! command -v pi >/dev/null 2>&1; then
  echo "[setup-host] 'pi' binary not found on PATH."
  echo "  Install Pi first: curl -fsSL https://pi.dev/install.sh | sh"
  echo "  Then run:         pi install $PACKAGE_SPEC"
  exit 0
fi

echo "[setup-host] Installing Pi package: $PACKAGE_SPEC"
pi install "$PACKAGE_SPEC"
echo "[setup-host] Done. Run /reload inside Pi (or restart pi) and check /model."
