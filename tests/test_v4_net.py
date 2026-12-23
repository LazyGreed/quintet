#!/usr/bin/env python3
"""Unit tests for skills/verification/scripts/v4-net.py."""

from __future__ import annotations

import importlib.util
import copy
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

V4_NET_PATH = Path(__file__).resolve().parent.parent / "skills" / "verification" / "scripts" / "v4-net.py"


def _load_v4_net():
    spec = importlib.util.spec_from_file_location("v4_net", str(V4_NET_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


v4_net = _load_v4_net()


class TestV4Net(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(V4_NET_PATH), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def _write_file(self, name: str, content: str) -> Path:
        p = self.tmp / name
        p.write_text(content, encoding="utf-8")
        return p

    def test_parse_kv_plan_and_compile_structure(self) -> None:
        plan_path = self._write_file(
            "plan.txt",
            """
            # Wave 1 plan (check-graph.sh repeated-key syntax)
            id: s1
            project: core
            repo: /tmp/core
            base: personal@abcdef1
            write: src/b.py
            write: src/a.py
            read: docs/spec.md
            contract_exports: api_v1

            id: s2
            project: core
            repo: /tmp/core
            base: personal@abcdef1
            depends: s1
            contract_depends: api_v1
            write: src/a.py
            """,
        )
        parsed = v4_net.parse_plan(plan_path)
        self.assertEqual(len(parsed["streams"]), 2)
        net = v4_net.compile_net(parsed)

        for key in ("places", "transitions", "guards", "initial_marking", "limits", "streams"):
            self.assertIn(key, net)
        for place in v4_net.REQUIRED_PLACES:
            self.assertIn(place, net["places"])

        # Canonical lock sorting: src/a.py before src/b.py
        self.assertEqual(net["streams"]["s1"]["locks"], [["core", "src/a.py"], ["core", "src/b.py"]])

        report = v4_net.verify_net(net)
        self.assertTrue(report["ok"], report)
        self.assertTrue(all(report["checks"].values()))

    def test_parse_json_manifest_and_v2_workspaces_schema(self) -> None:
        # Exact v2-workspace.py version 1 registry schema
        ws_path = self._write_file(
            "workspaces.json",
            json.dumps(
                {
                    "version": 1,
                    "projects": [
                        {
                            "project_id": "alpha",
                            "repo_root": "/tmp/repos/alpha",
                            "common_dir": "/tmp/repos/alpha/.git",
                            "default_branch": "main",
                        },
                        {
                            "project_id": "beta",
                            "repo_root": "/tmp/repos/beta",
                            "common_dir": "/tmp/repos/beta/.git",
                            "default_branch": "develop",
                        },
                    ],
                }
            ),
        )
        plan_path = self._write_file(
            "plan.json",
            json.dumps(
                {
                    "streams": [
                        {"id": "a1", "project": "alpha", "write": ["src/index.py"]},
                        {"id": "b1", "project": "beta", "write": ["src/index.py"]},
                    ],
                    "limits": {"max_workers": 4, "max_per_project": 2},
                }
            ),
        )
        parsed = v4_net.parse_plan(plan_path, workspaces_path=ws_path)
        self.assertEqual(parsed["streams"][0]["repo"], "/tmp/repos/alpha")
        self.assertEqual(parsed["streams"][1]["base"], "develop")

        proc = self._run_cli("check", "--plan", str(plan_path), "--workspaces", str(ws_path))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = json.loads(proc.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["errors"], [])

    def test_multi_project_same_path_allowed_vs_same_project_sibling_overlap_rejected(self) -> None:
        ok_plan = self._write_file(
            "multi_proj.txt",
            """
            id: a
            project: repo_a
            write: src/common.py

            id: b
            project: repo_b
            write: src/common.py
            """,
        )
        proc_ok = self._run_cli("check", "--plan", str(ok_plan))
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout)
        self.assertTrue(json.loads(proc_ok.stdout)["ok"])

        bad_plan = self._write_file(
            "same_proj_overlap.txt",
            """
            id: a
            project: repo_a
            write: ./src/common.py

            id: b
            project: repo_a
            write: src//common.py
            """,
        )
        proc_bad = self._run_cli("check", "--plan", str(bad_plan))
        self.assertEqual(proc_bad.returncode, 2, proc_bad.stdout)
        report = json.loads(proc_bad.stdout)
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["lock_deadlock_freedom"])
        self.assertTrue(any(e["code"] == "concurrent_write_overlap" for e in report["errors"]))

        # Glob overlap in same project also rejected
        glob_bad = self._write_file(
            "glob_overlap.txt",
            """
            id: a
            project: repo_a
            write: src/**

            id: b
            project: repo_a
            write: src/sub/file.py
            """,
        )
        proc_glob = self._run_cli("check", "--plan", str(glob_bad))
        self.assertEqual(proc_glob.returncode, 2, proc_glob.stdout)
        self.assertFalse(json.loads(proc_glob.stdout)["checks"]["lock_deadlock_freedom"])

    def test_cross_repo_cycle_rejected_exit_2(self) -> None:
        cycle_plan = self._write_file(
            "cross_repo_cycle.txt",
            """
            id: svc_a
            project: repo_a
            repo: /tmp/repo-a
            contract_exports: proto_a
            contract_depends: proto_b
            write: a.py

            id: svc_b
            project: repo_b
            repo: /tmp/repo-b
            contract_exports: proto_b
            contract_depends: proto_a
            write: b.py
            """,
        )
        proc = self._run_cli("check", "--plan", str(cycle_plan))
        self.assertEqual(proc.returncode, 2, proc.stdout)
        report = json.loads(proc.stdout)
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["acyclicity"])
        self.assertTrue(any(e["code"] == "dependency_cycle" for e in report["errors"]))

    def test_permit_starvation_unlimited_and_invalid_limits(self) -> None:
        plan_path = self._write_file(
            "demand2.json",
            json.dumps(
                {
                    "streams": [
                        {
                            "id": "heavy",
                            "project": "core",
                            "write": ["src/heavy.py"],
                            "permit_demand": {"global": 2, "project": 1, "account": 1},
                        }
                    ]
                }
            ),
        )
        # k=1 vs demand=2 -> rejected (exit 2)
        proc_starve = self._run_cli("check", "--plan", str(plan_path), "--limits-json", '{"max_workers": 1}')
        self.assertEqual(proc_starve.returncode, 2, proc_starve.stdout)
        rep = json.loads(proc_starve.stdout)
        self.assertFalse(rep["ok"])
        self.assertFalse(rep["checks"]["permit_starvation"])

        # k=0 (unlimited / infinity bypass) -> accepted (exit 0)
        proc_unlim = self._run_cli("check", "--plan", str(plan_path), "--limits-json", '{"max_workers": 0}')
        self.assertEqual(proc_unlim.returncode, 0, proc_unlim.stdout)
        self.assertTrue(json.loads(proc_unlim.stdout)["ok"])

        # Negative int -> rejected (exit 2)
        proc_neg = self._run_cli("check", "--plan", str(plan_path), "--limits-json", '{"max_workers": -1}')
        self.assertEqual(proc_neg.returncode, 2, proc_neg.stdout)

        # Bool -> rejected (exit 2)
        proc_bool = self._run_cli("check", "--plan", str(plan_path), "--limits-json", '{"max_workers": true}')
        self.assertEqual(proc_bool.returncode, 2, proc_bool.stdout)

        with self.assertRaises(v4_net.ValidationError):
            v4_net.validate_limits({"attempt_limit": False})
        with self.assertRaises(v4_net.ValidationError):
            v4_net.validate_limits({"stagnation_limit": -5})

    def test_eval_cutoff_and_invalidation(self) -> None:
        proc_same = self._run_cli("eval-cutoff", "--old-digest", "sha256:abc", "--new-digest", "sha256:abc")
        self.assertEqual(proc_same.returncode, 0)
        self.assertEqual(json.loads(proc_same.stdout), {"transition": "T_early_cutoff", "invalidate": False})

        proc_diff = self._run_cli("eval-cutoff", "--old-digest", "sha256:abc", "--new-digest", "sha256:def")
        self.assertEqual(proc_diff.returncode, 0)
        self.assertEqual(json.loads(proc_diff.stdout), {"transition": "T_invalidate", "invalidate": True})

    def test_dynamic_extend_pass_and_fail_closed_rejections(self) -> None:
        plan_path = self._write_file(
            "base_plan.txt",
            """
            id: s1
            project: p1
            write: a.py

            id: s2
            project: p1
            depends: s1
            write: b.py

            id: s3
            project: p1
            write: c.py
            """,
        )
        net_path = self.tmp / "net.json"
        proc_compile = self._run_cli("compile", "--plan", str(plan_path), "--out", str(net_path))
        self.assertEqual(proc_compile.returncode, 0, proc_compile.stderr)
        before_bytes = net_path.read_text(encoding="utf-8")

        # Valid extension: add edge s2:s3 and non-overlapping lock s3:p1:d.py
        proc_ext_ok = self._run_cli(
            "extend",
            "--net",
            str(net_path),
            "--add-edge",
            "s2:s3",
            "--add-lock",
            "s3:p1:d.py",
        )
        self.assertEqual(proc_ext_ok.returncode, 0, proc_ext_ok.stdout)
        self.assertTrue(json.loads(proc_ext_ok.stdout)["ok"])
        after_ok_bytes = net_path.read_text(encoding="utf-8")
        self.assertNotEqual(before_bytes, after_ok_bytes)

        # Fail-closed cycle rejection: s3:s1 closes s1 -> s2 -> s3 -> s1
        proc_ext_cycle = self._run_cli("extend", "--net", str(net_path), "--add-edge", "s3:s1")
        self.assertEqual(proc_ext_cycle.returncode, 2, proc_ext_cycle.stdout)
        self.assertEqual(net_path.read_text(encoding="utf-8"), after_ok_bytes)

        # Fail-closed sibling overlap rejection
        plan2 = self._write_file(
            "sib_plan.txt",
            """
            id: s1
            project: p1
            write: a.py

            id: s2
            project: p1
            write: b.py
            """,
        )
        net2_path = self.tmp / "net2.json"
        self.assertEqual(self._run_cli("compile", "--plan", str(plan2), "--out", str(net2_path)).returncode, 0)
        snap = net2_path.read_text(encoding="utf-8")
        proc_overlap = self._run_cli("extend", "--net", str(net2_path), "--add-lock", "s2:p1:a.py")
        self.assertEqual(proc_overlap.returncode, 2, proc_overlap.stdout)
        self.assertEqual(net2_path.read_text(encoding="utf-8"), snap)

    def test_t_invariant_conservation_and_leak_detection(self) -> None:
        plan = {
            "streams": [
                {"id": "s1", "project": "p1", "write": ["a.py"]},
            ]
        }
        net = v4_net.compile_net(plan, limits={"max_workers": 2})
        self.assertTrue(v4_net.verify_net(net)["ok"])

        # Corrupt T_land:s1 to leak its lock token
        for t in net["transitions"]:
            if t["id"] == "T_land:s1":
                t["outputs"]["P_lock"] = []
        report = v4_net.verify_net(net)
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["sink_reachability_and_t_invariant"])
        self.assertTrue(any(e["code"] == "lock_t_invariant_violation" for e in report["errors"]))

    def test_100_stream_graph_performance(self) -> None:
        streams = []
        for i in range(100):
            deps = [f"s{i - 5}"] if i >= 5 else []
            if i >= 10 and i % 3 == 0:
                deps.append(f"s{i - 7}")
            streams.append(
                {
                    "id": f"s{i}",
                    "project": f"proj_{i % 5}",
                    "write": [f"src/mod_{i}.py"],
                    "read": [f"src/mod_{d[1:]}.py" for d in deps],
                    "depends": deps,
                }
            )
        plan_path = self._write_file("plan_100.json", json.dumps({"streams": streams}))

        t0 = time.perf_counter()
        parsed = v4_net.parse_plan(plan_path)
        net = v4_net.compile_net(parsed)
        report = v4_net.verify_net(net)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        self.assertTrue(report["ok"], report)
        self.assertLess(elapsed_ms, 200.0, f"100-stream check took {elapsed_ms:.2f} ms (>= 200 ms)")

        proc = self._run_cli("check", "--plan", str(plan_path))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        cli_report = json.loads(proc.stdout)
        self.assertTrue(cli_report["ok"])
        self.assertLess(cli_report["elapsed_ms"], 200.0)


    def test_custom_finite_permit_pool_seeded(self) -> None:
        plan = {
            "streams": [
                {
                    "id": "s1",
                    "project": "core",
                    "write": ["src/a.py"],
                    "permit_demand": {"gpu": 1},
                }
            ],
            "limits": {"gpu": 2},
        }
        plan_path = self._write_file("gpu_plan.json", json.dumps(plan))
        parsed = v4_net.parse_plan(plan_path)
        net = v4_net.compile_net(parsed)
        self.assertEqual(net["initial_marking"]["P_permit"]["gpu"], 2)
        self.assertEqual(net["places"]["P_permit"]["capacities"]["gpu"], 2)
        report = v4_net.verify_net(net)
        self.assertTrue(report["ok"], report)

    def test_extend_add_stream_json_and_plan(self) -> None:
        base_plan = {
            "streams": [
                {"id": "s1", "project": "core", "write": ["src/a.py"]},
            ]
        }
        plan_path = self._write_file("base_ext.json", json.dumps(base_plan))
        net_path = self.tmp / "base_ext_net.json"
        self.assertEqual(self._run_cli("compile", "--plan", str(plan_path), "--out", str(net_path)).returncode, 0)

        extra_stream = json.dumps(
            {"id": "s2", "project": "core", "write": ["src/b.py"], "depends": ["s1"]}
        )
        p_ok = self._run_cli("extend", "--net", str(net_path), "--add-stream-json", extra_stream)
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout)
        updated = json.loads(net_path.read_text(encoding="utf-8"))
        self.assertIn("s2", updated["streams"])
        self.assertIn("s2", updated["initial_marking"]["P_pending"])

        # Duplicate stream rejected fail-closed
        p_dup = self._run_cli("extend", "--net", str(net_path), "--add-stream-json", extra_stream)
        self.assertEqual(p_dup.returncode, 2, p_dup.stdout)

        # Extend via --add-plan
        add_plan_path = self._write_file(
            "add_wave.json",
            json.dumps({"streams": [{"id": "s3", "project": "core", "write": ["src/c.py"], "depends": ["s2"]}]}),
        )
        p_plan = self._run_cli("extend", "--net", str(net_path), "--add-plan", str(add_plan_path))
        self.assertEqual(p_plan.returncode, 0, p_plan.stdout)
        updated2 = json.loads(net_path.read_text(encoding="utf-8"))
        self.assertIn("s3", updated2["streams"])

    def test_extend_net_preserves_workspaces_and_reports_newly_constrained(self) -> None:
        ws_path = self._write_file(
            "fed_workspaces.json",
            json.dumps(
                {
                    "version": 1,
                    "projects": [
                        {
                            "project_id": "alpha",
                            "repo_root": "/tmp/repos/alpha",
                            "common_dir": "/tmp/repos/alpha/.git",
                            "default_branch": "main",
                        },
                        {
                            "project_id": "beta",
                            "repo_root": "/tmp/repos/beta",
                            "common_dir": "/tmp/repos/beta/.git",
                            "default_branch": "develop",
                        },
                    ],
                }
            ),
        )
        plan_path = self._write_file(
            "fed_plan.json",
            json.dumps(
                {
                    "streams": [
                        {"id": "a1", "project": "alpha", "write": ["src/a.py"]},
                        {"id": "b1", "project": "beta", "write": ["src/b.py"]},
                    ]
                }
            ),
        )
        parsed = v4_net.parse_plan(plan_path, workspaces_path=ws_path)
        net = v4_net.compile_net(parsed)
        self.assertIn("workspaces", net)
        net["federation_meta"] = {"owner": "ops"}

        updated, report = v4_net.extend_net(
            net,
            add_edges=["a1:b1"],
            add_streams=[{"id": "b2", "project": "beta", "write": ["src/b2.py"], "depends": ["b1"]}],
        )
        self.assertTrue(report["ok"])
        self.assertEqual(updated["workspaces"], net["workspaces"])
        self.assertEqual(updated["federation_meta"], {"owner": "ops"})
        self.assertEqual(updated["streams"]["b2"]["repo"], "/tmp/repos/beta")
        self.assertEqual(updated["streams"]["b2"]["base"], "develop")
        self.assertEqual(report["newly_constrained_streams"], ["b1", "b2"])

        # Re-adding an already-present edge should not report newly constrained streams
        updated2, report2 = v4_net.extend_net(updated, add_edges=["a1:b1"])
        self.assertEqual(updated2["workspaces"], net["workspaces"])
        self.assertEqual(report2["newly_constrained_streams"], [])

        # Adding a stream for an undeclared workspace project must fail validation
        with self.assertRaises(v4_net.ValidationError):
            v4_net.extend_net(
                updated,
                add_streams=[{"id": "g1", "project": "gamma", "write": ["src/g.py"]}],
            )

    def test_t_invariant_catches_retry_cycle_and_non_shortest_compensate_violations(self) -> None:
        base_plan = {
            "streams": [
                {"id": "s1", "project": "p1", "write": ["a.py"]},
            ]
        }

        # 1. Retry cycle permit violation: T_retry:s1 erroneously releases an extra permit
        net_retry_permit = v4_net.compile_net(base_plan, limits={"max_workers": 2})
        for t in net_retry_permit["transitions"]:
            if t["id"] == "T_retry:s1":
                t["outputs"]["P_permit"] = {"global": 1}
        rep_retry_permit = v4_net.verify_net(net_retry_permit)
        self.assertFalse(rep_retry_permit["ok"])
        self.assertFalse(rep_retry_permit["checks"]["sink_reachability_and_t_invariant"])
        self.assertTrue(
            any(
                e["code"] == "permit_t_invariant_violation" and e.get("transition") == "T_retry:s1"
                for e in rep_retry_permit["errors"]
            ),
            rep_retry_permit["errors"],
        )

        # 2. Retry cycle lock violation: T_recover:s1 releases lock without T_retry:s1 re-acquiring
        net_retry_lock = v4_net.compile_net(base_plan, limits={"max_workers": 2})
        for t in net_retry_lock["transitions"]:
            if t["id"] == "T_recover:s1":
                t["outputs"]["P_lock"] = [["p1", "a.py"]]
        rep_retry_lock = v4_net.verify_net(net_retry_lock)
        self.assertFalse(rep_retry_lock["ok"])
        self.assertFalse(rep_retry_lock["checks"]["sink_reachability_and_t_invariant"])
        self.assertTrue(
            any(
                e["code"] == "lock_t_invariant_violation" and e.get("transition") == "T_retry:s1"
                for e in rep_retry_lock["errors"]
            ),
            rep_retry_lock["errors"],
        )

        # 3. Non-shortest compensate path lock leak: shorter shortcut conserves locks,
        #    while longer P_saga_compensate -> P_compensated leaks P_lock
        net_comp_lock = v4_net.compile_net(base_plan, limits={"max_workers": 2})
        net_comp_lock["transitions"].append(
            {
                "id": "T_fast_compensate:s1",
                "kind": "compensate",
                "stream": "s1",
                "inputs": {"P_saga_commit": ["s1"]},
                "outputs": {"P_compensated": ["s1"], "P_lock": [["p1", "a.py"]]},
            }
        )
        for t in net_comp_lock["transitions"]:
            if t["id"] == "T_compensate:s1":
                t["outputs"]["P_lock"] = []
        rep_comp_lock = v4_net.verify_net(net_comp_lock)
        self.assertFalse(rep_comp_lock["ok"])
        self.assertFalse(rep_comp_lock["checks"]["sink_reachability_and_t_invariant"])
        self.assertTrue(
            any(
                e["code"] == "lock_t_invariant_violation" and e.get("transition") == "T_compensate:s1"
                for e in rep_comp_lock["errors"]
            ),
            rep_comp_lock["errors"],
        )

        # 4. Non-shortest compensate path permit over-release: alternate compensate transition
        #    erroneously releases an extra permit token
        net_comp_permit = v4_net.compile_net(base_plan, limits={"max_workers": 2})
        net_comp_permit["transitions"].append(
            {
                "id": "T_alt_compensate:s1",
                "kind": "compensate",
                "stream": "s1",
                "inputs": {"P_saga_compensate": ["s1"]},
                "outputs": {
                    "P_compensated": ["s1"],
                    "P_lock": [["p1", "a.py"]],
                    "P_permit": {"global": 1},
                },
            }
        )
        rep_comp_permit = v4_net.verify_net(net_comp_permit)
        self.assertFalse(rep_comp_permit["ok"])
        self.assertFalse(rep_comp_permit["checks"]["sink_reachability_and_t_invariant"])
        self.assertTrue(
            any(
                e["code"] == "permit_t_invariant_violation" and e.get("transition") == "T_alt_compensate:s1"
                for e in rep_comp_permit["errors"]
            ),
            rep_comp_permit["errors"],
        )


    def test_dead_end_place_and_missing_t_invalidate_rejected(self) -> None:
        base_plan = {
            "streams": [
                {"id": "s1", "project": "p1", "write": ["a/**"], "contract_exports": ["a/api.py"]},
                {"id": "s2", "project": "p2", "write": ["b/**"], "depends": ["s1"]},
            ]
        }
        net = v4_net.compile_net(base_plan)
        self.assertTrue(v4_net.verify_net(net)["ok"])

        # Inject a dead-end intermediate place that has no path to any terminal sink
        bad_dead = copy.deepcopy(net)
        bad_dead["places"]["P_dead_end"] = {"kind": "stream_state"}
        bad_dead["transitions"].append(
            {
                "id": "T_to_dead:s1",
                "kind": "verify",
                "stream": "s1",
                "inputs": {"P_active": 1},
                "outputs": {"P_dead_end": 1},
            }
        )
        rep_dead = v4_net.verify_net(bad_dead)
        self.assertFalse(rep_dead["ok"])
        self.assertTrue(
            any(e["code"] == "dead_end_place" and e.get("place") == "P_dead_end" for e in rep_dead["errors"]),
            rep_dead["errors"],
        )

        # Remove global T_invalidate transition
        bad_inv = copy.deepcopy(net)
        bad_inv["transitions"] = [
            t for t in bad_inv["transitions"] if t.get("id") != "T_invalidate"
        ]
        rep_inv = v4_net.verify_net(bad_inv)
        self.assertFalse(rep_inv["ok"])
        self.assertTrue(
            any(e["code"] == "invalid_t_invalidate" for e in rep_inv["errors"]),
            rep_inv["errors"],
        )

    def test_extend_net_newly_constrained_includes_add_locks_and_parse_plan_workspaces(self) -> None:
        plan_path = self._write_file(
            "p.json",
            json.dumps(
                {
                    "streams": [
                        {"id": "s1", "project": "alpha", "write": ["src/a.py"]},
                        {"id": "s2", "project": "beta", "write": ["src/b.py"]},
                    ]
                }
            ),
        )
        ws_dict = {
            "alpha": {"repo_root": "/tmp/repos/alpha", "default_branch": "main", "account": "acct-a"},
            "beta": {"repo_root": "/tmp/repos/beta", "default_branch": "dev", "account": "acct-b"},
        }
        parsed = v4_net.parse_plan(plan_path, workspaces=ws_dict)
        net = v4_net.compile_net(parsed)
        self.assertEqual(net["streams"]["s1"]["repo"], "/tmp/repos/alpha")
        self.assertEqual(net["streams"]["s2"]["base"], "dev")

        updated, report = v4_net.extend_net(net, add_locks=["s2:beta:src/extra.py"])
        self.assertTrue(report["ok"])
        self.assertIn("s2", report["newly_constrained_streams"])



