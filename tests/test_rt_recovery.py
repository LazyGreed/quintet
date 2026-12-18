import os
from unittest import mock

import test_rt_orchestrator as orch
from quintet_rt import gates, recovery, worktrees


class RecoveryTests(orch.core.Base):
    _init_project_repo = orch.OrchestratorE2ETests._init_project_repo
    _submit_native_task = orch.OrchestratorE2ETests._submit_native_task
    _verify_native_task = orch.OrchestratorE2ETests._verify_native_task
    _attach_vera = orch.OrchestratorE2ETests._attach_vera
    _verified_native_pair = orch.OrchestratorE2ETests._verified_native_pair
    _attach_join = orch.OrchestratorE2ETests._attach_join

    def _task_store(self, task):
        return recovery.TaskStore(os.path.join(self.state, 'tasks', task['task_id']))

    def _fast(self, name, repo=None, base=None):
        if repo is None:
            repo, base = self._init_project_repo(name=name)
        task = self._submit_native_task(repo, base, [{'id': 'a', 'write': ['a.txt'], 'brief': 'Add a.txt'}])
        return repo, base, self._verify_native_task(task)

    def test_real_create_error_is_baselined_then_blocks_before_retry_git(self):
        repo, base, task = self._fast('create')
        tid = task['task_id']
        branch = task['integration_branch']
        orch._git(repo, 'branch', branch, base)
        real_create = worktrees.create_integration_worktree
        observed = []

        def check_reservation(*args):
            scope = self._task_store(task).recovery_status()['scopes'].get('integration')
            observed.append(scope['pending_attempt'] if scope else None)
            return real_create(*args)

        with mock.patch.object(worktrees, 'create_integration_worktree', side_effect=check_reservation):
            for retry in (False, True, True):
                args = ('retry', tid, 'integration', '--evidence', 'check branch collision') if retry else ('land', tid)
                rc, result = self.rt('task', *args)
                self.assertEqual(rc, 3 if len(observed) == 3 else 1, result)
                self.assertEqual(result['integration']['status'], 'FAIL')
                self.assertIn('branch changed', result['integration']['last_error'])
                self.assertFalse(result['approval_required_for_target_merge'])
            rc, blocked = self.rt('task', 'land', tid)
            self.assertEqual(rc, 3, blocked)
        self.assertEqual(observed, [None, 1, 2])
        _, status = self.rt('task', 'status', tid)
        self.assertEqual(status['status'], 'blocked')
        self.assertEqual(status['recovery']['scopes']['integration']['state'], 'change_strategy')
        self.assertEqual(orch._git(repo, 'rev-parse', branch), base)

    def test_merge_error_consumes_only_reserved_attempt_and_stops_at_limit(self):
        _, base, task = self._verified_native_pair('merge')
        tid = task['task_id']
        tstore = self._task_store(task)
        doc = tstore.load_task(tid)
        doc['retry_limit'] = 1
        tstore.save_task(tid, doc)
        real_git = worktrees.git
        calls = []

        def fail_merge(cwd, *args, **kwargs):
            if args[0] == 'write-tree':
                calls.append(tstore.recovery_status()['scopes'].get('integration', {}).get('pending_attempt'))
                return real_git(cwd, 'write-tree', '--invalid-option', **kwargs)
            return real_git(cwd, *args, **kwargs)

        with mock.patch.object(worktrees, 'git', side_effect=fail_merge):
            rc, failed = self.rt('task', 'land', tid)
            self.assertEqual(rc, 1, failed)
            self.assertIn('merge failed', failed['integration']['last_error'])
            self.assertEqual(failed['integration']['head'], base)
            rc, stopped = self.rt('task', 'retry', tid, 'integration', '--evidence', 'reviewed merge inputs')
            self.assertEqual(rc, 3, stopped)
            self.assertEqual(stopped['recovery']['scopes']['integration']['reason'], 'limit_reached')
            rc, _ = self.rt('task', 'land', tid)
            self.assertEqual(rc, 3)
        self.assertEqual(calls, [None, 1])
        self.assertEqual([r['status'] for r in tstore.attempts('integration')], ['failed', 'failed'])

    def test_fast_gate_rejects_stale_base_and_review_bindings(self):
        for change in ('base moved', 'wrong review branch', 'wrong review base', 'reviewed ref moved'):
            with self.subTest(change=change):
                repo, base, task = self._fast(change)
                tid = task['task_id']
                tstore = self._task_store(task)
                doc = tstore.load_task(tid)
                stream = doc['streams']['a']
                if change == 'base moved':
                    orch._commit(repo, 'target.txt', 'target', 'move target tip')
                elif change == 'wrong review branch':
                    stream['verdict_ref'] = 'wrong@' + stream['head']
                elif change == 'wrong review base':
                    stream['verdict_base'] = stream['head']
                else:
                    orch._commit(stream['worktree'], 'a.txt', 'moved', 'move reviewed tip')
                tstore.save_task(tid, doc)
                rc, result = self.rt('task', 'land', tid)
                self.assertEqual(rc, 1, result)
                _, result = self.rt('task', 'status', tid)
                self.assertFalse(result['approval_required_for_target_merge'])
                self.assertNotIn(task['integration_branch'], orch._git(repo, 'branch', '--list'))
                self.assertEqual(base, doc['base']['sha'])

    def test_fast_gate_rechecks_all_commits_even_with_persisted_pass(self):
        for change in ('reverted foreign path', 'merge', 'empty net'):
            with self.subTest(change=change):
                repo, base, task = self._fast(change)
                tid = task['task_id']
                tstore = self._task_store(task)
                doc = tstore.load_task(tid)
                stream = doc['streams']['a']
                cwd = stream['worktree']
                if change == 'reverted foreign path':
                    orch._commit(cwd, 'foreign.txt', 'temporary', 'introduce foreign path')
                    orch._git(cwd, 'rm', 'foreign.txt')
                    orch._git(cwd, 'commit', '-m', 'remove foreign path')
                    expected = 'ownership check failed at commit'
                elif change == 'merge':
                    tree = orch._git(cwd, 'rev-parse', 'HEAD^{tree}')
                    merged = orch._git(cwd, 'commit-tree', tree, '-p', 'HEAD', '-p', base, '-m', 'merge')
                    orch._git(cwd, 'reset', '--hard', merged)
                    expected = 'linear history'
                else:
                    orch._git(cwd, 'rm', 'a.txt')
                    orch._git(cwd, 'commit', '-m', 'cancel the stream patch')
                    expected = 'no changed paths'
                info = worktrees.checkout_info(cwd)
                stream.update(ref=info['ref'], head=info['head'], verdict_ref=info['ref'])
                tstore.save_task(tid, doc)
                rc, failed = self.rt('task', 'land', tid)
                self.assertEqual(rc, 1, failed)
                self.assertIn(expected, failed['integration']['last_error'])
                self.assertNotIn(task['integration_branch'], orch._git(repo, 'branch', '--list'))

    def test_strictness_checks_stream_review_and_final_integration(self):
        repo, base = self._init_project_repo(name='hidden')
        task = self._submit_native_task(repo, base, [{'id': 'a', 'write': ['a.txt'], 'brief': 'a'}])
        tid, cwd = task['task_id'], task['streams']['a']['worktree']
        self.assertEqual(self.rt('task', 'step', tid)[0], 0)
        orch._commit(cwd, 'a.txt', 'a', 'implement')
        self.assertEqual(self.rt('task', 'attach', tid, 'a')[0], 0)
        _, review = self.rt('task', 'step', tid)
        orch._git(cwd, 'update-index', '--assume-unchanged', 'a.txt')
        rc, failed = self._attach_vera(tid, review, 'a', 'assert open("a.txt").read() == "a"')
        self.assertEqual(rc, 1, failed)
        self.assertIn('assume-unchanged', failed['streams']['a']['last_error'])
        orch._git(cwd, 'update-index', '--no-assume-unchanged', 'a.txt')

        _, _, ready = self._fast('before-apply')
        stream = ready['streams']['a']
        original = worktrees.integration_candidate

        def hide_path(*args):
            head = original(*args)
            orch._git(stream['worktree'], 'update-index', '--skip-worktree', 'a.txt')
            return head

        with mock.patch.object(worktrees, 'integration_candidate', side_effect=hide_path):
            rc, failed = self.rt('task', 'land', ready['task_id'])
        self.assertEqual(rc, 1, failed)
        self.assertIn('skip-worktree', failed['integration']['last_error'])
        self.assertEqual(failed['integration']['head'], ready['base']['sha'])

    def test_head_gitlink_detected_with_staged_deletion_and_non_directory(self):
        repo, base = self._init_project_repo(name='gitlink')
        path = os.path.join(repo, 'modules', 'sub\rmodule')
        rel = os.path.relpath(path, repo)
        orch._git(repo, 'update-index', '--add', '--cacheinfo', '160000,%s,%s' % (base, rel))
        orch._git(repo, 'commit', '-m', 'add gitlink')
        script = gates.find_script('check-ownership.sh', quintet_root=orch.core.ROOT)
        os.makedirs(path)
        gates.require_clean_checkout(script, worktrees.checkout_info(repo))
        os.chmod(path, 0)
        try:
            if not os.access(path, os.R_OK | os.X_OK):
                with self.assertRaisesRegex(RuntimeError, 'populated or unreadable submodule path'):
                    gates.require_clean_checkout(script, worktrees.checkout_info(repo, check_status=False))
        finally:
            os.chmod(path, 0o755)
        with open(os.path.join(path, '.untracked'), 'w') as f:
            f.write('operator file')
        orch._git(repo, 'update-index', '--force-remove', '--', rel)
        with self.assertRaisesRegex(RuntimeError, 'populated or unreadable submodule path'):
            gates.require_clean_checkout(script, worktrees.checkout_info(repo))
        os.unlink(os.path.join(path, '.untracked'))
        os.rmdir(path)
        os.symlink('missing', path)
        with self.assertRaisesRegex(RuntimeError, 'populated or unreadable submodule path'):
            gates.require_clean_checkout(script, worktrees.checkout_info(repo))
        os.unlink(path)
        with open(path, 'w') as f:
            f.write('operator file')
        with self.assertRaisesRegex(RuntimeError, 'populated or unreadable submodule path'):
            gates.require_clean_checkout(script, worktrees.checkout_info(repo))

    def test_landed_integration_and_combined_snapshot_require_strict_cleanliness(self):
        _, base, task = self._verified_native_pair('combined-cleanliness')
        tid = task['task_id']
        rc, prepared = self.rt('task', 'land', tid)
        self.assertEqual(rc, 0, prepared)
        integration = prepared['integration']
        cwd = integration['worktree']
        orch._git(cwd, 'update-index', '--skip-worktree', 'a.txt')
        rc, result = self._attach_join(tid, integration, base)
        self.assertNotEqual(rc, 0, result)
        _, failed = self.rt('task', 'status', tid)
        self.assertEqual(failed['integration']['status'], 'FAIL')
        self.assertIn('skip-worktree', failed['integration']['last_error'])
        orch._git(cwd, 'update-index', '--no-skip-worktree', 'a.txt')
        self.assertEqual(self.rt('task', 'retry', tid, 'integration', '--evidence', 'cleared hidden bit')[0], 0)
        rc, landed = self._attach_join(tid, integration, base)
        self.assertEqual(rc, 0, landed)
        orch._git(cwd, 'update-index', '--assume-unchanged', 'b.txt')
        _, invalidated = self.rt('task', 'status', tid)
        self.assertFalse(invalidated['approval_required_for_target_merge'])
        self.assertEqual(invalidated['integration']['status'], 'FAIL')

    def test_terminal_claim_does_not_false_block_disjoint_active_writer_in_same_worktree(self):
        from quintet_rt import events, policy, state, supervisor, supervisor_leases
        _, wt1, _ = self.git_worktrees()
        common = policy.git_dirs(wt1)[1]
        store = state.Store(self.state)
        old_sid = "20261218T000000-old001"
        store.create(old_sid, {
            "id": old_sid, "role": "felix", "access": "write", "stream": "s1", "harness": "codex",
            "model": None, "effort": None, "account": None, "permissions": "role",
            "cwd": wt1, "owned_paths": ["src/a.py"], "timeout": 30, "resume_of": None,
            "resume_id": None, "native_session_id": None, "supervisor": None,
            "child_pid": None, "status": "completed", "git": None,
            "notify_sock": os.path.join(self.tmp, "n.sock"),
            "created_at": events.now(), "started_at": events.now(), "finished_at": events.now(),
            "operation": None,
        }, "done")
        claim_path = supervisor.claim_owned(common, old_sid, self.state, ["src/a.py"], wt1)
        active_fd = supervisor_leases._worktree_lease(common, wt1, "20261218T000001-act002")
        try:
            with supervisor.claim_guard(common):
                supervisor._owned_conflict(store, "20261218T000002-new003", ["src/a.py"], common)
        finally:
            os.close(active_fd)
        self.assertFalse(os.path.exists(claim_path))

    def test_strategy_and_replan_do_not_brick_task_sqlite(self):
        repo, base, task = self._fast('strategy-replan')
        tid = task['task_id']
        tstore = self._task_store(task)

        # Calling strategy prematurely must fail cleanly without poisoning task.sqlite3.
        rc, bad_strat = self.rt('task', 'strategy', tid, 'a', '--evidence', 'too early')
        self.assertEqual(rc, 3, bad_strat)
        rc, st_ok = self.rt('task', 'status', tid)
        self.assertEqual(rc, 0, st_ok)

        # Pre-commit outbox validation rejects disallowed methods before SQLite commit.
        doc = tstore.load_task(tid)
        with self.assertRaises(recovery.RecoveryBlocked):
            with tstore.publish(doc):
                doc['recovery_outbox'] = {'id': 'bad-id', 'effects': [('evil_method', ['a'], {})]}
        self.assertNotIn('recovery_outbox', tstore.load_task(tid))
        rc, st_ok2 = self.rt('task', 'status', tid)
        self.assertEqual(rc, 0, st_ok2)

        # Drive stream 'a' into stagnation (change_strategy) and verify `task strategy` succeeds
        # and subsequent commands on the same task.sqlite3 keep working.
        tstore.record_failure('a', 'initial fail', ['test:fail'])
        for i in (1, 2):
            att, _ = tstore.begin_recovery_attempt('a', 'edit', 'try %d' % i, None, 'felix', 'felix', None, base)
            tstore.record_failure('a', 'still failing %d' % i, ['test:fail'])
            tstore.update_attempt('a', att, 'failed', detail='still failing')
        self.assertEqual(tstore.recovery_status()['scopes']['a']['state'], 'change_strategy')

        rc, strat_res = self.rt('task', 'strategy', tid, 'a', '--evidence', 'switched approach per Nora')
        self.assertEqual(rc, 0, strat_res)
        self.assertEqual(strat_res['recovery']['scopes']['a']['state'], 'ready')
        # Subsequent command on the same task.sqlite3 must NOT be bricked.
        rc, after_strat = self.rt('task', 'status', tid)
        self.assertEqual(rc, 0, after_strat)
        self.assertEqual(after_strat['recovery']['scopes']['a']['state'], 'ready')

        # Drive scope into replan state (assumption invalidated) and verify `task replan` succeeds
        # and subsequent commands on the same task.sqlite3 keep working.
        att, _ = tstore.begin_recovery_attempt('a', 'edit', 'try 3', None, 'felix', 'felix', None, base)
        tstore.record_failure('a', 'assumption broken', ['arch:mismatch'], assumption=True)
        tstore.update_attempt('a', att, 'failed', detail='assumption broken')
        self.assertEqual(tstore.recovery_status()['scopes']['a']['state'], 'replan')

        rc, replan_res = self.rt('task', 'replan', tid, 'a', '--evidence', 'updated architecture plan')
        self.assertEqual(rc, 0, replan_res)
        self.assertEqual(replan_res['recovery']['scopes']['a']['state'], 'ready')
        rc, after_replan = self.rt('task', 'status', tid)
        self.assertEqual(rc, 0, after_replan)
        self.assertEqual(after_replan['recovery']['scopes']['a']['state'], 'ready')
