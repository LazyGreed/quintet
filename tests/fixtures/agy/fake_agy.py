"""SYNTHETIC test double for `agy --input-format stream-json --output-format stream-json` (hand-written; the
event shapes follow the vendor documentation and were NOT captured from a real agy).

Usage: fake_agy.py STREAM.jsonl [LOGFILE]
Reads one stdin line (the user event, appended to LOGFILE), then replays STREAM line by line. Directives:
  "# ..."        comment, skipped
  "@wait-eof"    block until stdin closes, exit 0
  "@wait-sigint" on SIGINT print a result event with status INTERRUPTED and exit 130; waits up to 30 s
  "@exit N"      exit with code N
Every other line is written to stdout verbatim (so tests can include malformed lines).
"""
import json
import signal
import sys
import time

stream = open(sys.argv[1]).read().splitlines()
log = open(sys.argv[2], "a") if len(sys.argv) > 2 else None
first = sys.stdin.readline()
if log:
    log.write(first if first.endswith("\n") else first + "\n")
    log.close()


def out(text):
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def on_int(*_):
    out(json.dumps({"event": "result", "result": {"status": "INTERRUPTED", "response": "", "conversation_id": "conv-int"}}))
    sys.exit(130)


for line in stream:
    if not line or line.startswith("#"):
        continue
    if line == "@wait-eof":
        sys.stdin.read()
        sys.exit(0)
    if line == "@wait-sigint":
        signal.signal(signal.SIGINT, on_int)
        end = time.time() + 30
        while time.time() < end:
            time.sleep(0.05)
        sys.exit(3)
    if line.startswith("@exit "):
        sys.exit(int(line.split()[1]))
    out(line)
