#!/usr/bin/env python3
"""3-arm comparative benchmark: Original V2 vs Improved V2 vs Improved V3 (stdlib only, Python 3.8+).

Modes:
  --offline    Deterministic protocol-replay using real Git repos, real install.sh,
               real verification scripts, and real quintet-rt FakeAdapter inside bwrap.
  --live-plan     Print the matched trial protocol.
  --prepare-live  Materialize matched fixtures and command recipes locally.
  --live          Report the prerequisites for externally run provider trials.
"""
import argparse
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True

import matched_trials
import replay_profile

HERE = Path(__file__).resolve().parent
V3_ROOT = HERE.parent
SCENARIOS = ("S1", "S2", "S3", "S4", "S5", "S6")
ORIGINAL_V2 = "1011d1a"
# Reference pricing (USD per 1M tokens) for offline deterministic protocol-replay cost estimation.
PRICE_INPUT_PER_M = 3.0
PRICE_OUTPUT_PER_M = 15.0
PRICE_CACHE_READ_PER_M = 0.30
PRICE_CACHE_CREATE_PER_M = 3.75

HIDDEN_PROBES = {
    "S1": "from a import value; assert [value(n) for n in (-9, 0, 21)] == [-8, 1, 22]",
    "S2": "import a, b; assert [a.value(4), b.value(-7)] == [5, -14]",
    "S3": 'import a, b, c; assert a.error(29) == {"errorCode": 29}; assert b.render(a.error(29)) == "29"; assert c.value(-2) == -6',
    "S4": 'import a; assert [a.value(3), a.value(-1)] == [4, 0]',
    "S5": "from a import value; assert [value(n) for n in (-9, 0, 21)] == [-8, 1, 22]",
    "S6": "import a, b; assert all(b.decode(a.encode(n)) == n for n in (1, 12, 107))",
}


def _clean_env(extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        LC_ALL="C",
        GIT_AUTHOR_NAME="bench",
        GIT_AUTHOR_EMAIL="bench@example.invalid",
        GIT_COMMITTER_NAME="bench",
        GIT_COMMITTER_EMAIL="bench@example.invalid",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_SYSTEM="/dev/null",
        PYTHONDONTWRITEBYTECODE="1",
    )
    if extra:
        env.update(extra)
    return env


def _run(cmd, cwd, env=None, check=True):
    env = env or _clean_env()
    profile = replay_profile.active
    r = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=profile.env(env) if profile else env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    if profile:
        profile.driver_spawns += 1
    if check and r.returncode != 0:
        raise RuntimeError("command %s failed (rc=%d): %s" % (cmd, r.returncode, r.stderr.strip() or r.stdout.strip()))
    return r


def _git(repo, *args, check=True):
    return _run(["git", "-C", str(repo)] + list(args), repo, check=check)


def _put(root, rel, text):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _commit(repo, msg):
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def setup_scenario_repo(repo_dir, scenario, *, matched=False):
    """Initialize a real Git repo for `scenario` and return its pinned base SHA."""
    repo = Path(repo_dir)
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Quintet Bench")
    _git(repo, "config", "user.email", "bench@example.invalid")
    _put(repo, ".gitignore", "__pycache__/\n.quintet/\n")
    _put(repo, "a.py", "def value(n):\n    return n - 1\n")
    if scenario in ("S2", "S3"):
        _put(repo, "b.py", "def value(n):\n    return n\n")
    if scenario == "S3":
        _put(repo, "shared/types/error.py", 'KEY = "code"\n')
        api = ("def error(n):\n    return {}\n" if matched else
               "from shared.types.error import KEY\n\ndef error(n):\n    return {KEY: n}\n")
        _put(repo, "a.py", api)
        _put(repo, "b.py", "def render(error):\n    raise NotImplementedError\n")
        _put(repo, "c.py", "def value(n):\n    return n\n")
    elif scenario == "S6":
        _put(repo, "a.py", "def encode(n):\n    raise NotImplementedError\n")
        _put(repo, "b.py", "def decode(s):\n    raise NotImplementedError\n")
    return _commit(repo, "Scenario %s baseline" % scenario)


def install_arm(arm_dir, repo_dir, home_dir, with_runtime=False):
    """Run real install.sh in isolated HOME/XDG and return (rendered_rule_bytes, launcher_path_or_None)."""
    xdg_cfg = Path(home_dir) / "xdg_cfg"
    xdg_data = Path(home_dir) / "xdg_data"
    xdg_state = Path(home_dir) / "xdg_state"
    for d in (xdg_cfg, xdg_data, xdg_state):
        d.mkdir(parents=True, exist_ok=True)
    env = _clean_env({
        "HOME": str(home_dir),
        "XDG_CONFIG_HOME": str(xdg_cfg),
        "XDG_DATA_HOME": str(xdg_data),
        "XDG_STATE_HOME": str(xdg_state),
        "QUINTET_STATE_DIR": str(xdg_state / "quintet-bench"),
    })
    cmd = ["bash", str(Path(arm_dir) / "install.sh"), "--harness", "claude", "--scope", "project",
           "--target", str(repo_dir), "--no-tui", "--no-web"]
    # Support older Q0 install.sh if --workflow flag differs, though origin/main supports --workflow v2.
    cmd += ["--workflow", "v2"]
    if with_runtime:
        cmd += ["--coordinator", "claude", "--felix", "pi", "--vera", "codex"]
    r = _run(cmd, repo_dir, env=env, check=False)
    if r.returncode != 0:
        raise RuntimeError("install.sh failed for %s: %s" % (arm_dir, r.stderr.strip() or r.stdout.strip()))
    rule_file = Path(repo_dir) / "CLAUDE.md"
    rule_bytes = rule_file.stat().st_size if rule_file.is_file() else 0
    launcher = xdg_data / "quintet" / "runtime" / "quintet-rt"
    return rule_bytes, (str(launcher) if launcher.is_file() else None), env


def _probe_hidden(repo_dir, branch, scenario):
    env = _clean_env()
    # Check out integration branch in a temp worktree or run directly if checked out.
    with tempfile.TemporaryDirectory() as tmp:
        wt = Path(tmp) / "probe"
        _git(repo_dir, "worktree", "add", "--detach", str(wt), branch)
        try:
            r = _run([sys.executable, "-B", "-c", HIDDEN_PROBES[scenario]], wt, env=env, check=False)
            return r.returncode == 0
        finally:
            _git(repo_dir, "worktree", "remove", "--force", str(wt), check=False)


JUDGE_GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "LC_ALL": "C",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_EXTERNAL_DIFF": "/usr/bin/false",
}


def _judge_run(cmd, cwd, check=True):
    return _run(cmd, cwd, env=JUDGE_GIT_ENV, check=check)


def _judge_git(repo, *args, check=True):
    return _judge_run(["git", "-c", "core.fsmonitor=false", "-C", str(repo), *args], repo, check=check)


