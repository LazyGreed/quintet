"""Local harness capture shared by the opt-in qualification suites."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import matched_trials as matched

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("live_rt_common", ROOT / "tests" / "live-rt-common.py")
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)
sys.path.insert(0, str(ROOT / "runtime"))

from quintet_rt.adapters import agy, claude, pi

ADAPTERS = {"pi": pi, "claude": claude, "agy": agy}


def environment():
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k not in {
        *common.FAKE_ENV, "QUINTET_WORKER", "QUINTET_SESSION_DIR", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
    }} | {"PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1"}


def harness_identity(harness, binary=None):
    path = shutil.which(binary or harness)
    if not path:
        raise ValueError("harness binary unavailable: %s" % (binary or harness))
    path = Path(path).resolve()
    run = subprocess.run([str(path), "--version"], env=environment(), capture_output=True, text=True, timeout=15)
    if run.returncode or not run.stdout.strip():
        raise ValueError("could not establish %s version" % harness)
    version = run.stdout.strip().splitlines()[0]
    if harness == "agy" and agy.below_minimum(version):
        raise ValueError("Antigravity below adapter minimum: %s" % version)
    if harness == "claude" and not claude.version_gate(version)["usable"]:
        raise ValueError("Claude Code below adapter minimum: %s" % version)
    return {"path": str(path), "version": version, "sha256": matched.digest(path.read_bytes())}


def process(argv, cwd, env, prefix, timeout, stdin=None, measure=False):
    """Capture stdout/stderr even on timeout, killing the separately launched process group."""
    stdout = prefix.with_suffix(".jsonl")
    stderr = prefix.with_suffix(".stderr")
    start = time.monotonic()
    sampler = None
    timed_out = False
    with stdout.open("wb") as out, stderr.open("wb") as err:
        child = subprocess.Popen(argv, cwd=cwd, env=env, stdout=out, stderr=err, start_new_session=True,
                                 stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL)
        try:
            if measure and Path("/proc/self/stat").is_file():
                from run import Sampler
                sampler = Sampler(child.pid)
                sampler.start()
            try:
                child.communicate(stdin, timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            samples = sampler.finish() if sampler else {}
    return {"trace": str(stdout), "stderr": str(stderr), "wall_seconds": time.monotonic() - start,
            "wall_censored": timed_out, "exit_code": child.returncode, "samples": samples,
            "process_overhead": None, "rss_mb": None}


def assistant_content(message):
    value = message.get("content")
    if isinstance(value, str):
        return value
    return "".join(b.get("text", "") for b in value or [] if isinstance(b, dict) and b.get("type") == "text")


def read_turn(harness, trace, model):
    # Claude and Antigravity also emit newline-framed JSON, with Antigravity logging a few non-JSON lines.
    if harness == "pi":
        records, truncated = matched.pi_records(trace)
        usage = matched.pi_usage(trace, model)
        messages = [e["message"] for e in records if e.get("type") == "message_end" and
                    e.get("message", {}).get("role") == "assistant"]
        error = next((m.get("errorMessage") or "Pi error" for m in reversed(messages)
                      if m.get("stopReason") in ("error", "aborted")), None)
        header = next((e for e in records if e.get("type") == "session"), {})
        return {"text": "\n".join(filter(None, map(assistant_content, messages))),
                "session": header.get("id"), "terminal": usage["terminal_result_seen"] and not truncated,
                "usage": usage, "provider_class": pi.classify(error) if error else None,
                "interventions": sum(e.get("type") in ("auto_retry_start", "extension_ui_request") for e in records)
                + int(error is not None)}

    records = []
    with trace.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                records.append(entry)
    if harness == "claude":
        final = next((e for e in reversed(records) if e.get("type") == "result"), {})
        messages = [e.get("message", {}) for e in records if e.get("type") == "assistant"]
        models = sorted({m["model"] for m in messages if m.get("model")})
        key_map = {v: v for v in matched.TOKEN_FIELDS}
        key_map["cache_creation_tokens"] = "cache_creation_input_tokens"
        key_map["cache_read_tokens"] = "cache_read_input_tokens"
        failed = bool(final) and (final.get("is_error") or final.get("subtype") != "success")
        error = (str(final.get("result") or final.get("errors") or final.get("subtype"))
                 if failed else None)
        provider_class = claude.classify(error) if error else None
        return {"text": final.get("result") if not failed else None, "session": final.get("session_id"),
                "terminal": bool(final) and not failed, "provider_class": provider_class,
                "interventions": (int(bool(failed)) + len(final.get("permission_denials") or [])) if final else None,
                "usage": {**{k: counter(final.get("usage"), v) for k, v in key_map.items()},
                          "observed_models": models, "model_identity": model_status(models, model),
                          "cli_reported_cost_usd": final.get("total_cost_usd"), "billed_cost_usd": None,
                          "assistant_messages": len({m["id"] for m in messages if m.get("id")}) or None}}

    final = next((e.get("result", {}) for e in reversed(records) if e.get("event") == "result"
                  and e.get("result", {}).get("status") not in (None, "RUNNING")), {})
    models = sorted({value for e in records for value in (e.get("model"), e.get("result", {}).get("model"))
                     if isinstance(value, str) and value})
    session = final.get("conversation_id") or next((e.get("conversation_id") for e in records
                                                    if e.get("event") == "init"), None)
    failed = bool(final) and final.get("status") != "SUCCESS"
    return {"text": final.get("response"), "session": session, "terminal": final.get("status") == "SUCCESS",
            "provider_class": agy.classify_error(agy._error_text(final.get("error"))) if failed else None,
            "interventions": int(failed) if final else None,
            "usage": {**{k: counter(final.get("usage"), k) for k in matched.TOKEN_FIELDS},
                      "observed_models": models, "model_identity": model_status(models, model),
                      "assistant_messages": None, "cli_reported_cost_usd": None, "billed_cost_usd": None}}


def counter(usage, key):
    value = usage.get(key) if isinstance(usage, dict) else None
    return value if type(value) is int and value >= 0 else None


def model_status(observed, expected):
    return "UNVERIFIED" if not observed else "MATCHED" if observed == [expected] else "MISMATCH"


def capture_turn(harness, identity, model, effort, cwd, prefix, prompt, timeout, *, session=None,
                 policy_file=None, session_dir=None, read_tools=False, measure=False):
    env = environment()
    stdin = None
    if harness == "pi":
        argv = [identity["path"], "--mode", "json", "--print", *pi.LOCKDOWN_FLAGS, "--model", model,
                "--thinking", effort]
        argv += ["--tools", ",".join(pi.READ_TOOLS)] if read_tools else ["--no-tools"]
        argv += ["--session-dir", str(session_dir), "--session", session] if session else ["--no-session"]
        if policy_file:
            argv += ["--append-system-prompt", str(policy_file)]
        argv += ["--", prompt]
    elif harness == "claude":
        argv = [identity["path"], "-p", "--output-format", "stream-json", "--verbose", "--safe-mode",
                "--strict-mcp-config", "--disable-slash-commands", "--setting-sources", "", "--tools", "",
                "--model", model, "--effort", effort]
        if session:
            argv += ["--resume" if session_dir else "--session-id", session]
        if policy_file:
            argv += ["--append-system-prompt", policy_file.read_text(encoding="utf-8")]
        stdin = prompt.encode()
    else:
        spec = SimpleNamespace(account=None, access="read", effort=effort, resume_id=session, model=model,
                               permissions="role")
        argv, extra = agy.Adapter().argv_env(spec)
        argv[0] = identity["path"]
        env.update(extra)
        stdin = (json.dumps({"event": "user", "message": {"content": prompt}}) + "\n").encode()

    row = process(argv, cwd, env, prefix, timeout, stdin=stdin, measure=measure)
    try:
        row.update(read_turn(harness, Path(row["trace"]), model))
    except ValueError as exc:
        row.update(terminal=False, capture_error=str(exc), text=None)
    usage = row.get("usage", {})
    row["status"] = ("BLOCKED" if row.get("provider_class") in common.ERR_BLOCKED else
                     "PASS" if row["exit_code"] == 0 and row.get("terminal") and row.get("text")
                     and usage.get("model_identity") != "MISMATCH" else "FAIL")
    return row
