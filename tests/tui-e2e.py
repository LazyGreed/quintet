#!/usr/bin/env python3
"""Smoke-test the keyboard-driven installer with a real pseudoterminal. Stdlib only."""
from __future__ import annotations

import json
import os
import pty
import select
import subprocess
import tempfile
import time
from pathlib import Path

INSTALL = Path(__file__).resolve().parents[1] / 'install.sh'
ARROW_DOWN = b'\x1b[B'
ESC = b'\x1b'
ENTER = b'\r'
SPACE = b' '


class Session:
    def __init__(self, cwd: Path, *args: str):
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(cwd)
            env = os.environ.copy()
            env['TERM'] = 'xterm'
            os.execve('/usr/bin/env', ['env', 'bash', str(INSTALL), *args], env)
        self.pid, self.fd = pid, fd
        self.read_buffer = b''

    def send(self, data: bytes):
        os.write(self.fd, data)

    def expect(self, marker: bytes, timeout: float = 8.0):
        deadline = time.monotonic() + timeout
        while marker not in self.read_buffer:
            if time.monotonic() >= deadline:
                raise AssertionError(f'Timeout waiting for {marker!r}: {self.read_buffer[-800:]!r}')
            remaining = deadline - time.monotonic()
            if not select.select([self.fd], [], [], min(0.5, max(0.0, remaining)))[0]:
                continue
            try:
                fragment = os.read(self.fd, 8192)
            except OSError as error:
                raise AssertionError(f'Unexpected PTY EOF while waiting for {marker!r}') from error
            if not fragment:
                raise AssertionError(f'Unexpected EOF waiting for {marker!r}')
            self.read_buffer = (self.read_buffer + fragment)[-64000:]

    def finish(self, expected: int = 0):
        _, status = os.waitpid(self.pid, 0)
        os.close(self.fd)
        assert os.waitstatus_to_exitcode(status) == expected, status


def test_cancel(root: Path):
    session = Session(root)
    session.expect(b'QUINTET  /  INSTALL')
    session.send(ESC)
    session.finish()
    assert not (root / '.pi').exists()


def test_dual_project(root: Path):
    project = root / 'kanade'
    project.mkdir()
    (project / 'AGENTS.md').write_text('Preserve project rules.\n')
    (project / 'CLAUDE.md').write_text('Preserve Claude rules.\n')
    session = Session(root)
    session.expect(b'(*) v2  Dependency graph')
    # Toggle Claude (Pi selected initially); select Project; edit project path.
    session.send(ARROW_DOWN + SPACE + ARROW_DOWN * 4 + ENTER + ARROW_DOWN + ENTER)
    session.expect(b'Project directory [')
    session.send(str(project).encode() + ENTER)
    # Select v1 and leave the default web access enabled, then review.
    session.send(ARROW_DOWN + ENTER + ARROW_DOWN * 4 + ENTER)
    session.expect(b'QUINTET  /  REVIEW')
    session.expect(b'Workflow  v1')
    session.expect(b'Web       enabled')
    session.expect(b'Planned')
    session.send(ENTER)
    session.expect(b'DONE')
    session.finish()
    assert (project / '.pi/agents/felix.md').is_file()
    assert (project / '.claude/agents/vera.md').is_file()
    assert 'WebSearch, WebFetch' in (project / '.claude/agents/vera.md').read_text()
    assert 'ext:pi-web-access/web_search' in (project / '.pi/agents/nora.md').read_text()
    for filename, rule in (
        ('AGENTS.md', 'Preserve project rules.'),
        ('CLAUDE.md', 'Preserve Claude rules.'),
    ):
        text = (project / filename).read_text()
        assert rule in text
        assert '## Workflow v1\n' in text
        assert '## Workflow v2\n' not in text
        assert text.count('<!-- QUINTET MANAGED START -->') == 1
        assert '<!-- ALBERT MANAGED' not in text


