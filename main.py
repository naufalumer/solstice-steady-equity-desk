"""Offline grader entrypoint for the Solstice race entry.

The live bot runs on our own machine against predicted.gg; the sandbox
has no network and no secrets, so its whole job is to hand the grader
the signed bind receipt exactly as committed. We validate the receipt
shape first (a malformed bind should fail loudly here, not score as a
silent zero), then write the original bytes through unchanged so two
grader runs see byte-identical output.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys


def receipt_path() -> Path:
    mounted = os.environ.get("MAKEFUN_BOT_DIR", "").strip()
    if mounted:
        return Path(mounted) / "PREDICTED.json"
    return Path(__file__).resolve().parent / "PREDICTED.json"


def output_path() -> Path:
    folder = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "PREDICTED.json"


def check_receipt(raw: bytes) -> str:
    doc = json.loads(raw.decode("utf-8"))
    handle = doc.get("handle")
    order = doc.get("order") or {}
    receipt = doc.get("receipt") or {}
    nonce = str(order.get("client_order_id", ""))
    if not handle or not nonce.startswith("mf1:") or len(nonce) != 44:
        raise ValueError("PREDICTED.json is missing its handle or bind nonce")
    if not receipt.get("signature") or not receipt.get("agent_id"):
        raise ValueError("PREDICTED.json receipt is unsigned")
    return str(handle)


def main() -> int:
    source = receipt_path()
    try:
        raw = source.read_bytes()
        handle = check_receipt(raw)
    except (OSError, ValueError) as exc:
        print(f"bind receipt unusable at {source}: {exc}", file=sys.stderr)
        return 1
    target = output_path()
    target.write_bytes(raw)
    print(f"wrote bind receipt for @{handle} "
          f"sha256={hashlib.sha256(raw).hexdigest()} to {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