class TestV4NetSmatExtensions(unittest.TestCase):
    def test_p_waiting_t_wait_t_wake_soundness(self) -> None:
        plan = [
            {"id": "s1", "project": "app", "write": ["src/a.py"], "context_mode": "inherit_parent"},
        ]
        net = v4_net.compile_net(plan, limits={"max_workers": 2})
        self.assertIn("P_waiting", net["places"])
        t_ids = {t["id"] for t in net["transitions"]}
        self.assertIn("T_wait:s1", t_ids)
        self.assertIn("T_wake:s1", t_ids)
        self.assertEqual(net["streams"]["s1"]["context_mode"], "inherit_parent")
        report = v4_net.verify_net(net)
        self.assertTrue(report["ok"], report)

    def test_propose_stream_accept_and_fail_closed_reject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            net_path = Path(tmp) / "net.json"
            net = v4_net.compile_net([{"id": "s1", "project": "app", "write": ["src/a.py"]}])
            v4_net.atomic_write_json(net_path, net)

            prop_ok = json.dumps({
                "stream_id": "s2",
                "project": "app",
                "write_paths": ["src/b.py"],
                "depends_on": ["s1"],
                "context_mode": "inherit_parent",
                "proposer_stream": "s1",
            })
            rc = v4_net.main(["extend", "--net", str(net_path), "--propose-stream", prop_ok])
            self.assertEqual(rc, 0)
            updated = json.loads(net_path.read_text(encoding="utf-8"))
            self.assertIn("s2", updated["streams"])
            self.assertEqual(updated["streams"]["s2"]["proposer_stream"], "s1")

            before = net_path.read_text(encoding="utf-8")
            prop_bad = json.dumps({
                "stream_id": "s3",
                "project": "app",
                "write_paths": ["src/b.py"],
                "proposer_stream": "s1",
            })
            rc_bad = v4_net.main(["extend", "--net", str(net_path), "--propose-stream", prop_bad])
            self.assertNotEqual(rc_bad, 0)
            self.assertEqual(net_path.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
