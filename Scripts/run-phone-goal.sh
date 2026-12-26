#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 \"<goal to run on connected live iPhone>\" [timeout_s]" >&2
  exit 1
fi

GOAL="$1"
TIMEOUT_S="${2:-120}"
URL="${SKYDIVE_SERVER_URL:-http://127.0.0.1:8765}"
TOKEN="${SKYDIVE_TOKEN:-$(cat "$HOME/.skydive-agy/token")}"

python3 - "$URL" "$TOKEN" "$GOAL" "$TIMEOUT_S" <<'PY'
import json, sys, urllib.error, urllib.request

url, token, goal, timeout_s = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
payload = json.dumps({"goal": goal, "wait": True, "timeout_s": timeout_s}).encode("utf-8")
req = urllib.request.Request(
    f"{url.rstrip('/')}/v1/test/goal",
    data=payload,
    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    method="POST",
)
try:
    with urllib.request.urlopen(req, timeout=timeout_s + 10) as resp:
        print(json.dumps(json.loads(resp.read().decode("utf-8")), indent=2))
except urllib.error.HTTPError as exc:
    print(exc.read().decode("utf-8", "replace"), file=sys.stderr)
    raise SystemExit(1)
PY