def _probe_live(repo, head, scenario):
    # Raw blobs bypass Git hooks and filters and bind the probe to the scored ref.
    bwrap, python = Path("/usr/bin/bwrap"), Path("/usr/bin/python3")
    if not bwrap.is_file() or not python.is_file():
        return "NOT RUN"
    with tempfile.TemporaryDirectory(prefix="qbench-judge-") as tmp:
        fixture = Path(tmp) / "fixture"
        for rel in matched_trials.OWNED[scenario]:
            entry = _judge_git(repo, "ls-tree", "--full-tree", head, "--", rel).stdout.split(maxsplit=3)
            if not entry or entry[0] not in ("100644", "100755"):
                return False
            path = fixture / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as out:
                result = subprocess.run(["/usr/bin/git", "cat-file", "blob", entry[2]], cwd=repo,
                                        env=JUDGE_GIT_ENV, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL)
            if result.returncode:
                return False

        sandbox = [str(bwrap), "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
                   "--new-session", "--clearenv", "--cap-drop", "ALL"]
        for path in ("/usr/lib", "/usr/lib64", "/lib", "/lib64", str(python)):
            if Path(path).exists():
                sandbox += ["--ro-bind", path, path]
        sandbox += ["--ro-bind", str(fixture), "/fixture", "--tmpfs", "/tmp", "--remount-ro", "/",
                    "--chdir", "/fixture", str(python), "-I", "-S", "-B", "-c"]
        # The private, per-run signals verify execution of benchmark fixtures.
        # Deliberate tampering inside the probe interpreter is outside that trust model.
        started, completed = os.urandom(16), os.urandom(16)
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb", buffering=0) as signals, os.fdopen(write_fd, "wb", buffering=0):
            os.set_blocking(read_fd, False)
            probe = (
                "import os, sys\n"
                f"os.set_inheritable({write_fd}, False)\n"
                "signal = os.write\n"
                f"signal({write_fd}, {started!r})\n"
                "sys.path.insert(0, '/fixture')\n"
                f"exec({HIDDEN_PROBES[scenario]!r}, {{}})\n"
                f"signal({write_fd}, {completed!r})\n"
            )
            try:
                result = subprocess.run(sandbox + [probe], cwd=tmp, env={}, pass_fds=(write_fd,),
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, timeout=10)
                exited_cleanly = result.returncode == 0
            except OSError:
                return "NOT RUN"
            except subprocess.TimeoutExpired:
                exited_cleanly = False
            observed = signals.read(len(started) + len(completed) + 1) or b""
        if not observed.startswith(started):
            return "NOT RUN"
        return exited_cleanly and observed == started + completed


class ReplayAccounting:
    """Deterministic protocol-replay counter for turns, tool calls, and token/cost accounting."""

    def __init__(self, rule_bytes):
        self.rule_bytes = rule_bytes
        self.turns = 0
        self.tool_calls = 0
        self.coord_input_tokens = 0
        self.coord_output_tokens = 0
        self.coord_cache_create_tokens = 0
        self.coord_cache_read_tokens = 0
        self.worker_input_tokens = 0
        self.worker_output_tokens = 0
        self.worker_cache_tokens = 0
        self._primed = False

    def _est_tokens(self, text_or_bytes):
        n = text_or_bytes if isinstance(text_or_bytes, int) else len(str(text_or_bytes).encode("utf-8"))
        return max(1, math.ceil(n / 4.0))

    def record_turn(self, prompt_payload="", output_payload=""):
        self.turns += 1
        base_toks = self._est_tokens(self.rule_bytes)
        if not self._primed:
            self.coord_cache_create_tokens += base_toks
            self._primed = True
        else:
            self.coord_cache_read_tokens += base_toks
        self.coord_input_tokens += self._est_tokens(prompt_payload) + 120
        self.coord_output_tokens += self._est_tokens(output_payload) + 40

    def record_tool(self, output_text=""):
        self.tool_calls += 1
        self.coord_input_tokens += self._est_tokens(output_text)

    def add_worker_usage(self, usage_events):
        for ev in usage_events:
            self.worker_input_tokens += int(ev.get("input") or 0)
            self.worker_output_tokens += int(ev.get("output") or 0)
            self.worker_cache_tokens += int(ev.get("cache") or 0)

    def add_simulated_worker_turn(self, brief_text, result_text):
        self.worker_input_tokens += self._est_tokens(brief_text) + 350
        self.worker_output_tokens += self._est_tokens(result_text) + 120

    def summary(self):
        inp = self.coord_input_tokens + self.worker_input_tokens
        out = self.coord_output_tokens + self.worker_output_tokens
        cc = self.coord_cache_create_tokens
        cr = self.coord_cache_read_tokens + self.worker_cache_tokens
        coord_cost = (
            self.coord_input_tokens * PRICE_INPUT_PER_M
            + self.coord_output_tokens * PRICE_OUTPUT_PER_M
            + cc * PRICE_CACHE_CREATE_PER_M
            + self.coord_cache_read_tokens * PRICE_CACHE_READ_PER_M
        ) / 1_000_000.0
        w_cost = (self.worker_input_tokens * PRICE_INPUT_PER_M + self.worker_output_tokens * PRICE_OUTPUT_PER_M
                  + self.worker_cache_tokens * PRICE_CACHE_READ_PER_M) / 1_000_000.0
        return {
            "coordination_turns": self.turns,
            "tool_calls": self.tool_calls,
            "input_tokens": None,
            "output_tokens": None,
            "cache_creation_tokens": None,
            "cache_read_tokens": None,
            "cache_tokens": None,
            "billed_cost_usd": None,
            "replay_input_tokens": inp,
            "replay_output_tokens": out,
            "replay_cache_creation_tokens": cc,
            "replay_cache_read_tokens": cr,
            "replay_cache_tokens": cc + cr,
            "replay_estimated_cost_usd": round(coord_cost + w_cost, 6),
        }


def supports_v2_landing(gate):
    help_text = _run([sys.executable, "-B", str(gate), "verify-stream", "--help"], gate.parent).stdout
    return all(flag in help_text for flag in ("--landing", "--expected-ref", "--verdict-file"))


def _v2_worker_commit(wt, rel, content, msg):
    _put(wt, rel, content)
    return _commit(wt, msg)