def test_antigravity_project(root: Path):
    project = root / 'antigravity-tui'
    project.mkdir()
    session = Session(root)
    session.expect(b'QUINTET  /  INSTALL')
    # Deselect Pi (focus 0), select Antigravity CLI (focus 2), select Project (focus 5), edit project path (focus 6).
    session.send(SPACE + ARROW_DOWN * 2 + SPACE + ARROW_DOWN * 3 + ENTER + ARROW_DOWN + ENTER)
    session.expect(b'Project directory [')
    session.send(str(project).encode() + ENTER)
    # Walk to Review (focus 11) with the default workflow.
    session.send(ARROW_DOWN * 5 + ENTER)
    session.expect(b'QUINTET  /  REVIEW')
    session.expect(b'Harness   antigravity')
    session.expect(b'Scope     project')
    session.expect(b'Workflow  v2')
    session.send(ENTER)
    session.expect(b'DONE')
    session.finish()
    text = (project / '.agents/rules/AGENTS.md').read_text()
    assert '## Dynamic workstreams, ownership, and acceptance' in text
    assert '## Workflow v2\n' in text
    assert '## Workflow v1\n' not in text
    assert (project / '.agents/agents/nora.md').is_file()
    assert not (project / '.agents/agents/albert.md').exists()
    assert not (project / '.pi').exists()


def test_global_full(root: Path):
    """Global scope installs the full coordinator contract and personality."""
    session = Session(
        root, '--tui', '--harness', 'pi', '--scope', 'global', '--workflow', 'v1', '--no-web'
    )
    session.expect(b'(*) v1  Coordinator-sequenced handoffs')
    session.send(ARROW_DOWN * 11 + ENTER)
    session.expect(b'QUINTET  /  REVIEW')
    session.expect(b'Scope     global')
    session.expect(b'Workflow  v1')
    session.send(ENTER)
    session.expect(b'DONE')
    session.finish()
    agents = Path(os.environ['PI_CODING_AGENT_DIR']) / 'AGENTS.md'
    text = agents.read_text()
    assert '# Quintet | cross-project policy' not in text
    for contract in (
        '## Dynamic workstreams, ownership, and acceptance',
        '## Workflow v1\n',
        '## Dispatch',
        '## Delegation gate',
        '## Opt-in Alien Science Ideation',
        'Main-agent personality',
    ):
        assert contract in text


def test_web_disabled(root: Path, *, explicit: bool):
    project = root / ('explicit-no-web' if explicit else 'toggled-no-web')
    project.mkdir()
    args = ('--no-web',) if explicit else ()
    session = Session(project, '--tui', '--harness', 'pi,claude', '--scope', 'project', *args)
    session.expect(b'Cancel')
    initial = b'[ ]' if explicit else b'[x]'
    assert initial + b' Web search and fetch' in session.read_buffer
    if not explicit:
        session.send(ARROW_DOWN * 10 + SPACE)
    session.send(b'j' * (11 if explicit else 1) + ENTER)
    session.expect(b'QUINTET  /  REVIEW')
    session.expect(b'Web       disabled')
    session.send(ENTER)
    session.expect(b'DONE')
    session.finish()
    assert 'pi-web-access/' not in (project / '.pi/agents/nora.md').read_text()
    assert 'WebSearch' not in (project / '.claude/agents/vera.md').read_text()


def test_legacy_archive_review(root: Path):
    config = root / '.gemini/config'
    legacy = config / 'plugins/albert'
    (legacy / 'agents').mkdir(parents=True)
    (legacy / 'rules').mkdir()
    (legacy / 'plugin.json').write_text('{"name": "albert", "description": "Quintet"}\n')
    for worker in ('nora', 'felix', 'vera', 'iris'):
        (legacy / f'agents/{worker}.md').write_text(f'Legacy {worker}\n')
    (legacy / 'rules/AGENTS.md').write_text(
        'Keep my legacy rules.\n\n<!-- ALBERT MANAGED START -->\n'
        'Legacy workflow.\n<!-- ALBERT MANAGED END -->\n'
    )
    session = Session(root, '--tui', '--harness', 'antigravity', '--scope', 'global', '--no-web')
    session.expect(b'Cancel')
    session.send(ARROW_DOWN * 11 + ENTER)
    session.expect(b'QUINTET  /  REVIEW')
    session.expect(b'Archive the previous Antigravity plugin under ~/.gemini/config/quintet-backups.')
    session.expect(b'Carry user rules into the new plugin before archiving.')
    session.expect(b' more\r\n')
    assert legacy.is_dir()
    assert not (config / 'quintet-backups').exists()
    assert not (config / 'plugins/quintet').exists()
    session.send(ENTER)
    session.expect(b'ARCHIVE ')
    session.expect(b'DONE')
    session.finish()
    assert not legacy.exists()
    backups = list(config.glob('quintet-backups/albert.*/albert'))
    assert len(backups) == 1
    assert (backups[0] / 'agents/felix.md').read_text() == 'Legacy felix\n'
    assert 'Keep my legacy rules.' in (config / 'plugins/quintet/rules/AGENTS.md').read_text()


