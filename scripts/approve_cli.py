#!/usr/bin/env python3
"""Interactive terminal operator CLI to review, approve, or reject pending writes."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request


def _request(url: str, method: str = "GET", payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description="MainframeMCP HITL Approval CLI")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="Server base URL")
    parser.add_argument("--operator", default="cli-operator", help="Approver identity")
    args = parser.parse_args()

    base = args.url.rstrip("/")
    try:
        pending = _request(f"{base}/approvals?status=PENDING_APPROVAL")
    except urllib.error.URLError as exc:
        print(f"Failed to connect to {base}: {exc}", file=sys.stderr)
        return 1

    items = pending.get("approvals", [])
    if not items:
        print("No pending WRITE approvals.")
        return 0

    for item in items:
        print("\n" + "=" * 64)
        print(f"Approval ID : {item['approval_id']}")
        print(f"Tool        : {item['tool_name']} ({item['classification']})")
        print(f"Requested   : {item['requested_at']} by {item['requested_by']}")
        print(f"Inputs      : {json.dumps(item['inputs'], indent=2)}")
        choice = input("Action [a=approve / r=reject / s=skip / q=quit]: ").strip().lower()
        if choice == "q":
            break
        if choice == "s":
            continue
        note = input("Decision note (optional): ").strip()
        if choice == "a":
            res = _request(
                f"{base}/approvals/{item['approval_id']}/approve",
                method="POST",
                payload={"decided_by": args.operator, "note": note},
            )
            print(f"EXECUTED -> RC={res.get('return_code')} outputs={json.dumps(res.get('outputs'))}")
        elif choice == "r":
            res = _request(
                f"{base}/approvals/{item['approval_id']}/reject",
                method="POST",
                payload={"decided_by": args.operator, "note": note},
            )
            print(f"REJECTED -> {res['approval_id']}")
        else:
            print("Skipped (unrecognized choice).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