def run_v2_arm(arm_name, arm_dir, scenario, work_root, profile=None):
    """Execute V2 (Original or Improved) protocol replay against real Git + real verification scripts."""
    arm_path = Path(arm_dir)
    repo = Path(work_root) / "repo"
    home = Path(work_root) / "home"
    wt_root = Path(work_root) / "wts"
    wt_root.mkdir(parents=True, exist_ok=True)

    setup_scenario_repo(repo, scenario)
    rule_bytes, _, env = install_arm(arm_path, repo, home, with_runtime=False)
    # Commit installed rules so repo stays clean as baseline (just like live-graph.py).
    base_sha = _commit(repo, "Install Quintet rules")
    base_ref = "main@%s" % base_sha

    scripts_dir = arm_path / "skills" / "verification" / "scripts"
    chk_own = str(scripts_dir / "check-ownership.sh")
    chk_ro = str(scripts_dir / "check-readonly.sh")
    chk_graph = str(scripts_dir / "check-graph.sh")
    chk_rec = str(scripts_dir / "check-recovery.py")
    v2_gate = scripts_dir / "v2-gate.py"
    is_improved_v2 = arm_name == "v2_low" and v2_gate.is_file()
    canonical_landing = is_improved_v2 and supports_v2_landing(v2_gate)
    single_stream_reviews = {}

    acc = ReplayAccounting(rule_bytes)
    if profile:
        if not is_improved_v2 or scenario in ("S3", "S4", "S5", "S6"):
            profile.expected_databases.add("recovery.sqlite3")
        profile.start()
    t0_ns = time.monotonic_ns()
    redundant = 0
    stale_ev = 0
    own_viols = 0
    ledger = Path(work_root) / "recovery.sqlite3"
    int_branch = "integration/task"
    int_wt = wt_root / "_int"

    def run_cmd(argv, cwd=repo, check=True):
        r = _run(argv, cwd, env=_clean_env({"TMPDIR": tempfile.gettempdir()}), check=check)
        acc.record_tool(r.stdout + r.stderr)
        return r

    # Original V2 calls for one initialization. Improved V2 creates the ledger on first failure.
    if not is_improved_v2:
        run_cmd([sys.executable, "-B", chk_rec, "--ledger", str(ledger), "init", "--limit", "8"])

    def add_wt(sid):
        wt = wt_root / sid
        run_cmd(["git", "-C", str(repo), "worktree", "add", "-b", "wt/" + sid, str(wt), base_sha])
        return wt

    def verify_readonly(wt, label, command, expected_pass=True):
        snap = Path(work_root) / ("%s.snap" % label)
        r = run_cmd(["bash", chk_ro, "snapshot", str(wt)])
        snap.write_text(r.stdout, encoding="utf-8")
        test = run_cmd([sys.executable, "-B", "-c", command], cwd=wt, check=False)
        if (test.returncode == 0) != expected_pass:
            raise RuntimeError("unexpected fixture check result: %s\n%s" % (command, test.stderr))
        run_cmd(["bash", chk_ro, "verify", str(snap), str(wt)])
        return "PASS" if test.returncode == 0 else "FAIL"

    plan_file = Path(work_root) / "plan"
    ev_file = Path(work_root) / "evidence"
    records = {}

    def graph(command, *args, check=True):
        return run_cmd(["bash", chk_graph, command, "--plan", str(plan_file), "--base-ref", base_ref,
                        "--repo", str(repo), *args, str(ev_file)], check=check)

    def observe_ref(wt):
        branch = run_cmd(["git", "-C", str(wt), "symbolic-ref", "--short", "HEAD"]).stdout.strip()
        head = run_cmd(["git", "-C", str(wt), "rev-parse", "HEAD"]).stdout.strip()
        return "%s@%s" % (branch, head)

    def gate_args(sid, wt, paths):
        return [sys.executable, "-B", str(v2_gate), "verify-stream", "--stream", sid,
                "--base", base_ref if canonical_landing else base_sha, "--worktree", str(wt),
                *[arg for path in paths for arg in ("--write", path)]]

    def review(sid, wt, paths, command, reviewed_dir=None, upstream=None):
        if is_improved_v2:
            verification = run_cmd(gate_args(sid, wt, paths))
            ref = json.loads(verification.stdout)["ref"]
        else:
            ref = observe_ref(wt)
            run_cmd(["bash", chk_own, "--base", base_sha, "--repo", str(wt), "--head", ref.rsplit("@", 1)[1],
                     "--require-changes", "--", *paths])
        verdict = verify_readonly(reviewed_dir or wt, "vera-" + sid, command)
        bindings = ["%s=%s" % pair for pair in sorted((upstream or {}).items())]
        text = "STREAM %s; VERDICT %s; REF %s; BASE %s; VERIFIED_AGAINST %s" % (
            sid, verdict, ref, base_sha, ",".join(bindings) or "none",
        )
        acc.add_simulated_worker_turn(command, text)
        if not ev_file.exists():
            if canonical_landing:
                verdict_file = Path(work_root) / ("vera-" + sid + ".txt")
                verdict_file.write_text(text + "\n", encoding="utf-8")
                single_stream_reviews[sid] = (wt, paths, ref, verdict_file)
            return ref
        if is_improved_v2:
            run_cmd([sys.executable, "-B", str(v2_gate), "record-verdict", "--evidence", str(ev_file),
                     "--stream", sid, "--worktree", str(wt), "--ref", ref, "--verdict-text", text])
        else:
            records[sid] = "id: %s\nref: %s\nworktree: %s\nstatus: %s\nverdict_ref: %s\nverdict_base: %s\n" % (
                sid, ref, wt, verdict, ref, base_sha,
            ) + "".join("verified_against: %s\n" % binding for binding in bindings)
            ev_file.write_text("\n".join(records.values()), encoding="utf-8")
        return ref

    def land_single(sid, head):
        if canonical_landing:
            wt, paths, expected_ref, verdict_file = single_stream_reviews[sid]
            result = json.loads(run_cmd(gate_args(sid, wt, paths) + [
                "--landing", "--expected-ref", expected_ref, "--verdict-file", str(verdict_file),
            ]).stdout)
            if result.get("landing") is not True or result["ref"] != expected_ref:
                raise RuntimeError("canonical single-stream landing did not authorize %s" % expected_ref)
            head = result["ref"].rsplit("@", 1)[1]
        run_cmd(["git", "-C", str(repo), "branch", int_branch, head])

    def combine(inputs, expected_pass=True):
        graph("invalidate")
        if int_wt.is_dir():
            run_cmd(["git", "-C", str(int_wt), "reset", "--hard", base_sha])
        else:
            run_cmd(["git", "-C", str(repo), "worktree", "add", "-b", int_branch, str(int_wt), base_sha])
        heads = [ref.rsplit("@", 1)[1] for ref in inputs.values()]
        run_cmd(["git", "-C", str(int_wt), "merge", "--no-ff", "-m", "join " + scenario, *heads])
        ref = observe_ref(int_wt)
        verdict = verify_readonly(int_wt, "combined", HIDDEN_PROBES[scenario], expected_pass=expected_pass)
        bindings = ["%s=%s" % pair for pair in sorted(inputs.items())]
        text = "JOIN; VERDICT %s; INTEGRATION_REF %s; BASE %s; INPUT_REFS %s" % (
            verdict, ref, base_sha, ",".join(bindings),
        )
        acc.add_simulated_worker_turn(HIDDEN_PROBES[scenario], text)
        if is_improved_v2:
            run_cmd([sys.executable, "-B", str(v2_gate), "record-verdict", "--evidence", str(ev_file),
                     "--combined", "--verdict-text", text])
        else:
            ev_file.write_text("\n".join(records.values()) +
                               "\nstatus: %s\nintegration_ref: %s\nverdict_base: %s\n" % (verdict, ref, base_sha) +
                               "".join("input_ref: %s\n" % binding for binding in bindings), encoding="utf-8")
        result = graph("join", "--integration-ref", ref, "--integration-worktree", str(int_wt), check=expected_pass)
        if not expected_pass and result.returncode != 1:
            raise RuntimeError("join did not reject the failing combined verdict")

    if scenario == "S1":
        acc.record_turn("Dispatch S1 single-stream felix", "git worktree add wt/a")
        wt_a = add_wt("a")
        acc.add_simulated_worker_turn("Fix a.value(n)", "committed a.py")
        head_a = _v2_worker_commit(wt_a, "a.py", ADD_ONE, "fix a.value")
        acc.record_turn("Felix finished; run ownership + vera", "check-ownership + vera")
        review("a", wt_a, ["a.py"], HIDDEN_PROBES[scenario])
        acc.record_turn("Land S1", "fast-forward integration/task")
        land_single("a", head_a)

    elif scenario == "S2":
        acc.record_turn("Plan & dispatch parallel a, b", "worktrees + ready")
        wt_a, wt_b = add_wt("a"), add_wt("b")
        plan_file.write_text("id: a\nwrite: a.py\n\nid: b\nwrite: b.py\n", encoding="utf-8")
        ev_file.write_text("", encoding="utf-8")
        if is_improved_v2:
            run_cmd([sys.executable, "-B", str(v2_gate), "preflight", "--base", base_sha,
                     "--stream", "a:%s:a.py" % wt_a, "--stream", "b:%s:b.py" % wt_b, "--plan", str(plan_file)])
        graph("ready")
        acc.add_simulated_worker_turn("a.value", "fixed a")
        acc.add_simulated_worker_turn("b.value", "fixed b")
        _v2_worker_commit(wt_a, "a.py", ADD_ONE, "fix a")
        _v2_worker_commit(wt_b, "b.py", "def value(n):\n    return n * 2\n", "fix b")
        acc.record_turn("Check ownership & dispatch Vera", "verify a, b")
        refs = {"a": review("a", wt_a, ["a.py"], "from a import value; assert value(4) == 5"),
                "b": review("b", wt_b, ["b.py"], "from b import value; assert value(-7) == -14")}
        acc.record_turn("Assemble integration & join", "merge + check-graph join")
        combine(refs)

    elif scenario == "S3":
        acc.record_turn("Plan & dispatch root api + independent", "plan + ready")
        wt_api, wt_ind = add_wt("api"), add_wt("independent")
        wt_con = add_wt("consumer")
        plan_file.write_text(
            "id: api\nwrite: a.py\nwrite: shared/types/error.py\n\n"
            "id: consumer\nwrite: b.py\nread: shared/types/**\nread_depends: api\n\n"
            "id: independent\nwrite: c.py\n",
            encoding="utf-8",
        )
        ev_file.write_text("", encoding="utf-8")
        graph("ready", "--stream", "api")
        graph("ready", "--stream", "independent")
        ha = _v2_worker_commit(wt_api, "a.py", API_PROVISIONAL, "api provisional")
        acc.add_simulated_worker_turn("api error provisional", "committed a.py")
        _v2_worker_commit(wt_ind, "c.py", "def value(n):\n    return n * 3\n", "ind value")
        acc.add_simulated_worker_turn("independent c.value", "committed c.py")
        api_paths = ["a.py", "shared/types/error.py"]
        refs = {
            "api": review("api", wt_api, api_paths, 'from a import error; assert error(8) == {"code": 8}'),
            "independent": review("independent", wt_ind, ["c.py"], "from c import value; assert value(-2) == -6"),
        }
        acc.record_turn("Review consumer against provisional API", "ready consumer + clean trial")
        graph("ready", "--stream", "consumer")
        hb = _v2_worker_commit(wt_con, "b.py", CONSUMER, "consumer render")
        acc.add_simulated_worker_turn("consumer render", "committed b.py")
        trial = wt_root / "trial"
        run_cmd(["git", "-C", str(repo), "worktree", "add", "--detach", str(trial), hb])
        run_cmd(["git", "-C", str(trial), "merge", "--no-ff", "-m", "trial provisional", ha])
        contract_check = "from a import error; from b import render; assert render(error(29)) == '29'"
        refs["consumer"] = review("consumer", wt_con, ["b.py"], contract_check,
                                  reviewed_dir=trial, upstream={"api": refs["api"]})
        graph("invalidate")
        acc.record_turn("Change API after the dependent review", "edit API + invalidate + recheck consumer")
        rec = [sys.executable, "-B", chk_rec, "--ledger", str(ledger)]
        run_cmd(rec + ["baseline", "api", "--failure", "contract_revision", "--evidence", "change error key"])
        run_cmd(rec + ["begin", "api", "--attempt", "1", "--kind", "edit", "--evidence", "change error key"])
        ha = _v2_worker_commit(wt_api, "shared/types/error.py", 'KEY = "errorCode"\n', "api errorCode")
        acc.add_simulated_worker_turn("api errorCode key change", "committed shared/types/error.py")
        refs["api"] = review("api", wt_api, api_paths, 'from a import error; assert error(8) == {"errorCode": 8}')
        run_cmd(rec + ["finish", "api", "--attempt", "1", "--result", "pass", "--evidence", "Vera PASS"])
        stale = graph("invalidate", check=False)
        assert stale.returncode == 1 and "stale" in (stale.stdout + stale.stderr), stale
        stale_ev += 1
        run_cmd(rec + ["baseline", "consumer", "--failure", "stale_read", "--evidence", "upstream changed read paths"])
        run_cmd(rec + ["begin", "consumer", "--attempt", "1", "--kind", "recheck", "--evidence", "trial current refs"])
        run_cmd(["git", "-C", str(trial), "reset", "--hard", hb])
        run_cmd(["git", "-C", str(trial), "merge", "--no-ff", "-m", "trial current API", ha])
        refs["consumer"] = review("consumer", wt_con, ["b.py"], contract_check,
                                  reviewed_dir=trial, upstream={"api": refs["api"]})
        run_cmd(rec + ["finish", "consumer", "--attempt", "1", "--result", "pass", "--evidence", "recheck PASS"])
        acc.record_turn("Invalidate and join S3", "combined check")
        combine(refs)

    elif scenario == "S4":
        acc.record_turn("Dispatch stream a (triggers ownership failure)", "worktree + felix")
        wt_a = add_wt("a")
        _put(wt_a, "stray.txt", "oops\n")
        _v2_worker_commit(wt_a, "a.py", "def value(n):\n    return n + 1\n", "a + stray")
        acc.add_simulated_worker_turn("a.value", "wrote stray.txt")
        r_bad = run_cmd(["bash", chk_own, "--base", base_sha, "--repo", str(wt_a), "--head", "HEAD", "--require-changes", "--", "a.py"], check=False)
        assert r_bad.returncode == 1
        own_viols += 1
        acc.record_turn("Ownership failed; baseline recovery & repair", "recovery baseline + begin")
        run_cmd([sys.executable, "-B", chk_rec, "--ledger", str(ledger), "baseline", "a",
                 "--failure", "ownership_violation", "--evidence", "stray.txt unowned"])
        run_cmd([sys.executable, "-B", chk_rec, "--ledger", str(ledger), "begin", "a",
                 "--attempt", "1", "--kind", "edit", "--evidence", "reset to clean a.py only"])
        run_cmd(["git", "reset", "--hard", base_sha], cwd=wt_a)
        ha = _v2_worker_commit(wt_a, "a.py", "def value(n):\n    return n + 1\n", "clean a.py")
        acc.add_simulated_worker_turn("repair a.py", "clean a.py")
        acc.record_turn("Verify repaired a & finish recovery", "check-ownership + vera + finish")
        review("a", wt_a, ["a.py"], HIDDEN_PROBES[scenario])
        run_cmd([sys.executable, "-B", chk_rec, "--ledger", str(ledger), "finish", "a",
                 "--attempt", "1", "--result", "pass", "--evidence", "clean PASS"])
        land_single("a", ha)

    elif scenario == "S5":
        acc.record_turn("Dispatch stream a -> pass Vera -> interrupted/mutated", "felix + vera")
        wt_a = add_wt("a")
        ha1 = _v2_worker_commit(wt_a, "a.py", ADD_ONE, "good a")
        old_ref = review("a", wt_a, ["a.py"], HIDDEN_PROBES[scenario])
        acc.add_simulated_worker_turn("a.value", "good a")
        # Simulate out-of-band mutation during interruption before landing.
        ha_mut = _v2_worker_commit(wt_a, "a.py", "def value(n):\n    return -999\n", "mutated a")
        acc.record_turn("Resume & detect stale verdict ref -> reopen recovery -> repair", "reconcile + reopen")
        assert ha_mut != ha1 and observe_ref(wt_a) != old_ref
        stale_ev += 1
        run_cmd([sys.executable, "-B", chk_rec, "--ledger", str(ledger), "baseline", "a",
                 "--failure", "stale_checkout", "--evidence", "head moved %s -> %s" % (ha1[:8], ha_mut[:8])])
        run_cmd([sys.executable, "-B", chk_rec, "--ledger", str(ledger), "begin", "a",
                 "--attempt", "1", "--kind", "edit", "--evidence", "repair after resume"])
        ha2 = _v2_worker_commit(wt_a, "a.py", "def value(n):\n    return n + 1\n", "repaired a")
        acc.add_simulated_worker_turn("repair a.py", "PASS")
        acc.record_turn("Re-verify current REF & land", "check-ownership + vera + finish + land")
        review("a", wt_a, ["a.py"], HIDDEN_PROBES[scenario])
        run_cmd([sys.executable, "-B", chk_rec, "--ledger", str(ledger), "finish", "a",
                 "--attempt", "1", "--result", "pass", "--evidence", "re-verified PASS"])
        land_single("a", ha2)

    elif scenario == "S6":
        acc.record_turn("Plan & dispatch api + consumer (isolated PASS, join FAIL)", "ready + isolated")
        wt_api, wt_con = add_wt("api"), add_wt("consumer")
        plan_file.write_text("id: api\nwrite: a.py\n\nid: consumer\nwrite: b.py\n", encoding="utf-8")
        ev_file.write_text("", encoding="utf-8")
        if is_improved_v2:
            run_cmd([sys.executable, "-B", str(v2_gate), "preflight", "--base", base_sha, "--plan", str(plan_file),
                     "--stream", "api:%s:a.py" % wt_api, "--stream", "consumer:%s:b.py" % wt_con])
        graph("ready")
        _v2_worker_commit(wt_api, "a.py", API_DECIMAL, "api decimal")
        acc.add_simulated_worker_turn("api encode decimal", "committed a.py")
        _v2_worker_commit(wt_con, "b.py", DECODE, "consumer #decimal")
        acc.add_simulated_worker_turn("consumer decode #decimal", "committed b.py")
        refs = {"api": review("api", wt_api, ["a.py"], "from a import encode; assert encode(12) == '12'"),
                "consumer": review("consumer", wt_con, ["b.py"], "from b import decode; assert decode('#12') == 12")}
        acc.record_turn("Combined check exposes wire mismatch", "join FAIL + route repair to API")
        combine(refs, expected_pass=False)
        rec = [sys.executable, "-B", chk_rec, "--ledger", str(ledger)]
        run_cmd(rec + ["baseline", "integration", "--failure", "wire_mismatch", "--evidence", "combined check failed"])
        run_cmd(rec + ["baseline", "api", "--failure", "wire_mismatch", "--evidence", "API missing required prefix"])
        run_cmd(rec + ["begin", "api", "--attempt", "1", "--kind", "edit", "--evidence", "emit # prefix"])
        _v2_worker_commit(wt_api, "a.py", API_PREFIXED, "api #decimal")
        acc.add_simulated_worker_turn("api encode #decimal repair", "committed a.py")
        refs["api"] = review("api", wt_api, ["a.py"], "from a import encode; assert encode(12) == '#12'")
        run_cmd(rec + ["finish", "api", "--attempt", "1", "--result", "pass", "--evidence", "Vera PASS"])
        acc.record_turn("Retry the combined check", "invalidate + join")
        run_cmd(rec + ["begin", "integration", "--attempt", "1", "--kind", "recheck", "--evidence", "recheck roundtrip"])
        combine(refs)
        run_cmd(rec + ["finish", "integration", "--attempt", "1", "--result", "pass", "--evidence", "combined PASS"])

    latency = (time.monotonic_ns() - t0_ns) / 1e9
    accepted = _probe_hidden(repo, int_branch, scenario)
    metrics = acc.summary()
    metrics.update({
        "arm": arm_name,
        "arm_status": "ready",
        "scenario": scenario,
        "mode": "offline",
        "token_source": "offline_protocol_replay",
        "single_stream_landing": ("canonical_v2_gate" if canonical_landing else "historical_replay")
                                 if scenario in ("S1", "S4", "S5") else None,
        "rule_bytes": rule_bytes,
        "accepted": 1.0 if accepted else 0.0,
        "wall_latency_seconds": round(latency, 4),
        "redundant_dispatches": redundant,
        "ownership_violations": own_viols,
        "stale_evidence": stale_ev,
        "unsupported_completion_claims": 0 if accepted else 1,
    })
    return metrics