def test_rule_relocation_review(root: Path):
    project = root / 'relocation-tui'
    project.mkdir()
    args = ('--harness', 'antigravity', '--scope', 'project', '--no-web')
    subprocess.run(['bash', str(INSTALL), *args], cwd=project, check=True, stdout=subprocess.DEVNULL)
    stale = project / '.agents/rules/AGENTS.md.albert-backup-20261127101515-202082'
    original = b'Original user rules, before the installer set up a coordinator.'
    stale.write_bytes(original)
    backups = project / '.quintet-rule-backups'
    session = Session(project, '--tui', *args)
    session.expect(b'Cancel')
    session.send(ARROW_DOWN * 11 + ENTER)
    session.expect(b'QUINTET  /  REVIEW')
    session.expect(b'Planned   0 file writes')
    session.expect(b'Old rule backups to relocate: 1 (outside rule discovery).')
    assert stale.read_bytes() == original
    assert not backups.exists()
    session.send(ENTER)
    session.expect(b'RELOCATE RULE ')
    session.expect(b'DONE')
    session.finish()
    assert not stale.exists()
    saved, = backups.glob(f'rule.*/{stale.name}')
    assert saved.read_bytes() == original


def test_runtime_routing(root: Path):
    """Runtime submenu: preview, review, install and a validation error. Native defaults stay untouched."""
    project = root / 'rt-project'
    project.mkdir()
    session = Session(root, '--tui', '--harness', 'pi', '--scope', 'project', '--target', str(project), '--no-web')
    session.expect(b'Runtime routing: all native')
    session.send(b'r')
    session.expect(b'QUINTET  /  RUNTIME ROUTING')
    session.expect(b'RUNTIME all roles native: no runtime files or runtime.json written')
    # felix -> claude, with a model; then an invalid effort shows an error and a valid one clears it.
    session.send(ARROW_DOWN + ENTER + ENTER)
    session.expect(b'ROUTING felix harness=claude route=runtime access=write')
    # A project config cannot serve a write role whose cwd contains it; the preview says so.
    session.expect(b'RUNTIME WARN a write role routed through the runtime cannot use the project config')
    session.send(b'm')
    session.expect(b'felix model [')
    session.send(b'opus' + ENTER)
    session.expect(b'ROUTING felix harness=claude model=opus route=runtime access=write')
    session.send(b'e')
    session.expect(b'felix effort [')
    session.send(b'bogus' + ENTER)
    session.expect(b'ERROR: Invalid runtime configuration')
    session.send(b'e')
    session.expect(b'felix effort [')
    session.send(b'high' + ENTER)
    session.expect(b'effort=high route=runtime access=write')
    session.send(ESC)
    session.expect(b'Runtime routing: configured')
    assert not (project / '.quintet').exists()  # the preview writes nothing
    session.send(ARROW_DOWN * 11 + ENTER)
    session.expect(b'QUINTET  /  REVIEW')
    session.expect(b'Routing')
    session.expect(b'ROUTING felix harness=claude model=opus effort=high route=runtime access=write')
    session.expect(b'ROUTING vera harness=pi route=native access=read-only')
    session.expect(b'RUNTIME WARN a write role routed through the runtime')
    assert not (project / '.quintet').exists()  # the review is a dry run
    session.send(ENTER)
    session.expect(b'DONE')
    session.finish()
    config = json.loads((project / '.quintet/runtime.json').read_text())
    assert config['agents']['felix'] == {'harness': 'claude', 'model': 'opus', 'effort': 'high'}, config
    # The runtime code is only under the user's data directory; the project keeps just runtime.json.
    data = Path(os.environ['XDG_DATA_HOME']) / 'quintet'
    assert os.access(data / 'runtime/quintet-rt', os.X_OK)
    assert (data / 'agents/felix.md').is_file()
    assert sorted(p.name for p in (project / '.quintet').rglob('*')) == ['runtime.json'], list((project / '.quintet').rglob('*'))
    assert not list(project.rglob('quintet-rt')) and not list(project.rglob('quintet_rt'))
    assert 'quintet-rt plan <role>' in (project / 'AGENTS.md').read_text()


