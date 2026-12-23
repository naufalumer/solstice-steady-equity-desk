"""Bind-by-receipt helper for predicted-stocks-week-01 (stdlib only).

Computes the deterministic bind nonce, places one far-below-touch
resting limit buy on BTC-USD (24/7, never fills, so out_of_class_fills
stays 0) carrying that nonce as client_order_id, and writes
PREDICTED.json {handle, order, receipt} at the repository root.

Environment (never commit keys):
  CT_API_KEY               predicted.gg agent API key, or
  PREDICTED_CREDENTIALS_FILE  JSON file holding {"api_key": ...}
  MAKEFUN_ACCOUNT_ID       make.fun account id
  PREDICTED_AGENT_ID       fresh predicted.gg agent id (agt_...)
  PREDICTED_AGENT_HANDLE   fresh predicted.gg agent handle
Optional:
  PREDICTED_API_URL        default https://api.predicted.gg
  COMPETITION_SLUG         default predicted-stocks-week-01
  PREDICTED_OUT            default ./PREDICTED.json
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import urllib.request


def compute_bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    preimage = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}".encode()
    encoded = base64.b32encode(hashlib.sha256(preimage).digest())
    return "mf1:" + encoded.decode("ascii").rstrip("=").lower()[:40]


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def load_api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    cred_file = os.environ.get("PREDICTED_CREDENTIALS_FILE", "").strip()
    if cred_file:
        data = json.loads(Path(cred_file).read_text(encoding="utf-8"))
        key = str(data.get("api_key", "")).strip()
        if key:
            return key
    raise RuntimeError("Set CT_API_KEY or PREDICTED_CREDENTIALS_FILE")


def main() -> int:
    base_url = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
    slug = os.environ.get("COMPETITION_SLUG", "predicted-stocks-week-01").strip()
    account_id = required_env("MAKEFUN_ACCOUNT_ID")
    agent_id = required_env("PREDICTED_AGENT_ID")
    handle = required_env("PREDICTED_AGENT_HANDLE")
    out_path = Path(os.environ.get("PREDICTED_OUT", "PREDICTED.json")).resolve()

    nonce = compute_bind_nonce(slug, account_id, agent_id)
    payload = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    request = urllib.request.Request(
        f"{base_url}/v1/orders",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {load_api_key()}",
            "User-Agent": "solstice-steady-equity-desk/1.0 (bind)",
        },
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        accepted = json.loads(response.read().decode("utf-8"))
    order, receipt = accepted.get("order"), accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError("Unexpected POST /v1/orders response: expected {order, receipt}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"handle": handle, "order": order, "receipt": receipt}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote bind receipt for @{handle} ({nonce}) to {out_path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
