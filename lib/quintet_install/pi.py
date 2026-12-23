"""Check required Pi registrations and the effective subagent fallback."""

import json
import os
from pathlib import Path
import re
import sys

user_settings, project_settings, listing, *pins = sys.argv[1:]
# Match JavaScript String.trim() in Pi and pi-subagents.
js_whitespace = '\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'
resolved = {'user': {}, 'project': {}}
section = None
source = None
for line in listing.splitlines():
    stripped = line.strip()
    if stripped == 'User packages:':
        section, source = 'user', None
    elif stripped == 'Project packages:':
        section, source = 'project', None
    elif line.startswith('    ') and source is not None and section is not None:
        resolved[section][source] = Path(line[4:])
    elif line.startswith('  ') and section is not None:
        source = re.sub(r' \(filtered\)$', '', line[2:])
    else:
        source = None
        if stripped.endswith(':'):
            section = None


def read_json(path):
    with path.open(encoding='utf-8-sig') as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError(f'expected a JSON object in {path}')
    return data


def parse_npm_spec(spec):
    spec = spec.strip(js_whitespace)
    match = re.fullmatch(r'(@?[^@]+(?:/[^@]+)?)(?:@(.+))?', spec)
    return match.groups() if match else (spec, None)


def reject_json_constant(value):
    raise ValueError(f'{value} is not a JSON value')


def check_subagent_fallback():
    paths = [Path(user_settings).with_name('subagents.json')]
    if project_settings:
        paths.append(Path(project_settings).with_name('subagents.json'))
    effective, source = 'none', paths[0]  # The installer creates this default when absent.
    for path in paths:
        try:
            config = json.loads(path.read_text(encoding='utf-8-sig'), parse_constant=reject_json_constant)
        except FileNotFoundError:
            if path.is_symlink():
                raise ValueError(f'cannot read Pi subagent settings from {path}. Repair the link before retrying.')
            continue
        except (OSError, ValueError) as error:
            raise ValueError(f'cannot read Pi subagent settings from {path}. Repair the file before retrying. {error}') from error
        if not isinstance(config, dict):
            raise ValueError(f'expected a JSON object in {path}')
        if 'fallbackSubagent' not in config:
            if path == paths[0]:
                effective, source = None, path
            continue
        value = config['fallbackSubagent']
        if value is False:
            effective, source = 'none', path
        elif isinstance(value, str) and value.strip(js_whitespace):
            effective, source = value.strip(js_whitespace).lower(), path
        else:
            raise ValueError(f'invalid fallbackSubagent in {path}: expected "none" or false')
    if effective != 'none':
        raise ValueError(f'set "fallbackSubagent": "none" in {source} before retrying. Pi must reject unresolved worker names.')


def registrations(filename, user):
    if not filename:
        return
    path = Path(filename)
    try:
        packages = read_json(path).get('packages', [])
    except FileNotFoundError:
        return
    if not isinstance(packages, list):
        raise ValueError(f'expected an array of packages in {path}')
    for entry in packages:
        source = entry.get('source') if isinstance(entry, dict) else entry
        if not isinstance(source, str) or not source or '\n' in source or '\r' in source:
            raise ValueError(f'invalid package source in {path}')
        npm_name, npm_version = parse_npm_spec(source[4:]) if source.startswith('npm:') else (None, None)
        installed = resolved['user' if user else 'project'].get(source)
        if npm_name and not user and installed is None:
            installed = path.parent / 'npm' / 'node_modules' / npm_name
        elif npm_name is None and not installed and not re.match(r'^(git:|https?://|ssh://)', source):
            installed = path.parent / os.path.expanduser(source)
        manifest = None
        if installed is not None:
            module_dir = installed.parent if installed.is_file() else installed
            manifest_path = module_dir / 'package.json'
            try:
                manifest = read_json(manifest_path)
            except (FileNotFoundError, NotADirectoryError):
                pass
        alias = parse_npm_spec(npm_version[4:])[0] if npm_version and npm_version.startswith('npm:') else None
        yield path, source, entry, npm_name, alias, manifest


try:
    entries = [*registrations(user_settings, True), *registrations(project_settings, False)]
    missing = []
    for pin in pins:
        name, version = parse_npm_spec(pin[4:])
        short_name = name.rsplit('/', 1)[-1]
        matches = []
        for path, source, entry, npm_name, alias, manifest in entries:
            basename = re.split(r'[@#]', Path(source.rstrip('/')).name, maxsplit=1)[0]
            alternate = npm_name is None and basename in (short_name, f'{short_name}.git')
            if name in (npm_name, alias, (manifest or {}).get('name')) or alternate:
                matches.append((path, source, entry, manifest))
        if not matches:
            missing.append(pin)
        elif len(matches) > 1:
            locations = ', '.join(f'{source} in {path}' for path, source, _, _ in matches)
            raise ValueError(f'ambiguous registrations for {pin}: {locations}')
        else:
            path, source, entry, manifest = matches[0]
            if source != pin or isinstance(entry, dict) and set(entry) != {'source'}:
                raise ValueError(f'{source} in {path} needs an unfiltered exact {pin} registration')
            if version is not None:
                if not manifest or (manifest.get('name'), manifest.get('version')) != (name, version):
                    actual = f"{manifest.get('name')}@{manifest.get('version')}" if manifest else 'missing package manifest'
                    raise ValueError(f'{pin} in {path} resolves to {actual}. Repair that installation before retrying.')
            else:
                actual_version = manifest.get('version') if manifest else None
                if (
                    not manifest
                    or manifest.get('name') != name
                    or not isinstance(actual_version, str)
                    or not actual_version.strip(js_whitespace)
                ):
                    actual = f"{manifest.get('name')}@{actual_version}" if manifest else 'missing package manifest'
                    raise ValueError(f'{pin} in {path} resolves to {actual}. Repair that installation before retrying.')
except (OSError, ValueError) as error:
    sys.exit(f'Cannot inspect Pi packages: {error}')

try:
    check_subagent_fallback()
except ValueError as error:
    sys.exit(f'Cannot verify strict Pi subagent fallback: {error}')
print('\n'.join(missing))
