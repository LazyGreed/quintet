import json
import os
import subprocess
import sys
from unittest import mock

import test_rt_orchestrator as orch
from quintet_rt import dag, recovery, state, supervisor, worktrees


class Interrupted(BaseException):
    pass


class CrashTests(orch.core.Base):
    _init_project_repo = orch.OrchestratorE2ETests._init_project_repo
    _submit_native_task = orch.OrchestratorE2ETests._submit_native_task
    _verify_native_task = orch.OrchestratorE2ETests._verify_native_task
    _attach_vera = orch.OrchestratorE2ETests._attach_vera
    _verified_native_pair = orch.OrchestratorE2ETests._verified_native_pair
    _attach_join = orch.OrchestratorE2ETests._attach_join

    def _task_store(self, tid):
        return recovery.TaskStore(os.path.join(self.state, 'tasks', tid))

    def _fault_after(self, cls, method, selected):
        original = getattr(cls, method)

        def interrupt(*args, **kwargs):
            result = original(*args, **kwargs)
            if selected(*args, **kwargs):
                raise Interrupted(method)
            return result

        return mock.patch.object(cls, method, new=interrupt)

    def test_resume_after_process_exit_at_git_create(self):
        _, base, task = self._verified_native_pair('process-exit')
        tid = task['task_id']
        code = '''
import os, sys
from quintet_rt import cli, worktrees
original = worktrees.create_integration_worktree
def crash_after_create(*args, **kwargs):
    original(*args, **kwargs)
    os._exit(81)
worktrees.create_integration_worktree = crash_after_create
sys.exit(cli.main(sys.argv[1:]))
'''
        env = dict(os.environ, PYTHONPATH=os.path.join(orch.core.ROOT, 'runtime'))
        r = subprocess.run([sys.executable, '-B', '-c', code, '--project', self.project, 'task', 'land', tid], env=env)
        self.assertEqual(r.returncode, 81)
        _, status = self.rt('task', 'status', tid)
        self.assertEqual(status['status'], 'assembling')
        self.assertIsNone(status['integration']['head'])
        self.assertFalse(status['approval_required_for_target_merge'])
        self.assertEqual(orch._git(status['integration']['worktree'], 'rev-parse', 'HEAD'), base)
        rc, resumed = self.rt('task', 'resume', tid)
        self.assertEqual(rc, 0, resumed)
        self.assertEqual(resumed['status'], 'awaiting_combined')
        self.assertEqual(len(self._task_store(tid).attempts('integration')), 1)
        self.assertEqual(self._attach_join(tid, resumed['integration'], base)[1]['status'], 'landed')

    def test_integration_retry_recovers_one_reservation_and_one_verdict(self):
        _, base, task = self._verified_native_pair('retry-verdict')
        tid = task['task_id']
        with mock.patch.object(worktrees, 'apply_integration_candidate', side_effect=RuntimeError('first assembly failed')):
            self.assertEqual(self.rt('task', 'land', tid)[0], 1)
        with self._fault_after(recovery.TaskStore, '_run_recovery',
                               lambda store, *args: args[:2] == ('begin', 'integration')):
            with self.assertRaises(Interrupted):
                self.rt('task', 'retry', tid, 'integration', '--evidence', 'Git is available again')
        _, pending = self.rt('task', 'status', tid)
        scope = pending['recovery']['scopes']['integration']
        self.assertEqual((pending['status'], scope['used'], scope['pending_attempt']), ('assembling', 1, 1))
        with mock.patch.object(worktrees, 'integration_candidate', wraps=worktrees.integration_candidate) as plan:
            rc, prepared = self.rt('task', 'resume', tid)
        plan.assert_called_once()
        self.assertTrue(plan.call_args.args[3].endswith('/integration/2'))
        self.assertEqual(rc, 0, prepared)
        self.assertEqual(prepared['status'], 'awaiting_combined')
        with self._fault_after(recovery.TaskStore, '_run_recovery',
                               lambda store, *args: args[:2] == ('finish', 'integration')):
            with self.assertRaises(Interrupted):
                self._attach_join(tid, prepared['integration'], base)
        for cmd in ('status', 'resume', 'land'):
            rc, landed = self.rt('task', cmd, tid)
            self.assertEqual(rc, 0, landed)
            self.assertEqual(landed['status'], 'landed')
            self.assertTrue(landed['approval_required_for_target_merge'])
            scope = landed['recovery']['scopes']['integration']
            self.assertEqual([event['action'] for event in scope['history']], ['baseline', 'begin', 'finish'])
            self.assertEqual(scope['history'][-1]['result'], 'pass')
        rows = self._task_store(tid).attempts('integration')
        self.assertEqual([(r['status'], r['ledger_attempt']) for r in rows], [('failed', None), ('completed', 1)])

    def test_retry_checks_applied_candidate_after_transient_cleanliness_failure(self):
        for external_reset in (False, True):
            with self.subTest(external_reset=external_reset):
                repo, base, task = self._verified_native_pair('dirty-after-apply-%s' % external_reset)
                tid = task['task_id']
                tstore = self._task_store(tid)
                apply = worktrees.apply_integration_candidate

                def hide_path(cwd, candidate, *args):
                    apply(cwd, candidate, *args)
                    orch._git(cwd, 'update-index', '--skip-worktree', 'a.txt')

                with mock.patch.object(worktrees, 'apply_integration_candidate', side_effect=hide_path) as applied:
                    rc, failed = self.rt('task', 'land', tid)
                self.assertEqual(rc, 1, failed)
                self.assertIn('skip-worktree', failed['integration']['last_error'])
                self.assertEqual(failed['integration']['head'], base)
                self.assertFalse(failed['approval_required_for_target_merge'])
                cwd = failed['integration']['worktree']
                candidate = orch._git(cwd, 'rev-parse', 'HEAD')
                self.assertNotEqual(candidate, base)
                applied.assert_called_once()
                orch._git(cwd, 'update-index', '--no-skip-worktree', 'a.txt')
                if external_reset:
                    orch._git(cwd, 'reset', '--keep', base)
                    orch._git(cwd, 'reset', '--keep', candidate)
                logs = worktrees.assembly_reflogs(cwd, failed['integration']['branch'])
                check = dag._check_integration_checkout

                def check_reservation(doc):
                    scope = tstore.recovery_status()['scopes']['integration']
                    self.assertEqual((scope['used'], scope['pending_attempt']), (1, 1))
                    return check(doc)

                with mock.patch.object(worktrees, 'apply_integration_candidate') as apply_again, \
                        mock.patch.object(worktrees, 'integration_candidate') as plan_again, \
                        mock.patch.object(dag, '_check_integration_checkout', side_effect=check_reservation):
                    rc, retried = self.rt('task', 'retry', tid, 'integration', '--evidence', 'cleared hidden bit')
                apply_again.assert_not_called()
                plan_again.assert_not_called()
                self.assertEqual(worktrees.assembly_reflogs(cwd, failed['integration']['branch']), logs)
                self.assertEqual(orch._git(repo, 'rev-parse', 'main'), base)
                self.assertEqual(retried['recovery']['scopes']['integration']['used'], 1)
                self.assertFalse(retried['approval_required_for_target_merge'])
                if external_reset:
                    self.assertEqual(rc, 1, retried)
                    self.assertIn('changed during interrupted assembly', retried['integration']['last_error'])
                    self.assertEqual(retried['integration']['head'], base)
                    state_after_retry = 'failed'
                else:
                    self.assertEqual(rc, 0, retried)
                    self.assertEqual(retried['status'], 'awaiting_combined')
                    self.assertEqual(retried['integration']['head'], candidate)
                    self.assertEqual(self._attach_join(tid, retried['integration'], base)[1]['status'], 'landed')
                    state_after_retry = 'completed'
                self.assertEqual([(r['status'], r['ledger_attempt']) for r in tstore.attempts('integration')],
                                 [('failed', None), (state_after_retry, 1)])

    def test_upgrade_legacy_assembly_intent_before_and_after_git_merge(self):
        for merged in (False, True):
            with self.subTest(merged=merged):
                repo, base, task = self._verified_native_pair('legacy-assembly-%s' % merged)
                tid = task['task_id']
                tstore = self._task_store(tid)
                doc = tstore.load_task(tid)
                cwd = os.path.join(doc['worktree_root'], tid, '_integration')
                branch = doc['integration_branch']
                orch._git(repo, 'worktree', 'add', '-b', branch, cwd, base)
                # Populate the task fields saved by a632cf9 immediately before merge_streams.
                inputs = {sid: doc['streams'][sid]['ref'] for sid in doc['order']}
                doc['integration'] = dict(worktrees.checkout_info(cwd), status='assembling', input_refs={},
                                          assembly_inputs=inputs)
                tstore.save_task(tid, doc)
                if merged:
                    heads = [doc['streams'][sid]['head'] for sid in doc['order']]
                    orch._git(cwd, 'merge', '--no-ff', '--no-overwrite-ignore', '-m',
                              'Integrate streams: ' + ', '.join(doc['order']), *heads)
                    legacy_head = orch._git(cwd, 'rev-parse', 'HEAD')
                    _, failed = self.rt('task', 'status', tid)
                    self.assertEqual(failed['integration']['status'], 'FAIL')
                    self.assertIn('legacy integration assembly', failed['integration']['last_error'])
                    self.assertIn(doc['integration']['ref'], failed['integration']['last_error'])
                    self.assertEqual(failed['integration']['assembly_inputs'], inputs)
                    self.assertEqual(failed['integration']['head'], base)
                    self.assertFalse(failed['approval_required_for_target_merge'])
                    self.assertEqual(orch._git(cwd, 'rev-parse', 'HEAD'), legacy_head)
                    self.assertEqual(failed['recovery']['scopes']['integration']['used'], 0)
                    orch._git(cwd, 'reset', '--keep', base)
                    rc, prepared = self.rt('task', 'retry', tid, 'integration', '--evidence', 'restored recorded ref')
                    self.assertEqual(prepared['recovery']['scopes']['integration']['pending_attempt'], 1)
                else:
                    rc, prepared = self.rt('task', 'resume', tid)
                self.assertEqual(rc, 0, prepared)
                self.assertEqual(prepared['status'], 'awaiting_combined')
                self.assertNotIn('assembly_inputs', prepared['integration'])
                self.assertEqual(prepared['integration']['input_refs'], inputs)
                self.assertEqual(orch._git(repo, 'rev-parse', 'main'), base)
                self.assertEqual(self._attach_join(tid, prepared['integration'], base)[1]['status'], 'landed')
                rows = tstore.attempts('integration')
                self.assertEqual([(r['status'], r['ledger_attempt']) for r in rows],
                                 [('completed', 1 if merged else None)])

    def test_native_verdict_replays_when_task_commit_precedes_ledger(self):
        _, base, task = self._verified_native_pair('stored-verdict')
        tid = task['task_id']
        with mock.patch.object(worktrees, 'integration_candidate', side_effect=RuntimeError('first merge failed')):
            self.assertEqual(self.rt('task', 'land', tid)[0], 1)
        rc, prepared = self.rt('task', 'land', tid)
        self.assertEqual(rc, 0, prepared)
        with self._fault_after(recovery.TaskStore, 'save_task',
                               lambda store, task_id, doc: doc.get('recovery_outbox') and doc['integration']['status'] == 'PASS'):
            with self.assertRaises(Interrupted):
                self._attach_join(tid, prepared['integration'], base)
        self.assertEqual(self._task_store(tid).recovery_status()['scopes']['integration']['state'], 'in_flight')
        rc, landed = self.rt('task', 'resume', tid)
        self.assertEqual(rc, 0, landed)
        self.assertEqual(landed['status'], 'landed')
        self.assertEqual(landed['recovery']['scopes']['integration']['state'], 'complete')

    def test_resume_harvests_recorded_native_attachments(self):
        repo, base = self._init_project_repo(name='native-attachment')
        task = self._submit_native_task(repo, base, [{'id': 'a', 'write': ['a.txt'], 'brief': 'add a'}])
        tid, cwd = task['task_id'], task['streams']['a']['worktree']
        self.assertEqual(self.rt('task', 'step', tid)[0], 0)
        tip = orch._commit(cwd, 'a.txt', 'a', 'implement')
        with self._fault_after(recovery.TaskStore, 'save_task', lambda store, task_id, doc:
                               (doc['streams']['a'].get('active_session') or {}).get('attachment')):
            with self.assertRaises(Interrupted):
                self.rt('task', 'attach', tid, 'a')
        rc, resumed = self.rt('task', 'resume', tid)
        self.assertEqual(rc, 0, resumed)
        self.assertEqual(resumed['streams']['a']['state'], 'felix_done')
        self.assertEqual(resumed['streams']['a']['head'], tip)
        _, review = self.rt('task', 'step', tid)
        with self._fault_after(recovery.TaskStore, 'save_task', lambda store, task_id, doc:
                               (doc['streams']['a'].get('active_session') or {}).get('attachment')):
            with self.assertRaises(Interrupted):
                self._attach_vera(tid, review, 'a', 'assert open("a.txt").read() == "a"')
        rc, verified = self.rt('task', 'resume', tid)
        self.assertEqual(rc, 0, verified)
        self.assertEqual(verified['status'], 'verified')
        self.assertEqual(verified['streams']['a']['verdict_ref'], verified['streams']['a']['ref'])
        self.assertEqual([(r['stage'], r['status']) for r in self._task_store(tid).attempts('a')],
                         [('felix', 'completed'), ('vera', 'completed')])

    def test_resume_combined_verdict_recorded_before_validation(self):
        _, base, task = self._verified_native_pair('pending-join')
        tid = task['task_id']
        rc, prepared = self.rt('task', 'land', tid)
        self.assertEqual(rc, 0, prepared)
        with self._fault_after(recovery.TaskStore, 'save_task',
                               lambda store, task_id, doc: 'pending_verdict' in doc['integration']):
            with self.assertRaises(Interrupted):
                self._attach_join(tid, prepared['integration'], base)
        rc, landed = self.rt('task', 'resume', tid)
        self.assertEqual(rc, 0, landed)
        self.assertEqual(landed['status'], 'landed')
        self.assertNotIn('pending_verdict', landed['integration'])
        rc, repeated = self._attach_join(tid, prepared['integration'], base)
        self.assertEqual(rc, 0, repeated)
        self.assertEqual(len(self._task_store(tid).attempts('integration')), 1)

    @orch.core.needs_bwrap
    def test_runtime_retry_resumes_each_dispatch_boundary_with_same_session(self):
        for boundary in ('intent', 'binding', 'begin', 'prompt', 'session metadata', 'spawn'):
            with self.subTest(boundary=boundary):
                self.default_config()
                repo, base = self._init_project_repo(name='runtime-' + boundary)
                brief = os.path.join(self.tmp, 'brief.txt')
                with open(brief, 'w') as f:
                    f.write(orch._fake_commit_brief({'a.txt': 'a'}, 'implement'))
                rc, task = self.rt('task', 'submit', '--repo', repo, '--base', 'main@' + base, '--brief', brief,
                                   '--owned', 'a.txt', '--no-verify')
                self.assertEqual(rc, 0, task)
                tid = task['task_id']
                self.assertEqual(self.rt('task', 'retry', tid, 'a', '--evidence', 'reserve a test retry')[0], 0)
                if boundary == 'intent':
                    fault = self._fault_after(recovery.TaskStore, 'save_task', lambda store, task_id, doc:
                                              (doc['streams']['a'].get('active_session') or {}).get('dispatch_pending'))
                elif boundary == 'binding':
                    fault = self._fault_after(recovery.TaskStore, 'record_attempt', lambda *args, **kwargs: True)
                elif boundary == 'begin':
                    fault = self._fault_after(recovery.TaskStore, '_run_recovery',
                                              lambda store, *args: args[:2] == ('begin', 'a'))
                elif boundary == 'prompt':
                    fault = self._fault_after(state.os, 'replace',
                                              lambda src, dest: str(dest).endswith('/prompt.txt'))
                elif boundary == 'session metadata':
                    fault = self._fault_after(state.Store, 'create', lambda *args: True)
                else:
                    # Spawn the real detached fake-mode supervisor, but skip publication by the caller.
                    popen = subprocess.Popen

                    def spawn(*args, **kwargs):
                        proc = popen(*args, **kwargs)
                        if supervisor.BOOT in args[0]:
                            raise Interrupted('spawn')
                        return proc

                    fault = mock.patch.object(subprocess, 'Popen', side_effect=spawn)
                with fault, self.assertRaises(Interrupted):
                    self.rt('task', 'step', tid)
                _, status = self.rt('task', 'status', tid)
                session = status['streams']['a']['active_session']['session_id']
                rc, resumed = self.rt('task', 'resume', tid, '--run', '--timeout', 20)
                self.assertEqual(rc, 0, resumed)
                self.assertEqual(resumed['status'], 'verified')
                self.assertEqual(resumed['streams']['a']['sessions'], [session])
                scope = resumed['recovery']['scopes']['a']
                self.assertEqual([event['action'] for event in scope['history']], ['baseline', 'begin', 'finish'])
                self.assertEqual(scope['history'][-1]['result'], 'pass')
                _, journal = self.rt('result', session)
                self.assertEqual(journal['status'], 'completed')
                self.assertEqual(len(orch._git(task['streams']['a']['worktree'], 'rev-list', base + '..HEAD').splitlines()), 1)
                rows = self._task_store(tid).attempts('a')
                self.assertEqual([(r['ledger_attempt'], r['session_id'], r['status']) for r in rows],
                                 [(1, session, 'completed')])

    @orch.core.needs_bwrap
    def test_runtime_completion_publication_does_not_repeat_baseline_or_dispatch(self):
        self.default_config()
        repo, base = self._init_project_repo(name='runtime-completion')
        brief = os.path.join(self.tmp, 'fail-brief.txt')
        with open(brief, 'w') as f:
            f.write('@fake exit 1\n')
        rc, task = self.rt('task', 'submit', '--repo', repo, '--base', 'main@' + base, '--brief', brief,
                           '--owned', 'a.txt', '--no-verify')
        self.assertEqual(rc, 0, task)
        tid = task['task_id']
        rc, step = self.rt('task', 'step', tid)
        self.assertEqual(rc, 0, step)
        session = step['streams']['a']['sessions'][0]
        self.rt('wait', session, '--timeout', 20)
        with self._fault_after(recovery.TaskStore, '_run_recovery',
                               lambda store, *args: args[:2] == ('baseline', 'a')):
            with self.assertRaises(Interrupted):
                self.rt('task', 'status', tid)
        rc, status = self.rt('task', 'status', tid)
        self.assertEqual(rc, 0, status)
        self.assertEqual(status['streams']['a']['sessions'], [session])
        self.assertIsNone(status['streams']['a']['active_session'])
        self.assertEqual([e['action'] for e in status['recovery']['scopes']['a']['history']], ['baseline'])
        self.assertEqual(len(self._task_store(tid).attempts('a')), 1)

    @orch.core.needs_bwrap
    def test_combined_supervisor_reuses_session_after_recorded_creation(self):
        _, base, task = self._verified_native_pair('combined-runtime')
        tid = task['task_id']
        self.default_config()
        tstore = self._task_store(tid)
        rc, prepared = self.rt('task', 'land', tid)
        self.assertEqual(rc, 0, prepared)
        integration = prepared['integration']
        bindings = ','.join('%s=%s' % pair for pair in sorted(integration['input_refs'].items()))
        doc = tstore.load_task(tid)
        doc['combined_brief'] = '@fake result JOIN; VERDICT PASS; INTEGRATION_REF %s; BASE %s; INPUT_REFS %s' % (
            integration['ref'], base, bindings)
        tstore.save_task(tid, doc)
        with self._fault_after(state.Store, 'create', lambda *args: True):
            with self.assertRaises(Interrupted):
                self.rt('task', 'land', tid, '--combined-verify')
        _, pending = self.rt('task', 'status', tid)
        session = pending['integration']['session_id']
        rc, landed = self.rt('task', 'land', tid, '--combined-verify')
        self.assertEqual(rc, 0, landed)
        self.assertEqual(landed['status'], 'landed')
        self.assertEqual(landed['integration']['session_id'], session)
        self.assertEqual(state.Store(self.state).ids(), [session])
        self.assertEqual(tstore.attempts('integration')[0]['session_id'], session)