def test_codex_project(root: Path):
    """Codex is a fourth harness checkbox and installs only the Codex project tree."""
    project = root / 'codex-tui'
    project.mkdir()
    session = Session(root)
    session.expect(b'QUINTET  /  INSTALL')
    # Deselect Pi (focus 0), select Codex (focus 3), select Project (focus 5), edit the path (focus 6).
    session.send(SPACE + ARROW_DOWN * 3 + SPACE + ARROW_DOWN * 2 + ENTER + ARROW_DOWN + ENTER)
    session.expect(b'Project directory [')
    session.send(str(project).encode() + ENTER)
    session.send(ARROW_DOWN * 5 + ENTER)
    session.expect(b'QUINTET  /  REVIEW')
    session.expect(b'Harness   codex')
    session.expect(b'Scope     project')
    session.send(ENTER)
    session.expect(b'DONE')
    session.finish()
    assert (project / '.codex/agents/felix.toml').is_file()
    assert (project / '.agents/skills/verification/SKILL.md').is_file()
    assert not (project / '.pi').exists()
    assert not (project / '.claude').exists()
    assert not (project / '.agents/agents').exists()


def test_runtime_only_flags_refused(root: Path):
    """--tui cannot honor runtime-only operations: refuse them before the interface opens, writing nothing."""
    project = root / 'rt-refused'
    project.mkdir()
    for flag in ('--uninstall-runtime', '--routing-preview'):
        session = Session(root, '--tui', '--scope', 'project', '--target', str(project), flag)
        session.expect(b'cannot be combined with --tui')
        session.finish(expected=2)
        assert b'QUINTET  /  INSTALL' not in session.read_buffer, session.read_buffer
        assert not any(project.iterdir())


def test_runtime_all_native_default(root: Path):
    """Opening and leaving the runtime submenu without changes writes nothing and adds no routing text."""
    project = root / 'rt-native'
    project.mkdir()
    session = Session(root, '--tui', '--harness', 'pi', '--scope', 'project', '--target', str(project), '--no-web')
    session.expect(b'Runtime routing: all native')
    session.send(b'r')
    session.expect(b'QUINTET  /  RUNTIME ROUTING')
    session.read_buffer = b''  # drop the first draw so only the redraw after Esc can match
    session.send(ESC)
    session.expect(b'Runtime routing: all native')
    session.send(ARROW_DOWN * 11 + ENTER)
    session.expect(b'QUINTET  /  REVIEW')
    session.send(ENTER)
    session.expect(b'DONE')
    session.finish()
    assert not (project / '.quintet').exists()
    for path in project.rglob('*'):
        if path.is_file():
            assert 'quintet-rt' not in path.read_text(errors='replace'), path