def _fake_felix_brief(files_dict, commit_msg, fail_cmd=""):
    lines = []
    if fail_cmd:
        lines.append(fail_cmd)
    for rel, content in files_dict.items():
        # Write file safely via python3 -c inside sandbox.
        payload = json.dumps(content)
        lines.append("@fake sh python3 -c %s" % json.dumps(
            "import pathlib; p=pathlib.Path(%r); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(%s)"
            % (rel, payload)
        ))
    lines.append("@fake sh git add -A")
    lines.append("@fake sh git -c user.name=felix -c user.email=felix@local.invalid commit -qm %s" % json.dumps(commit_msg))
    lines.append("@fake usage 180 42")
    lines.append("@fake result committed " + commit_msg)
    return "\n".join(lines)


ADD_ONE = "def value(n):\n    return n + 1\n"
API_PROVISIONAL = "from shared.types.error import KEY\n\ndef error(n):\n    return {KEY: n}  # provisional contract\n"
CONSUMER = "from shared.types.error import KEY\n\ndef render(error):\n    return str(error[KEY])\n"
API_DECIMAL = "def encode(n):\n    return str(n)\n"
API_PREFIXED = "def encode(n):\n    return '#' + str(n)\n"
DECODE = "def decode(s):\n    assert s.startswith('#')\n    return int(s[1:])\n"


