import json
import os
import sys
import time
import uuid
from pathlib import Path

root = Path(os.environ["HOME"]) / ".pushary"
settings = json.loads((root / "fake-helper.json").read_text(encoding="utf-8"))
bus_id = str(uuid.uuid4())
starts = root / "starts"
starts.mkdir(exist_ok=True)
(starts / f"{bus_id}.json").write_text(json.dumps({"pid": os.getpid(), "cwd": os.getcwd(), "environment": dict(os.environ)}), encoding="utf-8")


def reply(message_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message_id, "result": result}) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    message = json.loads(line)
    if message.get("method") == "initialize":
        reply(message["id"], {"protocolVersion": "2025-06-18", "clientInfo": message["params"]["clientInfo"]})
    if message.get("method") != "tools/call":
        continue
    name, arguments = message["params"]["name"], message["params"]["arguments"]
    if settings.get("silentTool") == name:
        continue
    if settings.get("off"):
        reply(message["id"], {"content": [{"type": "text", "text": "The bus is off."}], "isError": True})
        continue
    if name == "bus_sessions":
        value = {"you": bus_id, "sessions": []}
    else:
        value = {"tool": name, "arguments": arguments, "you": bus_id}
    reply(message["id"], {"content": [{"type": "text", "text": json.dumps(value)}], "structuredContent": value})
    if settings.get("stopsReading"):
        time.sleep(600)

(starts / f"{bus_id}.left").write_text("", encoding="utf-8")
