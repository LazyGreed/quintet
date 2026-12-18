#!/usr/bin/env python3
"""Workflow v4 Colored Workflow Net (CWF-net) orchestration driver (ADR 0010).

Pure Python 3 stdlib only. Integrates `v4-net.py` (compiler + polynomial
soundness verifier + early-cutoff evaluator) and `v4-ledger.py` (event-sourced
flock-locked marking ledger + crash replay) with zero duplicated net/ledger logic.
"""

from __future__ import annotations

import argparse
from collections import Counter, deque
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
NET_FILENAME = "net.json"
LEDGER_NET_FILENAME = "ledger-net.json"


def _load_sibling(module_name: str, filename: str) -> Any:
    path = _SCRIPTS_DIR / filename
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load sibling module: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


v4_net = _load_sibling("v4_net", "v4-net.py")
v4_ledger = _load_sibling("v4_ledger", "v4-ledger.py")


class DriverError(Exception):
    """Domain error raised on fail-closed driver validation or transition failures."""

    def __init__(self, message: str, code: int = 1, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.payload = payload


def _atomic_write_json_0600(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, sort_keys=True, indent=2, ensure_ascii=True) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.tmp-",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(serialized)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _load_net(state_dir: Path) -> dict[str, Any]:
    net_path = state_dir / NET_FILENAME
    if not net_path.is_file():
        raise DriverError(f"compiled net not found: {net_path}; run init first", code=1)
    try:
        data = json.loads(net_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DriverError(f"failed to read compiled net {net_path}: {exc}", code=1) from exc
    if not isinstance(data, dict) or not isinstance(data.get("streams"), dict):
        raise DriverError(f"malformed compiled net: {net_path}", code=1)
    return data


def _build_ledger_net_spec(net: dict[str, Any]) -> dict[str, Any]:
    """Translate `v4-net.py` compiled net JSON into `v4-ledger.py` flat-token spec."""
    initial_marking = net["initial_marking"]
    tokens: list[str] = []
    unlimited_places: list[str] = []

    for sid in initial_marking.get("P_pending", []):
        tokens.append(f"P_pending:{sid}")

    for lock in initial_marking.get("P_lock", []):
        proj, path = lock[0], lock[1]
        tokens.append(f"P_lock:{proj}:{path}")

    for pool, cap in (initial_marking.get("P_permit") or {}).items():
        tok = f"P_permit:{pool}"
        if cap == "infinity" or cap == 0:
            unlimited_places.append(tok)
        elif isinstance(cap, int) and cap > 0:
            tokens.extend([tok] * cap)

    streams_meta: dict[str, dict[str, Any]] = {}
    for sid, stream in net["streams"].items():
        streams_meta[sid] = {
            "attempt": 0,
            "repeat_count": 0,
            "pid": None,
            "digests": {},
            "verdict": None,
            "error_hash": None,
            "landed_sha": None,
            "base_sha": stream.get("base") or None,
        }

    return {
        "version": "v4-ledger",
        "tokens": sorted(tokens),
        "unlimited_places": sorted(set(unlimited_places)),
        "streams": streams_meta,
    }


def _stream_lock_tokens(stream: dict[str, Any]) -> list[str]:
    return [f"P_lock:{proj}:{path}" for proj, path in stream.get("locks", [])]


def _stream_permit_tokens(stream: dict[str, Any], limits: dict[str, Any]) -> list[str]:
    finite = v4_net._stream_finite_permit_tokens(stream, limits)
    tokens: list[str] = []
    for pool in sorted(finite):
        count = int(finite[pool])
        if count > 0:
            tokens.extend([f"P_permit:{pool}"] * count)
    return tokens


def _dependency_maps(net: dict[str, Any]) -> tuple[dict[str, list[str]], dict[str, list[str]], list[str]]:
    """Return `(adj, parents, topo_order)` using `v4-net.py`'s graph resolver."""
    streams = net["streams"]
    ok, topo, adj, errs = v4_net._check_acyclicity(streams)
    if not ok:
        raise DriverError(f"net dependency graph is invalid or cyclic: {errs}", code=2)
    parents: dict[str, list[str]] = {sid: [] for sid in streams}
    for u, targets in adj.items():
        for v in targets:
            parents[v].append(u)
    for sid in parents:
        parents[sid].sort()
    return adj, parents, topo


def _require_initialized_marking(ledger: Any) -> dict[str, Any]:
    marking = ledger.status()
    if not marking.get("initialized"):
        raise DriverError(f"ledger not initialized in {ledger.state_dir}; run init first", code=1)
    return marking


def _require_stream(net: dict[str, Any], sid: str) -> dict[str, Any]:
    stream = net["streams"].get(sid)
    if stream is None:
        raise DriverError(f"unknown stream {sid!r}", code=1)
    return stream


def _cmd_init(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    try:
        plan = v4_net.parse_plan(args.plan, workspaces_path=args.workspaces)
        limits = v4_net._parse_limits_json_arg(args.limits_json)
        net = v4_net.compile_net(plan, limits=limits)
        report = v4_net.verify_net(net)
    except (v4_net.ValidationError, v4_net.VerificationError) as exc:
        raise DriverError(str(exc), code=2, payload={"ok": False, "error": str(exc)}) from exc

    if not report["ok"]:
        raise DriverError(
            "compiled CWF-net failed structural soundness verification",
            code=2,
            payload={"ok": False, "verification": report},
        )

    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    net_path = state_dir / NET_FILENAME
    ledger_net_path = state_dir / LEDGER_NET_FILENAME

    ledger = v4_ledger.NetLedger(state_dir)
    if not args.force and (ledger.events_path.exists() or ledger.marking_path.exists()):
        raise DriverError(
            f"state directory already initialized: {state_dir}; pass --force to overwrite",
            code=1,
        )

    _atomic_write_json_0600(net_path, net)
    _atomic_write_json_0600(ledger_net_path, _build_ledger_net_spec(net))
    init_evt = ledger.init(ledger_net_path, force=args.force)

    return 0, {
        "ok": True,
        "state_dir": str(state_dir),
        "streams": list(net["streams"].keys()),
        "limits": net["limits"],
        "verification": report,
        "init_event": init_evt,
    }


def _cmd_spawn(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    stream = _require_stream(net, args.stream)
    sid = stream["id"]

    ledger = v4_ledger.NetLedger(state_dir)
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []

    pending_tok = f"P_pending:{sid}"
    if pending_tok not in tokens:
        raise DriverError(f"stream {sid!r} is not in P_pending", code=1)

    _, parents, _ = _dependency_maps(net)
    upstream_digests: dict[str, str] = {}
    for up in parents.get(sid, []):
        up_ready = f"P_ready_to_land:{up}" in tokens or f"P_landed:{up}" in tokens
        contract_tok = f"P_contract:{up}->{sid}"
        if not up_ready or contract_tok not in tokens:
            raise DriverError(
                f"upstream dependency {up!r} for stream {sid!r} is not satisfied "
                f"(ready={up_ready}, contract={contract_tok in tokens})",
                code=1,
            )
        up_meta = (marking.get("streams") or {}).get(up, {})
        up_export = (up_meta.get("digests") or {}).get("export")
        if up_export:
            upstream_digests[f"upstream:{up}"] = up_export

    locks = _stream_lock_tokens(stream)
    permits = _stream_permit_tokens(stream, net["limits"])
    consumed = [pending_tok] + locks + permits
    produced = [f"P_active:{sid}"]

    meta: dict[str, Any] = {"pid": args.pid}
    if upstream_digests:
        meta["digests"] = upstream_digests

    evt = ledger.append(
        tx="T_spawn",
        stream=sid,
        project=stream["project"],
        consumed=consumed,
        produced=produced,
        meta=meta,
    )
    return 0, {
        "ok": True,
        "stream": sid,
        "transition": "T_spawn",
        "state": f"P_active:{sid}",
        "pid": args.pid,
        "event": evt,
    }


def _stream_state_token(tokens: list[str], sid: str, states: tuple[str, ...]) -> str | None:
    for prefix in states:
        tok = f"{prefix}:{sid}"
        if tok in tokens:
            return tok
    return None


def _cmd_verify(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    stream = _require_stream(net, args.stream)
    sid = stream["id"]
    verdict = args.verdict

    ledger = v4_ledger.NetLedger(state_dir)
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []
    smeta = (marking.get("streams") or {}).get(sid, {})

    active_tok = f"P_active:{sid}"
    ready_tok = f"P_ready_to_land:{sid}"
    verifying_tok = f"P_verifying:{sid}"
    inflight_states = ("P_ready_to_land", "P_active", "P_verifying", "P_recovering")

    def _sim_append(
        sim: dict[str, Any],
        batch: list[dict[str, Any]],
        tx: str,
        st: str,
        project: str | None,
        consumed: list[str],
        produced: list[str],
        meta: dict[str, Any],
    ) -> None:
        spec = {
            "tx": tx,
            "stream": st,
            "project": project,
            "consumed": consumed,
            "produced": produced,
            "meta": meta,
        }
        tmp_event = {
            "seq": int(sim["seq"]) + 1,
            "ts": v4_ledger._utc_now_iso(),
            "tx": tx,
            "stream": st,
            "project": project,
            "consumed": consumed,
            "produced": produced,
            "meta": meta,
            "prev_hash": sim["last_hash"],
        }
        tmp_event["hash"] = v4_ledger._compute_event_hash(tmp_event)
        v4_ledger._apply_event_to_marking(sim, tmp_event)
        batch.append(spec)

    if verdict == "PASS":
        is_reverify = False
        if active_tok in tokens:
            source_tok = active_tok
        elif ready_tok in tokens:
            source_tok = ready_tok
            is_reverify = True
        else:
            raise DriverError(
                f"stream {sid!r} must be in P_active or P_ready_to_land to verify PASS",
                code=1,
            )

        old_export_digest = (smeta.get("digests") or {}).get("export")
        new_digest = (
            args.digest.strip()
            if args.digest and args.digest.strip()
            else hashlib.sha256(f"{sid}:pass".encode("utf-8")).hexdigest()
        )

        sim = copy.deepcopy(marking)
        batch: list[dict[str, Any]] = []

        _sim_append(
            sim,
            batch,
            tx="T_verify",
            st=sid,
            project=stream["project"],
            consumed=[source_tok],
            produced=[verifying_tok],
            meta={"verdict": "PASS"},
        )

        adj, _, _ = _dependency_maps(net)
        cur_tokens = sim.get("tokens") or []
        contract_tokens = [
            f"P_contract:{sid}->{consumer}"
            for consumer in adj.get(sid, [])
            if f"P_contract:{sid}->{consumer}" not in cur_tokens
        ]
        released_permits = [] if is_reverify else _stream_permit_tokens(stream, net["limits"])

        _sim_append(
            sim,
            batch,
            tx="T_accept",
            st=sid,
            project=stream["project"],
            consumed=[verifying_tok],
            produced=[ready_tok] + released_permits + contract_tokens,
            meta={
                "verdict": "PASS",
                "pid": None,
                "error_hash": None,
                "repeat_count": 0,
                "digests": {"export": new_digest},
            },
        )

        cutoff_results: list[dict[str, Any]] = []
        to_invalidate: deque[str] = deque()
        seen_invalidate: set[str] = set()

        for consumer in adj.get(sid, []):
            cur_toks = sim.get("tokens") or []
            c_state = _stream_state_token(cur_toks, consumer, inflight_states)
            if c_state is None:
                continue
            c_meta = (sim.get("streams") or {}).get(consumer, {})
            verified_digest = (c_meta.get("digests") or {}).get(f"upstream:{sid}") or old_export_digest
            if not verified_digest:
                continue
            res = v4_net.eval_early_cutoff(verified_digest, new_digest)
            if not res["invalidate"]:
                _sim_append(
                    sim,
                    batch,
                    tx="T_early_cutoff",
                    st=consumer,
                    project=net["streams"][consumer]["project"],
                    consumed=[],
                    produced=[],
                    meta={"digests": {f"upstream:{sid}": new_digest}},
                )
                cutoff_results.append(
                    {"stream": consumer, "transition": "T_early_cutoff", "invalidate": False}
                )
            else:
                if consumer not in seen_invalidate:
                    seen_invalidate.add(consumer)
                    to_invalidate.append(consumer)

        while to_invalidate:
            target = to_invalidate.popleft()
            cur_toks = sim.get("tokens") or []
            t_state = _stream_state_token(cur_toks, target, inflight_states)
            if t_state is None:
                continue
            t_meta = (sim.get("streams") or {}).get(target, {})
            held_reclaimable = [
                tok
                for tok in (t_meta.get("held_tokens") or [])
                if tok.startswith(("P_lock:", "P_permit:"))
            ]
            out_contracts = [
                f"P_contract:{target}->{nxt}"
                for nxt in adj.get(target, [])
                if f"P_contract:{target}->{nxt}" in cur_toks
            ]
            _sim_append(
                sim,
                batch,
                tx="T_invalidate",
                st=target,
                project=net["streams"][target]["project"],
                consumed=[t_state] + out_contracts,
                produced=[f"P_pending:{target}"] + held_reclaimable,
                meta={"verdict": None, "pid": None},
            )
            cutoff_results.append(
                {"stream": target, "transition": "T_invalidate", "invalidate": True}
            )
            for nxt in adj.get(target, []):
                if nxt not in seen_invalidate:
                    seen_invalidate.add(nxt)
                    to_invalidate.append(nxt)

        emitted = ledger.append_batch(batch)
        accept_evt = emitted[1]

        return 0, {
            "ok": True,
            "stream": sid,
            "verdict": "PASS",
            "transition": "T_accept",
            "state": ready_tok,
            "digest": new_digest,
            "cutoff": cutoff_results,
            "event": accept_evt,
        }

    # verdict == "FAIL"
    if active_tok not in tokens:
        raise DriverError(f"stream {sid!r} must be in P_active to verify FAIL", code=1)

    attempt = int(smeta.get("attempt") or 0) + 1
    error_hash = args.error_hash
    if error_hash is not None:
        prev_hash = smeta.get("error_hash")
        prev_repeat = int(smeta.get("repeat_count") or 0)
        repeat_count = prev_repeat + 1 if prev_hash == error_hash else 1
    else:
        repeat_count = 0

    limits = net.get("limits") or {}
    attempt_limit = int(limits.get("attempt_limit", 0))
    stagnation_limit = int(limits.get("stagnation_limit", 0))

    sim = copy.deepcopy(marking)
    batch = []
    _sim_append(
        sim,
        batch,
        tx="T_verify",
        st=sid,
        project=stream["project"],
        consumed=[active_tok],
        produced=[verifying_tok],
        meta={"verdict": "FAIL"},
    )

    can_recover = (attempt_limit == 0 or attempt < attempt_limit) and (
        stagnation_limit == 0 or repeat_count < stagnation_limit
    )

    if can_recover:
        _sim_append(
            sim,
            batch,
            tx="T_recover",
            st=sid,
            project=stream["project"],
            consumed=[verifying_tok],
            produced=[f"P_recovering:{sid}"],
            meta={
                "attempt": attempt,
                "repeat_count": repeat_count,
                "error_hash": error_hash,
                "verdict": "FAIL",
                "pid": None,
            },
        )
        emitted = ledger.append_batch(batch)
        return 0, {
            "ok": True,
            "stream": sid,
            "verdict": "FAIL",
            "transition": "T_recover",
            "state": f"P_recovering:{sid}",
            "attempt": attempt,
            "repeat_count": repeat_count,
            "halted": False,
            "event": emitted[-1],
        }

    # Halt: release all held locks and permits
    cur_meta = (sim.get("streams") or {}).get(sid, {})
    held_all = sorted(cur_meta.get("held_tokens") or [])
    _sim_append(
        sim,
        batch,
        tx="T_halt",
        st=sid,
        project=stream["project"],
        consumed=[verifying_tok],
        produced=[f"P_failed:{sid}"] + held_all,
        meta={
            "attempt": attempt,
            "repeat_count": repeat_count,
            "error_hash": error_hash,
            "verdict": "FAIL",
            "pid": None,
        },
    )
    emitted = ledger.append_batch(batch)
    return 0, {
        "ok": True,
        "stream": sid,
        "verdict": "FAIL",
        "transition": "T_halt",
        "state": f"P_failed:{sid}",
        "attempt": attempt,
        "repeat_count": repeat_count,
        "halted": True,
        "released": held_all,
        "event": emitted[-1],
    }


def _cmd_recover(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    stream = _require_stream(net, args.stream)
    sid = stream["id"]

    ledger = v4_ledger.NetLedger(state_dir)
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []

    recovering_tok = f"P_recovering:{sid}"
    if recovering_tok not in tokens:
        raise DriverError(f"stream {sid!r} is not in P_recovering", code=1)

    smeta = (marking.get("streams") or {}).get(sid, {})
    held_counts = Counter(smeta.get("held_tokens") or [])
    required_counts = Counter(_stream_lock_tokens(stream) + _stream_permit_tokens(stream, net["limits"]))
    missing_counts = required_counts - held_counts
    to_reacquire: list[str] = []
    for tok in sorted(missing_counts):
        to_reacquire.extend([tok] * missing_counts[tok])

    evt = ledger.append(
        tx="T_retry",
        stream=sid,
        project=stream["project"],
        consumed=[recovering_tok] + to_reacquire,
        produced=[f"P_active:{sid}"],
        meta={"pid": args.pid},
    )
    return 0, {
        "ok": True,
        "stream": sid,
        "transition": "T_retry",
        "state": f"P_active:{sid}",
        "pid": args.pid,
        "reacquired": to_reacquire,
        "event": evt,
    }


def _cmd_preflight_all(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    ledger = v4_ledger.NetLedger(state_dir)
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []
    streams_meta = marking.get("streams") or {}

    adj, _, order = _dependency_maps(net)
    conflicts: list[dict[str, Any]] = []

    for sid in order:
        if f"P_ready_to_land:{sid}" not in tokens:
            conflicts.append({"stream": sid, "reason": "not_ready_to_land"})

    for u, targets in adj.items():
        u_export = (streams_meta.get(u, {}).get("digests") or {}).get("export")
        for v in targets:
            ctok = f"P_contract:{u}->{v}"
            if ctok not in tokens:
                conflicts.append({"stream": v, "upstream": u, "reason": "missing_contract_token"})
            v_verified = (streams_meta.get(v, {}).get("digests") or {}).get(f"upstream:{u}")
            if u_export and v_verified and u_export != v_verified:
                conflicts.append(
                    {
                        "stream": v,
                        "upstream": u,
                        "reason": "stale_contract_digest",
                        "expected": u_export,
                        "actual": v_verified,
                    }
                )

    if args.conflict_stream:
        conflicts.append({"stream": args.conflict_stream, "reason": "preflight_conflict"})

    if conflicts:
        return 1, {
            "ok": False,
            "phase": "prepare_aborted",
            "conflicts": conflicts,
            "order": order,
        }

    anchor = order[0]
    anchor_proj = net["streams"][anchor]["project"]
    ledger.append_batch(
        [
            {
                "tx": "T_saga_prepare",
                "stream": anchor,
                "project": anchor_proj,
                "consumed": [],
                "produced": ["P_saga_prepare"],
                "meta": {},
            },
            {
                "tx": "T_saga_commit",
                "stream": anchor,
                "project": anchor_proj,
                "consumed": ["P_saga_prepare"],
                "produced": ["P_saga_commit"],
                "meta": {},
            },
        ]
    )
    return 0, {
        "ok": True,
        "phase": "commit",
        "order": order,
    }


def _execute_compensation(
    net: dict[str, Any],
    ledger: Any,
    order: list[str],
    failed_stream: str | None = None,
) -> tuple[list[str], list[str]]:
    compensated: list[str] = []
    released_locks: list[str] = []

    # 1. Reverse-topological compensation over already-landed streams
    for sid in reversed(order):
        cur_marking = ledger.status()
        cur_toks = cur_marking.get("tokens") or []
        landed_tok = f"P_landed:{sid}"
        if landed_tok in cur_toks:
            ledger.append(
                tx="T_compensate",
                stream=sid,
                project=net["streams"][sid]["project"],
                consumed=[landed_tok],
                produced=[f"P_compensated:{sid}"],
                meta={"landed_sha": None},
            )
            compensated.append(sid)

    # 2. Release all remaining locks and permits on unlanded streams
    unlanded_states = ("P_ready_to_land", "P_active", "P_verifying", "P_recovering")
    for sid in order:
        cur_marking = ledger.status()
        cur_toks = cur_marking.get("tokens") or []
        smeta = (cur_marking.get("streams") or {}).get(sid, {})
        held_reclaimable = [
            tok
            for tok in (smeta.get("held_tokens") or [])
            if tok.startswith(("P_lock:", "P_permit:"))
        ]
        held_locks = [tok for tok in held_reclaimable if tok.startswith("P_lock:")]
        state_tok = _stream_state_token(cur_toks, sid, unlanded_states)
        if not held_reclaimable and state_tok is None:
            continue
        consumed = [state_tok] if state_tok is not None else []
        target_place = f"P_failed:{sid}" if sid == failed_stream else f"P_compensated:{sid}"
        produced = ([target_place] if consumed else []) + held_reclaimable
        if consumed or produced:
            ledger.append(
                tx="T_compensate",
                stream=sid,
                project=net["streams"][sid]["project"],
                consumed=consumed,
                produced=produced,
                meta={"landed_sha": None, "pid": None},
            )
            released_locks.extend(held_locks)

    # 3. Consume P_saga_compensate token on completion so it never leaks
    cur_marking = ledger.status()
    if "P_saga_compensate" in (cur_marking.get("tokens") or []) and order:
        anchor = failed_stream if failed_stream in net["streams"] else order[0]
        ledger.append(
            tx="T_saga_compensate_done",
            stream=anchor,
            project=net["streams"][anchor]["project"],
            consumed=["P_saga_compensate"],
            produced=[],
            meta={},
        )

    return compensated, sorted(released_locks)


def _cmd_land(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    ledger = v4_ledger.NetLedger(state_dir)
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []

    if "P_saga_commit" not in tokens:
        raise DriverError("cannot land without P_saga_commit; run preflight-all first", code=1)

    _, _, order = _dependency_maps(net)
    landed: list[dict[str, str]] = []

    for idx, sid in enumerate(order):
        if args.fail_stream and sid == args.fail_stream:
            ledger.append(
                tx="T_saga_compensate",
                stream=sid,
                project=net["streams"][sid]["project"],
                consumed=["P_saga_commit"],
                produced=["P_saga_compensate"],
                meta={},
            )
            compensated, released_locks = _execute_compensation(
                net, ledger, order, failed_stream=sid
            )
            return 1, {
                "ok": False,
                "phase": "compensated",
                "failed_stream": sid,
                "compensated": compensated,
                "released_locks": released_locks,
            }

        cur_marking = ledger.status()
        cur_toks = cur_marking.get("tokens") or []
        ready_tok = f"P_ready_to_land:{sid}"
        if ready_tok not in cur_toks:
            raise DriverError(f"stream {sid!r} is not in P_ready_to_land during landing", code=1)

        smeta = (cur_marking.get("streams") or {}).get(sid, {})
        held_locks = [
            tok for tok in (smeta.get("held_tokens") or []) if tok.startswith("P_lock:")
        ]
        landed_sha = hashlib.sha256(f"land:{sid}:{cur_marking['seq']}".encode("utf-8")).hexdigest()[:40]
        consumed = [ready_tok]
        if idx == len(order) - 1:
            consumed.append("P_saga_commit")
        ledger.append(
            tx="T_land",
            stream=sid,
            project=net["streams"][sid]["project"],
            consumed=consumed,
            produced=[f"P_landed:{sid}"] + held_locks,
            meta={"landed_sha": landed_sha},
        )
        landed.append({"stream": sid, "landed_sha": landed_sha})

    return 0, {
        "ok": True,
        "phase": "landed",
        "order": order,
        "landed": landed,
    }


def _cmd_compensate(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    ledger = v4_ledger.NetLedger(state_dir)
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []

    _, _, order = _dependency_maps(net)
    if "P_saga_commit" in tokens:
        anchor = order[0]
        ledger.append(
            tx="T_saga_compensate",
            stream=anchor,
            project=net["streams"][anchor]["project"],
            consumed=["P_saga_commit"],
            produced=["P_saga_compensate"],
            meta={},
        )

    compensated, released_locks = _execute_compensation(net, ledger, order, failed_stream=None)
    return 0, {
        "ok": True,
        "phase": "compensated",
        "compensated": compensated,
        "released_locks": released_locks,
    }


def _cmd_extend(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    ledger = v4_ledger.NetLedger(state_dir)
    _require_initialized_marking(ledger)

    add_streams: list[dict[str, Any]] = []
    for raw_json in args.add_stream_json or []:
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise DriverError(f"malformed --add-stream-json: {exc}", code=2) from exc
        if isinstance(parsed, dict):
            add_streams.append(parsed)
        elif isinstance(parsed, list):
            add_streams.extend(parsed)
        else:
            raise DriverError("--add-stream-json must decode to a JSON object or array", code=2)
    if args.add_plan:
        try:
            plan_data = v4_net.parse_plan(args.add_plan)
        except v4_net.V4NetError as exc:
            raise DriverError(str(exc), code=2, payload={"ok": False, "error": str(exc)}) from exc
        add_streams.extend(plan_data["streams"])

    try:
        updated, report = v4_net.extend_net(
            net,
            add_edges=args.add_edge or [],
            add_locks=args.add_lock or [],
            add_streams=add_streams,
        )
    except v4_net.V4NetError as exc:
        payload = exc.details.get("report") if isinstance(getattr(exc, "details", None), dict) else None
        raise DriverError(str(exc), code=2, payload=payload or {"ok": False, "error": str(exc)}) from exc

    old_spec = _build_ledger_net_spec(net)
    new_spec = _build_ledger_net_spec(updated)

    old_tokens = Counter(old_spec["tokens"])
    new_tokens = Counter(new_spec["tokens"])
    delta = new_tokens - old_tokens
    minted: list[str] = []
    for tok in sorted(delta):
        minted.extend([tok] * delta[tok])

    _atomic_write_json_0600(state_dir / NET_FILENAME, updated)
    _atomic_write_json_0600(state_dir / LEDGER_NET_FILENAME, new_spec)

    cur_marking = _require_initialized_marking(ledger)
    cur_tokens = cur_marking.get("tokens") or []
    new_stream_ids = [sid for sid in updated["streams"] if sid not in net["streams"]]
    _, new_parents, _ = _dependency_maps(updated)
    for sid in new_stream_ids:
        for up in new_parents.get(sid, []):
            up_ready = f"P_ready_to_land:{up}" in cur_tokens or f"P_landed:{up}" in cur_tokens
            ctok = f"P_contract:{up}->{sid}"
            if up_ready and ctok not in cur_tokens and ctok not in minted:
                minted.append(ctok)
    minted.sort()

    anchor = new_stream_ids[0] if new_stream_ids else next(iter(updated["streams"]))
    evt = ledger.append(
        tx="T_extend",
        stream=anchor,
        project=updated["streams"][anchor]["project"],
        consumed=[],
        produced=minted,
        meta={
            "add_edge": list(args.add_edge or []),
            "add_lock": list(args.add_lock or []),
            "added_streams": new_stream_ids,
            "minted": minted,
        },
    )
    return 0, {
        "ok": True,
        "transition": "T_extend",
        "added_streams": new_stream_ids,
        "minted": minted,
        "report": report,
        "event": evt,
    }


def _cmd_replay(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    ledger = v4_ledger.NetLedger(args.state_dir)
    marking = ledger.replay(reclaim_dead_pids=args.reclaim_dead_pids)
    return 0, marking


def _cmd_status(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    ledger = v4_ledger.NetLedger(args.state_dir)
    marking = ledger.status()
    return 0, marking


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="v4-driver.py",
        description="Workflow v4 CWF-net orchestration driver.",
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Compile, verify, and initialize a v4 workflow net.")
    p_init.add_argument("--plan", required=True, help="Path to plan file (kv or JSON).")
    p_init.add_argument("--state-dir", required=True, help="Directory holding net and ledger state.")
    p_init.add_argument("--workspaces", default=None, help="Optional path to workspaces.json.")
    p_init.add_argument("--limits-json", default=None, help="Optional JSON limits override.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing state.")

    p_spawn = sub.add_parser("spawn", help="Spawn a stream worker (T_spawn).")
    p_spawn.add_argument("--state-dir", required=True, help="State directory.")
    p_spawn.add_argument("--stream", required=True, help="Stream identifier.")
    p_spawn.add_argument("--pid", type=int, default=None, help="Optional worker PID.")

    p_verify = sub.add_parser("verify", help="Record verification verdict (PASS or FAIL).")
    p_verify.add_argument("--state-dir", required=True, help="State directory.")
    p_verify.add_argument("--stream", required=True, help="Stream identifier.")
    p_verify.add_argument("--verdict", required=True, choices=["PASS", "FAIL"], help="Verdict.")
    p_verify.add_argument("--digest", default=None, help="Contract export SHA-256 digest.")
    p_verify.add_argument("--error-hash", default=None, help="Failure error hash for stagnation tracking.")

    p_recover = sub.add_parser("recover", help="Retry a recovering stream (T_retry).")
    p_recover.add_argument("--state-dir", required=True, help="State directory.")
    p_recover.add_argument("--stream", required=True, help="Stream identifier.")
    p_recover.add_argument("--pid", type=int, default=None, help="Optional new worker PID.")

    p_pre = sub.add_parser("preflight-all", help="Phase 1 Saga AND-join preflight.")
    p_pre.add_argument("--state-dir", required=True, help="State directory.")
    p_pre.add_argument("--conflict-stream", default=None, help="Inject preflight conflict on stream.")

    p_land = sub.add_parser("land", help="Phase 2 Saga topological landing.")
    p_land.add_argument("--state-dir", required=True, help="State directory.")
    p_land.add_argument("--fail-stream", default=None, help="Inject mid-landing failure on stream.")

    p_comp = sub.add_parser("compensate", help="Run reverse-topological Saga compensation.")
    p_comp.add_argument("--state-dir", required=True, help="State directory.")

    p_replay = sub.add_parser("replay", help="Replay ledger journal and optionally reclaim dead PIDs.")
    p_replay.add_argument("--state-dir", required=True, help="State directory.")
    p_replay.add_argument("--reclaim-dead-pids", action="store_true", help="Reclaim orphaned tokens.")

    p_extend = sub.add_parser("extend", help="Dynamically extend net and mint new tokens.")
    p_extend.add_argument("--state-dir", required=True, help="State directory.")
    p_extend.add_argument("--add-edge", action="append", default=[], help="Directed edge 'u:v'.")
    p_extend.add_argument("--add-lock", action="append", default=[], help="Write lock 'stream:project:path'.")
    p_extend.add_argument("--add-stream-json", action="append", default=[], help="JSON object/array of new stream(s).")
    p_extend.add_argument("--add-plan", default=None, help="Plan file containing new stream(s).")

    p_status = sub.add_parser("status", help="Print current marking snapshot.")
    p_status.add_argument("--state-dir", required=True, help="State directory.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    dispatch = {
        "init": _cmd_init,
        "spawn": _cmd_spawn,
        "verify": _cmd_verify,
        "recover": _cmd_recover,
        "preflight-all": _cmd_preflight_all,
        "land": _cmd_land,
        "compensate": _cmd_compensate,
        "extend": _cmd_extend,
        "replay": _cmd_replay,
        "status": _cmd_status,
    }

    try:
        rc, payload = dispatch[args.cmd](args)
    except DriverError as exc:
        if exc.payload is not None:
            print(json.dumps(exc.payload, sort_keys=True, indent=2, ensure_ascii=True))
        print(f"error: {exc}", file=sys.stderr)
        return exc.code
    except v4_ledger.LedgerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code

    print(json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
