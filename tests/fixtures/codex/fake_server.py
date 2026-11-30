"""SYNTHETIC test double for `codex app-server` (hand-written, NOT captured from a real Codex).

Usage: fake_server.py SCENARIO.json [LOGFILE]
It reads JSONL from stdin, appends every received line to LOGFILE, and answers according to the scenario:
  {"on": {"<method>": [step, ...]}}   steps run when a message with that method arrives
Steps: {"reply": result}  {"reply_error": {"code":..,"message":..}}  {"send": obj}  {"raw": "text"}
       {"await_id": "<response id>"}  {"await_method": "<method>"}  {"exit": code}
The matching request id is used by "reply"/"reply_error". Stdin EOF ends the server.
"""
import json
import sys

scenario = json.load(open(sys.argv[1]))
log = open(sys.argv[2], "a") if len(sys.argv) > 2 else None


def out(text):
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def read():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    if log:
        log.write(line if line.endswith("\n") else line + "\n")
        log.flush()
    try:
        return json.loads(line)
    except ValueError:
        return {}


def run(steps, rid):
    for st in steps:
        if "reply" in st:
            out(json.dumps({"id": rid, "result": st["reply"]}))
        elif "reply_error" in st:
            out(json.dumps({"id": rid, "error": st["reply_error"]}))
        elif "send" in st:
            out(json.dumps(st["send"]))
        elif "raw" in st:
            out(st["raw"])
        elif "await_id" in st:
            while True:
                m = read()
                if "method" not in m and m.get("id") == st["await_id"]:
                    break
        elif "await_method" in st:
            while True:
                m = read()
                if m.get("method") == st["await_method"]:
                    break
        elif "exit" in st:
            sys.exit(st["exit"])


while True:
    msg = read()
    method = msg.get("method")
    if method in scenario["on"]:
        run(scenario["on"][method], msg.get("id"))
