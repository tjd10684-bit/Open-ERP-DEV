"""A scriptable helper program for measurement-module host tests (not collected as a test).

Usage: python fake_measurement_module.py <behavior> <comma-separated asset ids> [module id]
"""

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

behavior = sys.argv[1]
assets = [item for item in sys.argv[2].split(",") if item]
module_id = sys.argv[3] if len(sys.argv) > 3 else "fake-gauge"
out = sys.stdout.buffer


def send(message):
    out.write(json.dumps(message).encode("utf-8") + b"\n")
    out.flush()


def reply(request_id, result=None, error=None):
    message = {"jsonrpc": "2.0", "id": request_id}
    message.update({"error": error} if error else {"result": result})
    send(message)


pending_capture = None
held = False
print(f"fake helper starting: {behavior}", file=sys.stderr, flush=True)
for raw in sys.stdin.buffer:
    message = json.loads(raw)
    method, request_id, params = message.get("method"), message.get("id"), message.get("params") or {}
    if method == "initialize":
        data_dir = Path(params["data_dir"])
        protocol = 2 if behavior == "protocol-2" else params["protocol_version"]
        reported = "someone-else" if behavior == "wrong-id" else module_id
        reply(request_id, {
            "protocol_version": protocol, "module": {"id": reported, "name": "Fake", "version": "1.0"},
            "acquisition_mode": "fresh" if behavior == "fresh" else "latest", "capabilities": {"setup": True},
            "echo_data_dir": params["data_dir"],
        })
    elif method == "linked_assets":
        reply(request_id, {"asset_ids": assets})
    elif method == "capture":
        if behavior == "noise":
            out.write(b"debug print on stdout\n")
            out.flush()
        elif behavior == "crash-on-capture":
            sys.exit(3)
        elif behavior == "capture-error":
            reply(request_id, error={"code": 1001, "message": "Transmitter 02 is out of range."})
        elif behavior == "slow-capture" and not held:
            pending_capture, held = (request_id, params), True
        else:
            now = datetime.now(timezone.utc).isoformat()
            reply(request_id, {
                "capture_id": params["capture_id"], "asset_id": params["asset_id"], "value": 1.25,
                "units": params["units"], "source_id": "CH01", "received_at": now,
                "acquisition_mode": "fresh" if behavior == "fresh" else "latest", "sampled_at": None,
            })
    elif method == "cancel" and pending_capture is not None:
        late_id, late = pending_capture
        pending_capture = None
        reply(late_id, {
            "capture_id": late["capture_id"], "asset_id": late["asset_id"], "value": 9.99, "units": late["units"],
            "source_id": "LATE", "received_at": datetime.now(timezone.utc).isoformat(), "acquisition_mode": "latest",
        })
    elif method == "open_setup":
        if behavior == "record-setup":
            (data_dir / "setup.json").write_text(json.dumps(params), encoding="utf-8")
        if behavior == "bad-setup-reply":
            reply(request_id, error={"code": "invalid-code", "message": "Broken reply"})
            continue
        assets.append("asset-added")
        send({"jsonrpc": "2.0", "method": "status", "params": {"state": "warning", "message": "Battery low"}})
        reply(request_id, {})
    elif method == "shutdown":
        if behavior == "ignore-shutdown":
            continue
        reply(request_id, None)
        break
    elif request_id is not None:
        reply(request_id, error={"code": -32601, "message": f"Unknown method {method}"})
if behavior == "ignore-shutdown":
    time.sleep(60)
