"""Offline Git coverage of native and V3 worktree placement and recovery."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

import test_rt_orchestrator as orch
from quintet_rt import recovery, state, supervisor, worktrees


class PlacementTests(orch.core.Base):
    _init_project_repo = orch.OrchestratorE2ETests._init_project_repo
    _submit_native_task = orch.OrchestratorE2ETests._submit_native_task
    _attach_vera = orch.OrchestratorE2ETests._attach_vera

    def setUp(self):
        super().setUp()
        self.repo, self.base = self._init_project_repo({"src/start.txt": "base"})
        self.primary = Path(self.repo)
        self.helper = Path(orch.core.ROOT, "skills", "verification", "scripts", "worktree-placement.py")
        self.launcher = Path(orch.core.ROOT, "runtime", "quintet-rt")

    def _native(self, *args, cwd=None, check=True):
        result = subprocess.run([sys.executable, "-B", self.helper, *args], cwd=cwd or self.primary,
                                capture_output=True, text=True)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.rstrip("\n") if args[-1] == "project" else json.loads(result.stdout)
        self.assertEqual(result.returncode, 1, result)
        return result.stderr

    def _place(self, task, stream, *args, **kwargs):
        return self._native("create", "stream", "--task", task, "--stream", stream,
                            "--commit", self.base, *args, **kwargs)

    def _rt_at(self, cwd, *args, env=None):
        result = subprocess.run([self.launcher, *args], cwd=cwd, env=env, capture_output=True, text=True)
        return result.returncode, json.loads(result.stdout)

    def _spec(self, *streams, **extras):
        path = Path(self.tmp, "spec.json")
        path.write_text(json.dumps({"repo": self.repo, "base": "main@" + self.base,
                                    "streams": streams, **extras}))
        return path

    def test_native_default_placement_from_primary_and_nested_worktree(self):
        self.assertEqual(worktrees.default_worktree_root(self.primary / "src"), str(self.primary / ".wt"))
        self.assertFalse((self.primary / ".wt").exists())
        stream = self._place("parser", "parse", cwd=self.primary / "src")
        root = self.primary / ".wt/parser"
        self.assertEqual(stream["worktree"], str(root / "parse"))
        self.assertEqual(stream["branch"], "wt/parser/parse")
        integration = self._native("create", "integration", "--task", "parser", "--commit", self.base,
                                   cwd=root / "parse/src")
        self.assertEqual(integration["worktree"], str(root / "_integration"))
        review = self._native("create", "review", "--task", "parser", "--stream", "parse", "--attempt", "2",
                              "--commit", self.base, cwd=root / "_integration")
        self.assertEqual(review["worktree"], str(root / ".review/parse-2"))
        self.assertIsNone(review["branch"])
        self.assertEqual(self._native("verify", "--path", review["worktree"], "--commit", self.base), review)
        self.assertEqual(orch._git(self.repo, "status", "--short", "--untracked-files=all"), "")
        exclude = self.primary / ".git/info/exclude"
        self.assertEqual(exclude.read_text().splitlines().count("/.wt/"), 1)
        self.assertFalse((root / "parse/.wt").exists())
        accidental_copy = Path(self.tmp, "copied-git-pointer")
        accidental_copy.mkdir()
        (accidental_copy / ".git").write_bytes((root / "parse/.git").read_bytes())
        self.assertIn("unregistered or stale", self._native("project", cwd=accidental_copy, check=False))

    def test_runtime_project_config_state_and_base_from_subdir_and_legacy_checkout(self):
        legacy = Path(self.tmp, "legacy\ncheckout")
        orch._git(self.repo, "worktree", "add", "-b", "legacy", str(legacy), self.base)
        config_dir = self.primary / ".quintet"
        config_dir.mkdir()
        (config_dir / "runtime.json").write_text('{"version":1,"main":{"harness":"pi"}}')
        (legacy / ".quintet").mkdir()
        (legacy / ".quintet/runtime.json").write_text('worker config must not be selected')
        env = dict(os.environ, XDG_STATE_HOME=os.path.join(self.tmp, "xdg-state"))
        del env["QUINTET_STATE_DIR"]
        brief = Path(self.tmp, "brief")
        brief.write_text("Add parser")
        code, task = self._rt_at(legacy / "src", "task", "submit", "--tid", "continuity", "--id", "parse",
                                 "--brief", brief, "--owned", "src/**", env=env)
        self.assertEqual(code, 0, task)
        self.assertEqual(task["base"]["branch"], "main")
        self.assertEqual(task["base"]["repo"], self.repo)
        prepared = self.primary / ".wt/continuity/parse"
        self.assertEqual(task["streams"]["parse"]["worktree"], str(prepared))
        for cwd in (self.primary, self.primary / "src", prepared / "src", legacy):
            self.assertEqual(self._rt_at(cwd, "task", "status", "continuity", env=env)[1]["task_id"], "continuity")
        code, status = self._rt_at(prepared, "task", "step", "continuity", env=env)
        self.assertEqual(code, 0, status)
        self.assertIn("CHECKOUT: %s (wt/continuity/parse)" % prepared, status["native_ready"][0]["brief"])
        self.assertTrue(Path(state.state_path(self.repo, env), "tasks/continuity/task.sqlite3").is_file())
        self.assertFalse(Path(state.state_path(str(legacy), env)).exists())
        for path in (prepared / "state", self.primary / ".wt/state", legacy / "state"):
            code, refused = self._rt_at(self.primary, "task", "step", "continuity",
                                       env=dict(env, QUINTET_STATE_DIR=str(path)))
            self.assertEqual(code, 2, refused)
            self.assertIn("runtime state", refused["error"])
            self.assertFalse(path.exists())

    def test_separate_git_directory_resolves_its_primary_ancestor(self):
        primary = Path(self.tmp, "separate")
        primary.mkdir()
        common = Path(self.tmp, "metadata")
        orch._git(primary, "init", "-q", "-b", "main", "--separate-git-dir", str(common))
        sha = orch._commit(primary, "file", "base", "initial")
        result = self._native("create", "stream", "--task", "separate", "--stream", "one", "--commit", sha, cwd=primary)
        self.assertEqual(result["worktree"], str(primary / ".wt/separate/one"))
        checkout = Path(result["worktree"])
        subdir = checkout / "subdir"
        subdir.mkdir()
        self.assertEqual(self._native("project", cwd=subdir), str(primary))
        verified = self._native("verify", "--path", checkout, "--commit", sha,
                                "--branch", result["branch"], cwd=subdir)
        self.assertEqual(result, verified)
        self.assertEqual(worktrees.default_worktree_root(subdir), str(primary / ".wt"))
        self.assertIn("/.wt/", (common / "info/exclude").read_text())
        unrelated = self.primary / "external"
        orch._git(primary, "worktree", "add", "-b", "outside", str(unrelated), sha)
        self.assertIn("cannot locate the primary checkout", self._native("project", cwd=unrelated, check=False))
        self.assertEqual(self._native("--repo", primary, "project", cwd=unrelated), str(primary))

    def test_reject_unsafe_ids_overlapping_roots_and_occupied_paths(self):
        for task, stream in (("..", "good"), ("foo/bar", "good"), ("good", "foo/bar"), ("good", ".GIT"),
                             ("good", "_integration"), ("good", ".review")):
            with self.subTest(task=task, stream=stream):
                self.assertIn("invalid", self._place(task, stream, check=False))
        path = self.primary / ".wt/collision/empty"
        path.mkdir(parents=True)
        self.assertIn("already exists", self._place("collision", "empty", check=False))
        external = Path(self.tmp, "outside")
        external.mkdir()
        link = self.primary / ".wt/collision/link"
        link.symlink_to(external)
        self.assertIn("symlink", self._place("collision", "link", check=False))
        path = self.primary / ".wt/file"
        path.write_text("keep")
        self.assertIn("not a directory", self._place("file", "stream", check=False))
        self.assertIn("invalid worktree path", self._place("test", "ok", "--root", str(external / "../wts"), check=False))
        self.assertIn("symlink", self._place("test", "ok", "--root", str(link / "wts"), check=False))
        checkout = self._place("test", "ok")
        nested = str(Path(checkout["worktree"]) / "new-root")
        self.assertIn("inside a linked checkout", self._place("other", "ok", "--root", nested, check=False))
        self.assertIn("overlaps a registered worktree", self._place("other", "ok", "--branch", checkout["branch"], check=False))
        orch._git(self.repo, "branch", "name-conflict/x", self.base)
        self.assertIn("conflicts with an existing branch", self._place("other", "ok", "--branch", "name-conflict", check=False))
        moved = Path(self.tmp, "moved")
        Path(checkout["worktree"]).rename(moved)
        self.assertIn("registered (possibly stale)", self._place("test", "ok", check=False))
        self.assertIn("stale linked worktree", self._native("verify", "--path", checkout["worktree"], "--commit",
                                                            self.base, "--branch", checkout["branch"], check=False))
        self.assertTrue((moved / ".git").is_file())
        self.assertEqual(list(external.iterdir()), [])

    def test_refuse_tracked_canonical_root_and_effective_negation(self):
        wt = self.primary / ".wt"
        wt.mkdir()
        (wt / "tracked").write_text("keep")
        orch._git(self.repo, "add", "-f", ".wt/tracked")
        self.assertIn("primary index", self._place("indexed", "a", check=False))
        orch._git(self.repo, "commit", "-qm", "track root")
        tracked = orch._git(self.repo, "rev-parse", "HEAD")
        orch._git(self.repo, "rm", "--cached", ".wt/tracked")
        self.assertIn("tracked in HEAD", self._place("head", "a", check=False))
        orch._git(self.repo, "commit", "-qm", "stop tracking root")
        self.assertIn("tracked in %s" % tracked, self._native("create", "review", "--task", "candidate",
                          "--stream", "a", "--attempt", "1", "--commit", tracked, check=False))
        (self.primary / ".gitignore").write_text("!/.wt/\n")
        self.assertIn("not effectively ignored", self._place("negated", "a", check=False))
        checkout = self._place("external", "a", "--root", os.path.join(self.tmp, "explicit"))
        self.assertEqual(checkout["worktree"], os.path.join(self.tmp, "explicit/external/a"))
        self.assertTrue((wt / "tracked").is_file())

    def test_parallel_submits_isolate_streams_and_reserve_task_id_across_state_directories(self):
        brief = Path(self.tmp, "brief")
        brief.write_text("parallel setup")

        def submit(tid, sid, state_dir):
            return subprocess.Popen([self.launcher, "task", "submit", "--tid", tid, "--id", sid,
                                     "--brief", brief, "--owned", sid + ".txt"], cwd=self.repo,
                                    env=dict(os.environ, QUINTET_STATE_DIR=os.path.join(self.tmp, state_dir)),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def result(proc):
            out, err = proc.communicate(timeout=20)
            self.assertEqual(err, "")
            return proc.returncode, json.loads(out)

        first, second = submit("one", "same", "one-state"), submit("two", "same", "two-state")
        for proc, tid in ((first, "one"), (second, "two")):
            rc, task = result(proc)
            self.assertEqual(rc, 0, task)
            self.assertEqual(task["streams"]["same"]["branch"], "wt/%s/same" % tid)
            self.assertEqual(task["streams"]["same"]["worktree"], str(self.primary / (".wt/%s/same" % tid)))
        left, right = submit("shared", "left", "left-state"), submit("shared", "right", "right-state")
        results = [result(left), result(right)]
        self.assertEqual(sorted(rc for rc, _ in results), [0, 2], results)
        self.assertIn("namespace is already reserved", next(doc["error"] for rc, doc in results if rc == 2))
        self.assertEqual(len(list((self.primary / ".wt/shared").iterdir())), 1)
        self.assertIn("/.wt/", (self.primary / ".git/info/exclude").read_text())

    def test_saved_external_root_retains_paths_for_review_and_integration(self):
        external = Path(self.tmp, "legacy-root")
        legacy = external / "pre-existing-a"
        legacy.parent.mkdir()
        orch._git(self.repo, "worktree", "add", "-b", "legacy-a", str(legacy), self.base)
        spec = self._spec({"id": "a", "write": ["a.txt"], "worktree": str(legacy)},
                          {"id": "b", "write": ["b.txt"], "depends": ["a"]}, worktree_root=str(external))
        rc, task = self.rt("task", "submit", "--spec", spec, "--tid", "external")
        self.assertEqual(rc, 0, task)
        self.assertEqual(task["streams"]["a"]["worktree"], str(legacy))
        self.assertEqual(task["streams"]["b"]["worktree"], str(external / "external/b"))
        tid = task["task_id"]
        for sid in ("a", "b"):
            self.assertEqual(self.rt("task", "step", tid)[0], 0)
            orch._commit(task["streams"][sid]["worktree"], sid + ".txt", sid, "implement " + sid)
            self.assertEqual(self.rt("task", "attach", tid, sid)[0], 0)
            rc, step = self.rt("task", "step", tid)
            self.assertEqual(rc, 0, step)
            review = step["native_ready"][0]
            if sid == "b":
                self.assertEqual(review["worktree"], str(external / "external/.review/b-2"))
                self.assertIn("detached at", review["brief"])
                task_store = recovery.TaskStore(os.path.join(self.state, "tasks", tid))
                doc = task_store.load_task(tid)
                old = doc["streams"][sid]["active_session"]
                old.pop("review_root")
                old.update(review_worktree=None, snap_path=None, dispatch_pending=True)
                doc["streams"][sid]["state"] = "vera_running"
                del doc["worktree_root_explicit"]
                task_store.save_task(tid, doc)
                rc, step = self.rt("task", "resume", tid)
                self.assertEqual(rc, 0, step)
                self.assertEqual(step["native_ready"][0]["worktree"], review["worktree"])
                doc = task_store.load_task(tid)
                doc["worktree_root_explicit"] = True
                task_store.save_task(tid, doc)
            self.assertEqual(self._attach_vera(tid, step, sid, "assert open(%r).read() == %r" % (sid + ".txt", sid))[0], 0)
        rc, landed = self.rt("task", "land", tid)
        self.assertEqual(rc, 0, landed)
        self.assertEqual(landed["integration"]["worktree"], str(external / "external/_integration"))
        self.assertFalse((self.primary / ".wt").exists())

    def test_unbound_legacy_allocations_default_to_canonical_without_moving_streams(self):
        old_subdir = str(self.primary / "src")
        for name, external, old_repo in (
            ("sibling", Path(self.tmp, ".quintet-worktrees"), self.repo),
            ("fallback", Path(self.tmp, "old-temp", "quintet-wt-" + state.digest(old_subdir)), old_subdir),
        ):
            with self.subTest(name=name):
                self._check_legacy_allocation(external, self.primary / ".wt", name, old_repo)

    def test_custom_legacy_root_stays_usable_with_tracked_wt(self):
        self.base = orch._commit(self.primary, ".wt/keep", "keep", "project-owned .wt")
        external = Path(self.tmp, "custom-root")
        self._check_legacy_allocation(external, external, "custom", self.repo)
        self.assertEqual((self.primary / ".wt/keep").read_text(), "keep")

    def _check_legacy_allocation(self, external, new_root, tid, old_repo):
        # Prepare streams in the external root, then persist the fields an older task recorded.
        spec = self._spec({"id": "a", "write": ["a.txt"]}, {"id": "b", "write": ["b.txt"], "depends": ["a"]},
                          worktree_root=str(external))
        rc, task = self.rt("task", "submit", "--spec", spec, "--tid", tid)
        self.assertEqual(rc, 0, task)
        tid = task["task_id"]
        task_store = recovery.TaskStore(os.path.join(self.state, "tasks", tid))
        doc = task_store.load_task(tid)
        del doc["worktree_root_explicit"]
        doc["repo"] = doc["base"]["repo"] = old_repo
        task_store.save_task(tid, doc)
        for sid in ("a", "b"):
            rc, step = self.rt("task", "step", tid)
            self.assertEqual(rc, 0, step)
            path = external / tid / sid
            self.assertEqual(step["streams"][sid]["worktree"], str(path))
            orch._commit(path, sid + ".txt", sid, "implement " + sid)
            self.assertEqual(self.rt("task", "attach", tid, sid)[0], 0)
            rc, step = self.rt("task", "step", tid)
            self.assertEqual(rc, 0, step)
            if sid == "b":
                self.assertEqual(step["native_ready"][0]["worktree"], str(new_root / tid / ".review/b-2"))
            self.assertEqual(self._attach_vera(tid, step, sid, "assert open(%r).read() == %r" % (sid + ".txt", sid))[0], 0)
        rc, prepared = self.rt("task", "land", tid)
        self.assertEqual(rc, 0, prepared)
        self.assertEqual(prepared["integration"]["worktree"], str(new_root / tid / "_integration"))
        self.assertEqual(task_store.load_task(tid)["worktree_root"], str(external))
        self.assertTrue((external / tid / "b/.git").is_file())

    def test_submission_can_recover_its_own_prepared_stream(self):
        spec = self._spec({"id": "a", "write": ["a.txt"]}, {"id": "b", "write": ["b.txt"]})
        add = worktrees.placement_rules.Placement.add

        def fail_second(placement, path, *args, **kwargs):
            if path.endswith("/b"):
                raise RuntimeError("interrupted before second checkout")
            return add(placement, path, *args, **kwargs)

        with mock.patch.object(worktrees.placement_rules.Placement, "add", new=fail_second):
            self.assertEqual(self.rt("task", "submit", "--spec", spec, "--tid", "resume-submit")[0], 1)
        original = self.primary / ".wt/resume-submit/a"
        self.assertTrue(original.is_dir())
        rc, resumed = self.rt("task", "submit", "--spec", spec, "--tid", "resume-submit")
        self.assertEqual(rc, 0, resumed)
        self.assertEqual(resumed["streams"]["a"]["worktree"], str(original))
        self.assertTrue((self.primary / ".wt/resume-submit/b/.git").is_file())

    def test_cleanup_preserves_ignored_files_and_resumes_after_git_removal(self):
        spec = self._spec({"id": "a", "write": ["a.txt"]}, verify=False)
        rc, task = self.rt("task", "submit", "--spec", spec, "--tid", "tidy")
        self.assertEqual(rc, 0, task)
        cwd = Path(task["streams"]["a"]["worktree"])
        tid = task["task_id"]
        self.assertEqual(self.rt("task", "step", tid)[0], 0)
        sha = orch._commit(cwd, "a.txt", "a", "implement")
        self.assertEqual(self.rt("task", "attach", tid, "a")[0], 0)
        common = str(self.primary / ".git")
        lease = supervisor._worktree_lease(common, cwd, "test-writer")
        try:
            rc, landed = self.rt("task", "land", tid, "--cleanup")
            self.assertEqual(rc, 0, landed)
            self.assertIn("lease", landed["streams"]["a"]["cleanup_error"])
            self.assertIn("test-writer", landed["streams"]["a"]["cleanup_error"])
            self.assertFalse(landed["streams"]["a"]["cleaned_up"])
            self.assertEqual(orch._git(cwd, "rev-parse", "HEAD"), sha)
        finally:
            os.close(lease)
        exclude = self.primary / ".git/info/exclude"
        with exclude.open("a") as handle:
            handle.write("/ignored.log\n")
        ignored = cwd / "ignored.log"
        ignored.write_text("preserve me")
        rc, landed = self.rt("task", "land", tid, "--cleanup")
        self.assertEqual(rc, 0, landed)
        self.assertIn("untracked or ignored", landed["streams"]["a"]["cleanup_error"])
        self.assertEqual(ignored.read_text(), "preserve me")
        ignored.unlink()
        moved = orch._commit(cwd, "a.txt", "later", "new work")
        removed, reason = worktrees.remove_worktree(self.repo, str(cwd), landed["streams"]["a"]["ref"], sha,
                                                    lambda info: self.fail("moved ref reached cleanup"))
        self.assertFalse(removed)
        self.assertIn("branch no longer matches", reason)
        self.assertEqual(orch._git(cwd, "rev-parse", "HEAD"), moved)
        orch._git(cwd, "reset", "--keep", sha)
        remove = worktrees.remove_worktree

        class Interrupted(BaseException):
            pass

        def crash_after_removal(*args):
            self.assertEqual(remove(*args), (True, ""))
            raise Interrupted()

        with mock.patch.object(worktrees, "remove_worktree", side_effect=crash_after_removal):
            with self.assertRaises(Interrupted):
                self.rt("task", "land", tid, "--cleanup")
        self.assertFalse(cwd.exists())
        rc, resumed = self.rt("task", "resume", tid)
        self.assertEqual(rc, 0, resumed)
        self.assertEqual(resumed["status"], "landed")
        self.assertTrue(resumed["streams"]["a"]["cleaned_up"])
        self.assertEqual(orch._git(self.repo, "rev-parse", task["streams"]["a"]["branch"]), sha)
        self.assertEqual(orch._git(self.repo, "rev-parse", "main"), self.base)