def run_v3_arm(arm_dir, scenario, work_root, profile=None):
    """Execute Improved V3 using real quintet-rt task CLI + real FakeAdapter in bwrap + real Git/gates."""
    arm_path = Path(arm_dir)
    repo = Path(work_root) / "repo"
    home = Path(work_root) / "home"
    wt_root = Path(work_root) / "wts"
    wt_root.mkdir(parents=True, exist_ok=True)

    setup_scenario_repo(repo, scenario)
    rule_bytes, launcher, env = install_arm(arm_path, repo, home, with_runtime=True)
    if launcher is None:
        raise RuntimeError("V3 installer did not install the runtime")
    base_sha = _commit(repo, "Install Quintet V3 rules")

    rt_env = dict(env)
    rt_env.update({
        "QUINTET_RT_TESTING": "1",
        "QUINTET_RT_FAKE_ADAPTER": "1",
        "QUINTET_RT_GRACE": "0.5",
        "TMPDIR": tempfile.gettempdir(),
    })

    acc = ReplayAccounting(rule_bytes)
    if profile:
        profile.start()
    t0_ns = time.monotonic_ns()
    redundant = 0
    stale_ev = 0
    own_viols = 0
    seen_sessions = set()

    def run_cmd(argv, cwd=repo, env=None, check=True):
        r = _run(argv, cwd, env=env, check=check)
        acc.record_tool(r.stdout + r.stderr)
        return r

    def rt(*args, check=True):
        return run_cmd([launcher, "--project", str(repo), "--quintet-root", str(arm_path), *args], env=rt_env, check=check)

    def collect_sessions_usage(task_payload):
        state_root = Path(rt_env["QUINTET_STATE_DIR"])
        for sdata in (task_payload.get("streams") or {}).values():
            for sid in sdata.get("sessions") or ():
                if sid in seen_sessions:
                    continue
                seen_sessions.add(sid)
                ev_p = state_root / "sessions" / sid / "events.jsonl"
                if ev_p.is_file():
                    evs = [json.loads(ln) for ln in ev_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    acc.add_worker_usage([e for e in evs if e.get("type") == "usage"])

    def stream(sid, files, brief=None, **spec):
        return dict(spec, id=sid, write=list(files), route_vera="native",
                    brief=brief or _fake_felix_brief(files, "update " + sid))

    def run_check(cwd, command, expected_pass):
        r = run_cmd([sys.executable, "-B", "-c", command], cwd=cwd, check=False)
        passed = r.returncode == 0
        if passed != expected_pass:
            raise RuntimeError("unexpected fixture check result: %s\n%s" % (command, r.stderr))
        return "PASS" if passed else "FAIL"

    def submit(streams):
        spec_path = Path(work_root) / "spec.json"
        spec_path.write_text(json.dumps({
            "repo": str(repo), "base": "main@" + base_sha, "worktree_root": str(wt_root),
            "integration_branch": "integration/task", "streams": streams,
        }), encoding="utf-8")
        return json.loads(rt("task", "submit", "--spec", str(spec_path)).stdout)["task_id"]

    def advance(tid, *flags, check=True):
        res = json.loads(rt("task", "run", tid, "--timeout", "60", *flags, check=check).stdout)
        collect_sessions_usage(res)
        return res

    def review(tid, res, checks):
        for handoff in res["native_ready"]:
            sid = handoff["stream"]
            command = checks[sid]
            verdict = run_check(handoff["worktree"], command, expected_pass=True)
            bindings = ",".join("%s=%s" % pair for pair in sorted(handoff["verified_against"].items())) or "none"
            text = "STREAM %s; VERDICT %s; REF %s; BASE %s; VERIFIED_AGAINST %s" % (
                sid, verdict, handoff["ref"], handoff["base"], bindings,
            )
            acc.add_simulated_worker_turn(command, text)
            path = Path(work_root) / ("vera-%s.txt" % sid)
            path.write_text(text + "\n", encoding="utf-8")
            res = json.loads(rt("task", "attach", tid, sid, "--stage", "vera", "--verdict-file", str(path)).stdout)
        return res

    def retry(tid, sid, evidence, files):
        path = Path(work_root) / "repair.txt"
        path.write_text(_fake_felix_brief(files, evidence), encoding="utf-8")
        rt("task", "retry", tid, sid, "--evidence", evidence, "--brief", str(path))

    def land(tid, expected_pass=True, prepared=None):
        res = json.loads(rt("task", "land", tid).stdout) if prepared is None else prepared
        if res["mode"] == "dag":
            assert res["status"] == "awaiting_combined"
            integration = res["integration"]
            command = HIDDEN_PROBES[scenario]
            verdict = run_check(integration["worktree"], command, expected_pass)
            bindings = ",".join("%s=%s" % pair for pair in sorted(integration["input_refs"].items()))
            text = "JOIN; VERDICT %s; INTEGRATION_REF %s; BASE %s; INPUT_REFS %s" % (
                verdict, integration["ref"], base_sha, bindings,
            )
            acc.add_simulated_worker_turn(command, text)
            path = Path(work_root) / "combined.txt"
            path.write_text(text + "\n", encoding="utf-8")
            result = rt("task", "land", tid, "--combined-verdict-file", str(path), check=expected_pass)
            assert result.returncode == (0 if expected_pass else 1), result.stdout
            res = json.loads(result.stdout)
        if expected_pass:
            assert res["status"] == "landed", res
        return res

    acc.record_turn("Submit scenario %s" % scenario, "task submit + task run")
    if scenario == "S1":
        tid = submit([stream("a", {"a.py": ADD_ONE})])
        review(tid, advance(tid), {"a": HIDDEN_PROBES[scenario]})
        land(tid)
    elif scenario == "S2":
        tid = submit([stream("a", {"a.py": ADD_ONE}), stream("b", {"b.py": "def value(n):\n    return n * 2\n"})])
        review(tid, advance(tid), {"a": "from a import value; assert value(4) == 5",
                                   "b": "from b import value; assert value(-7) == -14"})
        land(tid)
    elif scenario == "S3":
        tid = submit([
            stream("api", {"a.py": API_PROVISIONAL, "shared/types/error.py": 'KEY = "code"\n'}),
            stream("consumer", {"b.py": CONSUMER}, read=["shared/types/**"], read_depends=["api"]),
            stream("independent", {"c.py": "def value(n):\n    return n * 3\n"}),
        ])
        review(tid, advance(tid), {"api": 'from a import error; assert error(8) == {"code": 8}',
                                   "independent": "from c import value; assert value(-2) == -6"})
        verify_consumer = "from a import error; from b import render; assert render(error(29)) == '29'"
        review(tid, advance(tid), {"consumer": verify_consumer})
        acc.record_turn("Change API after the dependent review", "task retry + dependent clean trial")
        retry(tid, "api", "change error key", {"shared/types/error.py": 'KEY = "errorCode"\n'})
        res = advance(tid)
        assert res["streams"]["consumer"]["state"] == "stale", res
        stale_ev += 1
        review(tid, res, {"api": 'from a import error; assert error(8) == {"errorCode": 8}'})
        review(tid, advance(tid), {"consumer": verify_consumer})
        land(tid)

    elif scenario == "S4":
        bad_brief = _fake_felix_brief({"a.py": ADD_ONE, "stray.txt": "oops\n"}, "bad stray")
        tid = submit([stream("a", {"a.py": ADD_ONE}, brief=bad_brief)])
        res = advance(tid, "--no-auto-retry", check=False)
        assert res["streams"]["a"]["state"] == "ownership_failed", res
        assert res["recovery"]["initialized"] is True
        own_viols += 1
        acc.record_turn("Repair ownership failure", "task retry")
        run_cmd(["git", "reset", "--hard", base_sha], cwd=res["streams"]["a"]["worktree"])
        retry(tid, "a", "replay owned patch", {"a.py": ADD_ONE})
        review(tid, advance(tid), {"a": HIDDEN_PROBES[scenario]})
        land(tid)

    elif scenario == "S5":
        tid = submit([stream("a", {"a.py": ADD_ONE})])
        verified = review(tid, advance(tid), {"a": HIDDEN_PROBES[scenario]})
        _v2_worker_commit(verified["streams"]["a"]["worktree"], "a.py", "def value(n):\n    return -999\n", "mutated before resume")
        res = json.loads(rt("task", "resume", tid, check=False).stdout)
        assert res["streams"]["a"]["state"] == "stale", res
        stale_ev += 1
        acc.record_turn("Resume after interruption", "detect stale REF and retry")
        retry(tid, "a", "repair mutated checkout", {"a.py": ADD_ONE})
        review(tid, advance(tid), {"a": HIDDEN_PROBES[scenario]})
        land(tid)

    elif scenario == "S6":
        tid = submit([stream("api", {"a.py": API_DECIMAL}), stream("consumer", {"b.py": DECODE})])
        review(tid, advance(tid), {"api": "from a import encode; assert encode(12) == '12'",
                                   "consumer": "from b import decode; assert decode('#12') == 12"})
        fail = land(tid, expected_pass=False)
        assert fail["status"] == "failed", fail
        failed_integration = fail.get("integration")
        if failed_integration is None:
            assert fail.get("error") == "combined verdict FAIL", fail
        else:
            assert failed_integration["status"] == "FAIL" and failed_integration["last_error"] == "combined verdict FAIL", fail
            scope = fail["recovery"]["scopes"]["integration"]
            assert scope["state"] == "ready" and scope["used"] == 0, scope
        acc.record_turn("Route combined failure to API owner", "task retry + land + combined recheck")
        retry(tid, "api", "add prefix required by consumer", {"a.py": API_PREFIXED})
        verified = review(tid, advance(tid), {"api": "from a import encode; assert encode(12) == '#12'"})
        prepared = None
        if failed_integration is not None:
            prepared = json.loads(rt("task", "retry", tid, "integration", "--evidence", "API prefix repaired and reviewed").stdout)
            scope = prepared["recovery"]["scopes"]["integration"]
            assert (scope["state"], scope["used"], scope["pending_attempt"]) == ("in_flight", 1, 1), scope
        landed = land(tid, prepared=prepared)
        integration = landed["integration"]
        assert integration["status"] == integration["verdict"]["status"] == "PASS", integration
        assert integration["input_refs"] == {sid: stream["ref"] for sid, stream in verified["streams"].items()}, integration
        scope = landed["recovery"]["scopes"]["integration"]
        assert (scope["state"], scope["used"], scope["pending_attempt"]) == ("complete", 1, None), scope

    latency = (time.monotonic_ns() - t0_ns) / 1e9
    accepted = _probe_hidden(repo, "integration/task", scenario)
    if profile:
        profile.expected_sessions = len(seen_sessions)
        profile.expected_databases.add("task.sqlite3")
        if scenario in ("S3", "S4", "S5", "S6"):
            profile.expected_databases.add("recovery.sqlite3")
    metrics = acc.summary()
    metrics.update({
        "arm": "v3",
        "arm_status": "ready",
        "single_stream_landing": "v3_task" if scenario in ("S1", "S4", "S5") else None,
        "scenario": scenario,
        "mode": "offline",
        "token_source": "offline_protocol_replay+fake_adapter_events",
        "rule_bytes": rule_bytes,
        "accepted": 1.0 if accepted else 0.0,
        "wall_latency_seconds": round(latency, 4),
        "redundant_dispatches": redundant,
        "ownership_violations": own_viols,
        "stale_evidence": stale_ev,
        "unsupported_completion_claims": 0 if accepted else 1,
    })
    return metrics


def summarize_arms(trials):
    arms = {}
    for t in trials:
        arms.setdefault(t["arm"], []).append(t)
    out = {}
    numeric_keys = (
        "accepted", "coordination_turns", "input_tokens", "output_tokens",
        "cache_tokens", "billed_cost_usd", "replay_input_tokens", "replay_output_tokens", "replay_cache_tokens",
        "replay_estimated_cost_usd", "wall_latency_seconds", "tool_calls",
        "redundant_dispatches", "ownership_violations", "stale_evidence",
        "unsupported_completion_claims", "rule_bytes",
    )
    for arm, rows in arms.items():
        summary = {"trials": len(rows), "arm_status": rows[0].get("arm_status", "ready")}
        for k in numeric_keys:
            vals = [float(r[k]) for r in rows if r.get(k) is not None]
            summary[k] = round(statistics.mean(vals), 4) if vals else None
            summary[k + "_median"] = round(statistics.median(vals), 4) if vals else None
        out[arm] = summary
    return out


def render_markdown(doc):
    arms = list(doc["summary"].keys())
    landing = {}
    for trial in doc["trials"]:
        if trial["single_stream_landing"]:
            landing.setdefault(trial["arm"], set()).add(trial["single_stream_landing"])
    lines = [
        "# Quintet %s" % ("V3 Smoke Replay" if doc["scope"] == "v3_smoke" else "Three-Arm Offline Evaluation"),
        "",
        "Scenarios `%s`, %d repeat(s), run `%s`." % (", ".join(doc["scenarios"]), doc["repeats"], doc["date"]),
        "",
        doc["note"],
        "",
        *["- `%s` at `%s`%s" % (name, source["head"], " (working tree edits included)" if source["dirty"] else "")
          for name, source in doc["sources"].items()],
        *["- `%s` single-stream landing `%s`" % (arm, ", ".join(sorted(modes))) for arm, modes in landing.items()],
        "",
        "| Metric | " + " | ".join(arms) + " |",
        "| --- | " + " | ".join(["---"] * len(arms)) + " |",
    ]
    rows = [
        ("Arm status", "arm_status", "%s"),
        ("Rule bytes (CLAUDE.md)", "rule_bytes", "%.0f"),
        ("Accepted completion rate", "accepted", "%.2f"),
        ("Scripted coordination turns (mean)", "coordination_turns", "%.2f"),
        ("Replay input tokens (mean)", "replay_input_tokens", "%.0f"),
        ("Replay output tokens (mean)", "replay_output_tokens", "%.0f"),
        ("Replay cache tokens (mean)", "replay_cache_tokens", "%.0f"),
        ("Replay estimated cost USD (mean)", "replay_estimated_cost_usd", "%.5f"),
        ("Provider billed cost USD", "billed_cost_usd", "%.5f"),
        ("Wall-clock latency s (mean)", "wall_latency_seconds", "%.3f"),
        ("Wall-clock latency s (median)", "wall_latency_seconds_median", "%.3f"),
        ("Scripted coordinator-facing tool calls (mean)", "tool_calls", "%.2f"),
        ("Redundant dispatches (mean)", "redundant_dispatches", "%.2f"),
        ("Ownership violations (mean)", "ownership_violations", "%.2f"),
        ("Stale evidence (mean)", "stale_evidence", "%.2f"),
        ("Unsupported claims (mean)", "unsupported_completion_claims", "%.2f"),
    ]
    for label, key, fmt in rows:
        cells = []
        for a in arms:
            val = doc["summary"][a].get(key)
            cells.append("n/a" if val is None else (fmt % val if not isinstance(val, str) else val))
        lines.append("| %s | %s |" % (label, " | ".join(cells)))
    if doc.get("profile"):
        lines += ["", "## Observed operations by trial", "", doc["profile"], "",
                  "| Arm | Scenario | Repeat | Plain s | Traced s | Δ s | Driver launches | Host Python launches | Supervisor launches | Fake launches | Git invocations (sandbox) | SQLite begin/commit/rollback | Wait calls (s) | Broadcast calls (s) | Frames received |",
                  "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]

        def with_detail(count, detail):
            return "%s (%.6f)" % (count, detail) if detail is not None else count

        for trial in doc["trials"]:
            profile = trial["observed_operations"]
            spawns, git, db, notify = (profile[k] for k in ("python_subprocess_launches", "git", "sqlite", "notifications"))
            sqlite = "/".join(str(db[k]) for k in ("begins", "commits", "rollbacks")) if db["begins"] is not None else None
            git_count = git["invocations"]
            if git["sandbox_invocations"] is not None:
                git_count = "%s (%s)" % (git_count, git["sandbox_invocations"])
            cells = [trial["arm"], trial["scenario"], trial["repeat"], trial["wall_latency_seconds"],
                     profile["traced_latency_seconds"], profile["tracer_delta_seconds"], spawns["driver"],
                     spawns["host_python"], spawns["runtime_supervisor"], spawns["sandbox_fake"], git_count, sqlite,
                     with_detail(notify["wait_calls"], notify["wait_elapsed_seconds"]),
                     with_detail(notify["broadcast_calls"], notify["broadcast_elapsed_seconds"]), notify["received_frames"]]
            lines.append("| " + " | ".join("n/a" if c is None else str(c) for c in cells) + " |")
        for trial in doc["trials"]:
            notes = trial["observed_operations"]["notes"]
            if notes:
                lines.append("\n- %s %s repeat %s: %s" % (trial["arm"], trial["scenario"], trial["repeat"], ", ".join(notes)))
    return "\n".join(lines) + "\n"


def live_plan(args):
    blocks = list(matched_trials.matched_blocks(args.scenarios, args.repeats, ["v2_orig", "v2_low", "v3"], args.seed))
    return {
        "mode": "live-plan",
        "status": "NOT RUN",
        "design": "matched three-arm blocks by scenario and repeat, randomized arm order within each block",
        "seed": args.seed,
        "controls": {
            "harness": matched_trials.HARNESS, "model": matched_trials.MODEL,
            "role_models": dict.fromkeys(matched_trials.ROLES, matched_trials.MODEL),
            "model_identity": "UNVERIFIED", "provider_billing": "UNVERIFIED", "readiness": "NOT RUN",
            "timeout_seconds_per_trial": args.timeout, "web": False, "fresh_repository_and_home_per_arm": True,
            "max_paid_spend_usd": 0,
        },
        "scenarios": list(args.scenarios),
        "case_briefs": {s: matched_trials.SCENARIO_BRIEFS[s] for s in args.scenarios},
        "provider_telemetry": matched_trials.telemetry_schema(),
        "repeats_per_scenario": args.repeats,
        "total_trials": len(blocks) * 3,
        "arms": {"v2_orig": args.v2_orig, "v2_low": args.v2_low, "v3": args.v3},
        "blocks": blocks,
    }


def source_tree(binding, arm, smoke=False):
    if smoke:
        path, revision = Path(binding or V3_ROOT).resolve(), "HEAD"
    else:
        if not binding or "@" not in binding:
            raise ValueError("%s requires a clean checkout specified as PATH@COMMIT" % arm)
        raw_path, revision = binding.rsplit("@", 1)
        if not raw_path or not 7 <= len(revision) <= 64 or any(c not in "0123456789abcdef" for c in revision.lower()):
            raise ValueError("%s requires a hexadecimal commit in PATH@COMMIT" % arm)
        path = Path(raw_path).resolve()
    if not (path / "install.sh").is_file() or path != Path(_git(path, "rev-parse", "--show-toplevel").stdout.strip()):
        raise ValueError("%s must point to a Quintet checkout root: %s" % (arm, path))
    head = _git(path, "rev-parse", "--verify", "HEAD").stdout.strip()
    rev = _git(path, "rev-parse", "--verify", revision + "^{commit}").stdout.strip()
    dirty = bool(_git(path, "status", "--porcelain", "--untracked-files=all").stdout.strip())
    verification = path / "skills" / "verification" / "scripts"
    required = [verification / name for name in ("check-graph.sh", "check-ownership.sh", "check-readonly.sh", "check-recovery.py")]
    if arm == "v2_orig" and not head.startswith(ORIGINAL_V2):
        raise ValueError("original V2 must be at %s" % ORIGINAL_V2)
    if arm == "v2_low":
        required.append(verification / "v2-gate.py")
    if arm == "v3":
        required.append(path / "runtime" / "quintet_rt" / "dag.py")
    if any(not p.is_file() for p in required):
        raise ValueError("%s checkout lacks required scripts: %s" % (arm, path))
    if head != rev or (not smoke and dirty):
        raise ValueError("%s must be checked out at %s with a clean worktree: %s" % (arm, revision, path))
    return {"path": str(path), "head": head, "dirty": dirty}


def profile_trial(runner, arm_args, work_dir):
    with replay_profile.TrialProfile() as profile:
        row = runner(*arm_args, work_dir / "traced", profile=profile)
    return profile.result(), row


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="run deterministic offline protocol-replay suite")
    mode.add_argument("--live-plan", action="store_true", help="emit paired randomized block live trial plan")
    mode.add_argument("--live", action="store_true", help="show prerequisites for externally run provider trials")
    mode.add_argument("--prepare-live", action="store_true", help="create matched fixtures and command recipes without provider calls")
    mode.add_argument("--judge-live", type=Path, metavar="TRIAL_DIR", help="check local trial artifacts")
    mode.add_argument("--pi-usage", type=Path, metavar="JSONL", help="read provider telemetry from one saved Pi invocation")
    mode.add_argument("--smoke-v3", action="store_true", help="run V3 fixtures only, including working tree edits")
    ap.add_argument("--original-v2", "--v2-orig", dest="v2_orig", metavar="PATH@COMMIT")
    ap.add_argument("--improved-v2", "--v2-low", dest="v2_low", metavar="PATH@COMMIT")
    ap.add_argument("--v3", metavar="PATH@COMMIT", help="V3 checkout path only when using --smoke-v3")
    ap.add_argument("--profile", action="store_true", help="pair each offline trial with an instrumented replay")
    ap.add_argument("--scenarios", nargs="+", default=list(SCENARIOS), choices=list(SCENARIOS))
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--seed", type=int, default=42, help="matched live plan arm-order seed")
    ap.add_argument("--model", choices=[matched_trials.MODEL], default=matched_trials.MODEL,
                    help="fixed Pi model for matched trials")
    ap.add_argument("--timeout", type=int, default=600, help="wall limit per matched trial, including resumes")
    args = ap.parse_args(argv)
    if args.repeats < 1:
        ap.error("--repeats must be positive")
    if args.profile and (args.live or args.live_plan or args.prepare_live or args.judge_live or args.pi_usage):
        ap.error("--profile requires an offline replay")
    if args.timeout < 1:
        ap.error("--timeout must be positive")
    if args.prepare_live and not args.out:
        ap.error("--prepare-live requires --out")
    if (args.live_plan or args.prepare_live) and len(set(args.scenarios)) != len(args.scenarios):
        ap.error("matched trial scenarios must be distinct")

    if args.pi_usage or args.judge_live:
        try:
            if args.pi_usage:
                result = matched_trials.pi_usage(args.pi_usage)
            else:
                result = matched_trials.score(args.judge_live, _judge_git, _judge_run, _probe_live)
        except (OSError, ValueError, RuntimeError) as exc:
            ap.error(str(exc))
        print(json.dumps(result, indent=2, sort_keys=True))
        if args.judge_live:
            return int(not result["artifact_checks_pass"])
        return int(result["model_identity"] == "MISMATCH")
    if args.live_plan:
        plan = live_plan(args)
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0

    if args.live:
        print(json.dumps({
            "suite": "compare_v2_v3", "status": "NOT RUN",
            "reason": "Provider calls require an external operator. Use --live-plan or --prepare-live for the local workflow.",
            "harness": matched_trials.HARNESS, "model": matched_trials.MODEL,
            "model_identity": "UNVERIFIED", "provider_billing": "UNVERIFIED",
            "prerequisites": ["three pinned sources", "explicit authorization to check readiness and run the free trial",
                              "verified Pi group/free resolution and zero billing for every role", "provider usage capture"],
        }, sort_keys=True))
        return 0

    if args.smoke_v3 and (args.v2_orig or args.v2_low):
        ap.error("--smoke-v3 accepts only a V3 source")
    bindings = {"v3": args.v3} if args.smoke_v3 else {"v2_orig": args.v2_orig, "v2_low": args.v2_low, "v3": args.v3}
    try:
        sources = {arm: source_tree(binding, arm, smoke=args.smoke_v3) for arm, binding in bindings.items()}
    except (ValueError, RuntimeError) as exc:
        ap.error(str(exc))
    if len({source["head"] for source in sources.values()}) != len(sources):
        ap.error("each comparison arm needs a distinct commit")
    if args.prepare_live:
        out = args.out.resolve()
        for path in (V3_ROOT, *(Path(source["path"]) for source in sources.values())):
            if out == path or path in out.parents:
                ap.error("--prepare-live output must be outside all checkouts")
        try:
            manifest = matched_trials.prepare(live_plan(args), sources, out, setup_scenario_repo)
        except (OSError, ValueError, RuntimeError) as exc:
            ap.error(str(exc))
        print(json.dumps(manifest, indent=2, sort_keys=True))
        return 0
    trials = []

    with tempfile.TemporaryDirectory(prefix="qbench-") as tmp:
        for block in matched_trials.matched_blocks(args.scenarios, args.repeats, list(sources), args.seed):
            rep = block["repeat"] - 1
            s = block["scenario"]
            for arm_name in block["arm_order"]:
                source = sources[arm_name]
                arm_dir = source["path"]
                wdir = Path(tmp) / ("r%d-%s-%s" % (rep, s, arm_name))
                runner = run_v3_arm if arm_name == "v3" else run_v2_arm
                arm_args = (arm_dir, s) if arm_name == "v3" else (arm_name, arm_dir, s)
                if args.profile and rep % 2:
                    profile, traced = profile_trial(runner, arm_args, wdir)
                row = runner(*arm_args, wdir / "plain" if args.profile else wdir)
                if args.profile:
                    if rep % 2 == 0:
                        profile, traced = profile_trial(runner, arm_args, wdir)
                    profile["traced_latency_seconds"] = traced["wall_latency_seconds"]
                    profile["tracer_delta_seconds"] = round(traced["wall_latency_seconds"] - row["wall_latency_seconds"], 4)
                    profile["traced_first"] = bool(rep % 2)
                    for k in ("accepted", "coordination_turns", "tool_calls", "ownership_violations", "stale_evidence"):
                        if row[k] != traced[k]:
                            profile["status"] = "incomplete"
                            profile["notes"].append("instrumented replay changed %s" % k)
                    row["observed_operations"] = profile
                row["repeat"] = block["repeat"]
                trials.append(row)

    if not args.smoke_v3:
        for arm, binding in bindings.items():
            if source_tree(binding, arm) != sources[arm]:
                raise RuntimeError("comparison source changed during replay: %s" % arm)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    summary = summarize_arms(trials)
    doc = {
        "suite": "compare_v2_v3",
        "mode": "offline",
        "date": stamp,
        "scenarios": list(args.scenarios),
        "repeats": args.repeats,
        "scope": "v3_smoke" if args.smoke_v3 else "three_arm_comparison",
        "sources": sources,
        "note": "Local replay with real Git and gates, scripted coordination and worker fixtures. Tool calls count replayed "
                "coordinator-facing commands and checks. A V2 gate or V3 runtime call can run multiple subprocesses. "
                "Replay token counts and estimated costs use rule bytes, payloads and synthetic usage events. "
                "Provider tokens and billing are unavailable.",
        "summary": summary,
        "trials": trials,
    }
    if args.profile:
        doc["profile"] = ("Observer counts from a separate replay per trial. Python launches and Git events may overlap. "
                          "Per-trial traced and plain durations include the same scenario steps. "
                          "Their difference includes probe overhead and local timing variation.")
    out = args.out or HERE / "results"
    out.mkdir(parents=True, exist_ok=True)
    base = out / ("compare-%s-%s" % ("profile" if args.profile else "offline", stamp))
    (base.with_suffix(".json")).write_text(json.dumps(doc, indent=2, sort_keys=True), encoding="utf-8")
    md = render_markdown(doc)
    (base.with_suffix(".md")).write_text(md, encoding="utf-8")
    if args.json:
        print(json.dumps(doc, indent=2, sort_keys=True))
    else:
        print(md)
        print("wrote %s.{json,md}" % base)
    all_ok = all(r["accepted"] == 1.0 and (not args.profile or r["observed_operations"]["status"] == "observed")
                 for r in trials)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
