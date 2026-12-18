"""Scripted fake adapter for hermetic tests. The prompt (sent on stdin) carries `@fake <cmd> <arg>` lines."""
import json
import sys

from . import base

# The child reads one JSON line from stdin and prints JSON lines.
CHILD = r'''
import json, os, select, shlex, signal, subprocess, sys, time
def out(**kw):
    sys.stdout.write(json.dumps(kw) + "\n"); sys.stdout.flush()
req = json.loads(sys.stdin.readline())
sid = req.get("resume_id") or "fake-%d-%s" % (os.getpid(), os.urandom(3).hex())
out(k="session", id=sid)
out(k="text", text="prompt-bytes=%d" % len(req["prompt"].encode()))
status, result = "completed", "done"
def sleep(sec):
    end = time.time() + sec
    while time.time() < end:
        r = select.select([sys.stdin], [], [], 0.05)[0]
        if r and not sys.stdin.readline():
            sys.exit(0)  # stdin EOF = graceful cancel
for line in req["prompt"].splitlines():
    if not line.startswith("@fake "):
        continue
    cmd, _, arg = line[6:].partition(" ")
    if cmd == "text": out(k="text", text=arg)
    elif cmd == "tool": out(k="tool", name=arg, status="ok")
    elif cmd == "usage":
        i, o = arg.split(); out(k="usage", input=int(i), output=int(o), cache=0, cost=0.01)
    elif cmd == "error":
        cls, _, msg = arg.partition(" "); out(k="error", cls=cls, message=msg); status = "failed"
    elif cmd == "sleep": sleep(float(arg))
    elif cmd == "ignore": time.sleep(float(arg))  # deaf to the graceful cancel (stdin EOF): finishes on its own
    elif cmd == "hang":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        out(k="text", text="hanging")
        while True: time.sleep(1)
    elif cmd == "write":
        try:
            open(arg, "w").write("x"); out(k="tool", name="write:" + arg, status="ok")
        except OSError as e:
            out(k="tool", name="write:" + arg, status="denied")
    elif cmd == "sh":
        rc = subprocess.run(shlex.split(arg), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        out(k="tool", name="sh", status="ok" if rc == 0 else "exit=%d" % rc)
    elif cmd == "env": out(k="text", text="env %s=%s" % (arg, os.environ.get(arg)))
    elif cmd == "ls": out(k="text", text="ls " + ",".join(sorted(os.listdir(arg))))
    elif cmd == "read":
        try:
            data = open(arg).read()
        except OSError as e:
            data = "ERR %s" % e
        out(k="text", text=data)
    elif cmd == "append":
        path, _, data = arg.partition(" "); open(path, "a").write(data)
    elif cmd == "put":
        path, _, data = arg.partition(" "); open(path, "w").write(data)
    elif cmd == "echo": out(k="text", text=req["prompt"])
    elif cmd == "result": result = arg
    elif cmd == "exit": sys.exit(int(arg))
    elif cmd == "crash": os.kill(os.getpid(), signal.SIGKILL)
out(k="result", status=status, text=result)
'''


class Adapter(base.Adapter):
    name = "fake"

    def capabilities(self):
        return {"resume": True, "steer": False, "interrupt": True, "usage": True,
                "structured_errors": True, "min_version": None,
                "bypass_supported": self.name != "pi"}

    def probe(self):
        return {"binary": sys.executable, "version": "fake-1", "auth": "unknown"}

    def credential_spec(self):
        return base.CredSpec("QUINTET_FAKE_HOME", "~/.quintet-fake-home", ("auth.json",), ("FAKE_API_KEY",))

    def harness_effort_map(self):
        return {e: e for e in ("low", "medium", "high", "xhigh", "max")}

    def tool_restriction(self, access, permissions="role"):
        return "advisory"

    def argv_env(self, spec):
        return [sys.executable, "-I", "-B", "-c", CHILD], {}

    def drive(self, proc, spec, emit, cancel_event):
        try:
            proc.stdin.write(json.dumps({"prompt": spec.prompt, "resume_id": spec.resume_id}) + "\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            return None
        native = None
        result = None
        for line in proc.stdout:
            emit.raw(line.rstrip("\r\n"))
            try:
                m = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(m, dict):
                continue
            k = m.get("k")
            if k == "session":
                native = m.get("id")
                emit({"type": "session.started", "harness": self.name, "native_session_id": native})
            elif k == "text":
                emit({"type": "text", "text": m["text"]})
            elif k == "tool":
                emit({"type": "tool", "name": m["name"], "status": m["status"]})
            elif k == "usage":
                emit({"type": "usage", "input": m["input"], "output": m["output"], "cache": m["cache"],
                      "cost_usd": m.get("cost")})
            elif k == "error":
                emit({"type": "error", "class": m["cls"], "message": m["message"]})
            elif k == "result":
                result = {"status": m["status"], "result_text": m.get("text"), "native_session_id": native}
                break
        return result
