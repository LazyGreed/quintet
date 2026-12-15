#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
if args[0] != 'seed':
    with open(os.environ['MOCK_PI_CALLS'], 'a') as log:
        print(' '.join(args), file=log)
agent_dir = Path(os.environ['PI_CODING_AGENT_DIR'])
settings = agent_dir / 'settings.json'
data = json.loads(settings.read_text()) if settings.is_file() else {}
packages = data.setdefault('packages', [])


def manifest(spec):
    name, _, version = spec[4:].rpartition('@') if '@' in spec[5:] else (spec[4:], '', '')
    return agent_dir / 'npm' / 'node_modules' / name / 'package.json', name, version


def register(spec):
    pkg, name, version = manifest(spec)
    pkg.parent.mkdir(parents=True, exist_ok=True)
    pkg.write_text(json.dumps({'name': name, 'version': version or '1.0.0'}))
    if spec not in packages:
        packages.append(spec)
    settings.write_text(json.dumps(data) + '\n')


if args[0] == '--version':
    print('pi', os.environ['MOCK_PI_VERSION'])
elif args == ['mcp', '--help']:
    print('pi mcp list [--json]')
elif args == ['list', '--no-approve']:
    if os.getenv('MOCK_PI_LIST_STATUS'):
        sys.exit(int(os.environ['MOCK_PI_LIST_STATUS']))
    print('User packages:')
    for entry in packages:
        source = entry if isinstance(entry, str) else entry['source']
        print(f'  {source}' + (' (filtered)' if isinstance(entry, dict) else ''))
        if source.startswith('npm:') and (pkg := manifest(source)[0]).is_file():
            print(f'    {pkg.parent}')
elif args[0] == 'install' and args[2:] == ['--no-approve']:
    with open(os.environ['MOCK_PI_LOG'], 'a') as log:
        print('pi', *args, file=log)
    register(args[1])
    if args[1] == os.getenv('MOCK_PI_INSTALL_FAIL'):
        sys.exit(1)
elif args[0] == 'seed':
    for spec in args[1:]:
        register(spec)
else:
    sys.exit(2)