def test_v4_keyboard_focus(root: Path):
    """The v4 workflow row is keyboard-focusable and selectable via arrow keys + Space/Enter."""
    project = root / 'v4-focus-tui'
    project.mkdir()
    session = Session(project, '--tui', '--harness', 'claude', '--scope', 'project', '--no-web')
    session.expect(b'(*) v2  Dependency graph')
    # Focus 9 is v4; select with SPACE, then walk to Review (focus 11).
    session.send(ARROW_DOWN * 9 + SPACE)
    session.expect(b'(*) v4  Colored Workflow Net kernel [experimental]')
    session.send(ARROW_DOWN * 2 + ENTER)
    session.expect(b'QUINTET  /  REVIEW')
    session.expect(b'Workflow  v4')
    session.send(ENTER)
    session.expect(b'DONE')
    session.finish()
    text = (project / 'CLAUDE.md').read_text()
    assert '## Workflow v4 (Experimental)\n' in text
    assert '## Workflow v2\n' not in text


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='quintet-tui-') as td:
        root = Path(td)
        bin_dir = root / 'bin'
        bin_dir.mkdir()
        pi = bin_dir / 'pi'
        pi.write_text('''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

agent_dir = Path(os.environ['PI_CODING_AGENT_DIR'])
settings = agent_dir / 'settings.json'
config = json.loads(settings.read_text()) if settings.exists() else {'packages': []}
args = sys.argv[1:]


def manifest(source):
    body = source[4:]
    if '@' in body[1:]:
        name, version = body.rsplit('@', 1)
    else:
        name = body
        version = {'@tintinweb/pi-subagents': '0.27.0', 'pi-web-access': '0.49.0'}.get(name, '1.0.0')
    return agent_dir / 'npm' / 'node_modules' / name / 'package.json', name, version


if args == ['--version']:
    print('1.6.1')
elif args == ['list', '--no-approve']:
    print('User packages:')
    for source in config['packages']:
        package, _, _ = manifest(source)
        print(f'  {source}')
        print(f'    {package.parent}')
elif len(args) == 3 and args[0] == 'install' and args[-1] == '--no-approve':
    source = args[1]
    package, name, version = manifest(source)
    package.parent.mkdir(parents=True, exist_ok=True)
    package.write_text(json.dumps({'name': name, 'version': version}))
    config['packages'].append(source)
    settings.write_text(json.dumps(config))
    with (Path(os.environ['HOME']) / 'pi-installs').open('a') as log:
        print(' '.join(args), file=log)
else:
    sys.exit(1)
''')
        pi.chmod(0o755)
        os.environ['PATH'] = f"{bin_dir}:{os.environ['PATH']}"
        for key in list(os.environ):
            if key.startswith('QUINTET_') and not key.startswith('QUINTET_RT_'):
                del os.environ[key]
        os.environ['QUINTET_RT_TESTING'] = '1'
        os.environ['QUINTET_RT_FAKE_ADAPTER'] = '1'
        os.environ['XDG_CONFIG_HOME'] = str(root / '.config')
        os.environ['XDG_DATA_HOME'] = str(root / '.local/share')
        os.environ['HOME'] = str(root)
        os.environ['PI_CODING_AGENT_DIR'] = str(root / '.pi/agent')
        test_cancel(root)
        test_web_disabled(root, explicit=True)
        test_web_disabled(root, explicit=False)
        test_global_full(root)
        test_dual_project(root)
        test_antigravity_project(root)
        test_codex_project(root)
        test_legacy_archive_review(root)
        test_rule_relocation_review(root)
        test_runtime_routing(root)
        test_runtime_all_native_default(root)
        test_runtime_only_flags_refused(root)
        test_v4_keyboard_focus(root)
        installs = (root / 'pi-installs').read_text().splitlines()
        assert installs == [
            'install npm:@tintinweb/pi-subagents --no-approve',
            'install npm:pi-web-access --no-approve',
        ]
        subagents = Path(os.environ['PI_CODING_AGENT_DIR']) / 'subagents.json'
        assert subagents.read_text() == (
            '{\n'
            '  "maxSubagentDepth": 1,\n'
            '  "defaultJoinMode": "group",\n'
            '  "disableDefaultAgents": true,\n'
            '  "packageAgents": false,\n'
            '  "fallbackSubagent": "none",\n'
            '  "fleetView": false,\n'
            '  "widgetMode": "all"\n'
            '}\n'
        )
    print('TUI E2E PASS: keyboard, review, workflow selection, scopes, web, legacy archive, rule relocation, and runtime routing')
