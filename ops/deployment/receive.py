#!/usr/bin/python3
"""Apply prebuilt Open Workshop releases delivered through a restricted SSH key."""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request

ROOT = pathlib.Path('/opt/ow-ci')
STATE = pathlib.Path('/var/lib/ow-ci')
RETENTION_FILE = pathlib.Path('/etc/ow-ci/retention-hours')
SERVICES = {
    'manager': ('open-workshop-manager', '/var/www/open-workshop-manager', 7776),
    'website': ('open-workshop-website', '/var/www/open-workshop-website', 6660),
    'access': ('open-workshop-access', '/var/www/open-workshop-access', 7778),
    'storage': ('open-workshop-storage', None, None),
}
ALLOWED = {'base': {'manager', 'website', 'access'}, 'storage': {'access', 'storage'}}


def run(*args, **kw):
    subprocess.run(args, check=True, **kw)


def git(repo, *args, capture=False):
    return subprocess.run(['git', '-c', f'safe.directory={repo}', '-c',
                           'core.hooksPath=/dev/null', '-C', repo, *args],
                          check=True, text=True, capture_output=capture).stdout


def read_command():
    role = sys.argv[1] if len(sys.argv) == 2 else ''
    words = os.environ.get('SSH_ORIGINAL_COMMAND', '').split()
    if role not in ALLOWED:
        raise ValueError('invalid server role')
    if words == ['probe']:
        return role, 'probe', None, None, None
    if len(words) != 4:
        raise ValueError('invalid deployment command')
    action, service, runid, commit = words
    if (action not in {'stage', 'discard', 'activate', 'activate-reviewed', 'rollback'} or service not in ALLOWED[role]
            or not re.fullmatch(r'[0-9]+-[0-9]+', runid)
            or not re.fullmatch(r'[0-9a-f]{40}', commit)):
        raise ValueError('invalid deployment parameters')
    return role, action, service, runid, commit


def stage(role, service, runid, commit):
    directory = ROOT / 'releases' / service / runid
    if directory.exists():
        raise ValueError('release identifier already exists')
    directory.mkdir(parents=True, mode=0o755)
    archive = directory / 'incoming.tgz'
    try:
        total = 0
        with archive.open('wb') as output:
            while True:
                block = sys.stdin.buffer.read(1024 * 1024)
                if not block:
                    break
                total += len(block)
                if total > 2 * 1024**3:
                    raise ValueError('artifact exceeds transfer limit')
                output.write(block)
        with tarfile.open(archive, 'r:gz') as package:
            entries = package.getmembers()
            if len(entries) > 100000 or sum(x.size for x in entries) > 4 * 1024**3:
                raise ValueError('artifact exceeds extraction limit')
            for entry in entries:
                parts = pathlib.PurePosixPath(entry.name).parts
                if (not parts or entry.name.startswith('/') or '..' in parts
                        or not (entry.isfile() or entry.isdir())):
                    raise ValueError('unsafe artifact member')
            package.extractall(directory)
        archive.unlink()
        manifest = json.loads((directory / 'manifest.json').read_text())
        if manifest != {'component': service, 'commit': commit, 'role': role}:
            raise ValueError('artifact metadata mismatch')
        if service == 'storage':
            for name in ('loader', 'distributor'):
                binary = directory / 'bin' / name
                if not binary.is_file():
                    raise ValueError(f'missing {name}')
                binary.chmod(0o755)
                result = subprocess.run(['ldd', str(binary)], text=True,
                                        capture_output=True, check=True)
                if 'not found' in result.stdout:
                    raise RuntimeError(f'{name} has missing runtime libraries')
        else:
            if role == 'base':
                interpreter = '/opt/ow-python/cpython-3.12.13-linux-x86_64-gnu/bin/python3.12'
                installer = '/opt/ow-ci/bootstrap/bin/python'
                repo = SERVICES[service][1]
                git(repo, 'bundle', 'verify', str(directory / 'source.bundle'))
            else:
                interpreter = '/usr/bin/python3.14'
                installer = '/opt/ow-ci/bootstrap/bin/python'
            venv = directory / 'venv'
            run(interpreter, '-m', 'venv', '--without-pip', str(venv))
            run(installer, '-m', 'pip', '--python', str(venv), 'install',
                '--no-index', '--only-binary=:all:', '--find-links', str(directory / 'wheels'),
                '-r', str(directory / 'requirements.lock'))
            shutil.rmtree(directory / 'wheels')
        (directory / 'STAGED').write_text(commit + '\n')
        print(f'staged {service} {commit} ({role})', flush=True)
    except BaseException:
        shutil.rmtree(directory)
        raise


def healthy(unit, port, path):
    for _ in range(30):
        if subprocess.run(['systemctl', 'is-active', '--quiet', unit]).returncode == 0:
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}{path}', timeout=2) as res:
                    if res.status == 200:
                        return
            except Exception:
                pass
        time.sleep(1)
    raise RuntimeError(f'{unit} failed health check')


def base_health_path(service):
    return {'manager': '/tags?page_size=1', 'website': '/', 'access': '/openapi.json'}[service]


def replace_link(path, target):
    temp = path.with_name(path.name + '.ow-ci-new')
    if temp.exists() or temp.is_symlink():
        raise RuntimeError('temporary venv link already exists')
    temp.symlink_to(target)
    os.replace(temp, path)


def save_state(service, runid, values):
    path = STATE / f'{service}-{runid}.json'
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(values))
    path.chmod(0o600)


def prune_old_releases(service, runid, previous):
    hours = int(RETENTION_FILE.read_text().strip())
    if hours <= 0:
        raise ValueError('release retention must be positive')
    root = ROOT / 'releases' / service
    entries = sorted((p for p in root.iterdir() if p.is_dir() and not p.is_symlink()
                      and re.fullmatch(r'[0-9]+-[0-9]+', p.name)),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    def strings(value):
        if isinstance(value, dict):
            for item in value.values():
                yield from strings(item)
        elif isinstance(value, str):
            yield value

    references = tuple(strings(previous))
    for candidate in entries[2:]:
        if (candidate.name == runid or any(str(candidate) in ref for ref in references)
                or time.time() - candidate.stat().st_mtime < hours * 3600):
            continue
        shutil.rmtree(candidate)
        (STATE / f'{service}-{candidate.name}.json').unlink(missing_ok=True)


def rollback(role, service, runid, commit):
    path = STATE / f'{service}-{runid}.json'
    values = json.loads(path.read_text())
    if values['commit'] != commit or values['role'] != role:
        raise ValueError('rollback identifier mismatch')
    if role == 'base':
        unit, repo, port = SERVICES[service]
        current_commit = git(repo, 'rev-parse', 'HEAD', capture=True).strip()
        if current_commit not in {commit, values['old_commit']}:
            raise RuntimeError('checkout changed after deployment; refusing rollback')
        if git(repo, 'status', '--porcelain', '--untracked-files=no', capture=True).strip():
            raise RuntimeError('checkout has local changes; refusing rollback')
        expected_venv = str(ROOT / 'releases' / service / runid / 'venv')
        if os.readlink(pathlib.Path(repo) / 'venv') not in {expected_venv, values['old_venv']}:
            raise RuntimeError('venv changed after deployment; refusing rollback')
        run('systemctl', 'stop', unit)
        git(repo, 'reset', '--hard', values['old_commit'])
        replace_link(pathlib.Path(repo) / 'venv', values['old_venv'])
        run('systemctl', 'restart', unit)
        healthy(unit, port, base_health_path(service))
    else:
        for unit, previous in values['dropins'].items():
            dropin = pathlib.Path('/etc/systemd/system') / f'{unit}.service.d' / 'zzzzzzzzzz-ow-ci.conf'
            if previous is None:
                dropin.unlink(missing_ok=True)
            else:
                dropin.write_text(previous)
        run('systemctl', 'daemon-reload')
        for unit in values['dropins']:
            run('systemctl', 'restart', unit)
            port = {'open-workshop-access': 7778, 'open-workshop-storage-loader': 8001,
                    'open-workshop-storage-distributor': 8000}[unit]
            healthy(unit, port, '/openapi.json' if port == 7778 else '/healthz')
    path.unlink()
    print(f'rolled back {service} ({role})', flush=True)


def activate(role, service, runid, commit, migration_reviewed=False):
    release = ROOT / 'releases' / service / runid
    if (release / 'STAGED').read_text().strip() != commit:
        raise ValueError('release is not staged')
    statepath = STATE / f'{service}-{runid}.json'
    if statepath.exists():
        raise ValueError('release already activated')
    if role == 'base':
        unit, repo, port = SERVICES[service]
        repo_path = pathlib.Path(repo)
        if git(repo, 'symbolic-ref', '--short', 'HEAD', capture=True).strip() != 'main':
            raise RuntimeError('production checkout is not on main')
        if git(repo, 'status', '--porcelain', '--untracked-files=no', capture=True).strip():
            raise RuntimeError('production checkout contains tracked changes')
        link = repo_path / 'venv'
        if not link.is_symlink():
            raise RuntimeError('production venv is not a symlink')
        old_commit = git(repo, 'rev-parse', 'HEAD', capture=True).strip()
        old_venv = os.readlink(link)
        git(repo, 'fetch', '--no-tags', str(release / 'source.bundle'), 'HEAD')
        if git(repo, 'rev-parse', 'FETCH_HEAD', capture=True).strip() != commit:
            raise RuntimeError('bundle does not match the requested commit')
        git(repo, 'merge-base', '--is-ancestor', old_commit, commit)
        if (service == 'manager' and not migration_reviewed
                and git(repo, 'diff', '--name-only', old_commit, commit,
                        '--', 'migration_scripts', 'db', capture=True).strip()):
            raise RuntimeError('database migration files changed; review and apply the migration first')
        previous = {'role': role, 'commit': commit, 'old_commit': old_commit,
                    'old_venv': old_venv}
        save_state(service, runid, previous)
        try:
            run('systemctl', 'stop', unit)
            git(repo, 'merge', '--ff-only', commit)
            replace_link(link, str(release / 'venv'))
            run('systemctl', 'restart', unit)
            healthy(unit, port, base_health_path(service))
        except BaseException:
            rollback(role, service, runid, commit)
            raise
    else:
        if service == 'access':
            unit = 'open-workshop-access'
            units = {unit: (f'[Service]\nWorkingDirectory={release}/source\n'
                            f'Environment=PYTHONPATH={release}/source/src\nExecStart=\n'
                            f'ExecStart={release}/venv/bin/granian --interface asgi --host '
                            '127.0.0.1 --port 7778 open_workshop_access:app\n')}
        else:
            units = {f'open-workshop-storage-{name}':
                     f'[Service]\nExecStart=\nExecStart={release}/bin/{name}' +
                     (' --dedup' if name == 'loader' else '') + '\n'
                     for name in ('loader', 'distributor')}
        previous = {}
        for unit in units:
            dropin = pathlib.Path('/etc/systemd/system') / f'{unit}.service.d' / 'zzzzzzzzzz-ow-ci.conf'
            previous[unit] = dropin.read_text() if dropin.exists() else None
        previous = {'role': role, 'commit': commit, 'dropins': previous}
        save_state(service, runid, previous)
        try:
            for unit, contents in units.items():
                dropin = pathlib.Path('/etc/systemd/system') / f'{unit}.service.d' / 'zzzzzzzzzz-ow-ci.conf'
                dropin.parent.mkdir(parents=True, exist_ok=True)
                dropin.write_text(contents)
            run('systemctl', 'daemon-reload')
            for unit in units:
                run('systemctl', 'restart', unit)
                port = {'open-workshop-access': 7778, 'open-workshop-storage-loader': 8001,
                        'open-workshop-storage-distributor': 8000}[unit]
                healthy(unit, port, '/openapi.json' if port == 7778 else '/healthz')
        except BaseException:
            rollback(role, service, runid, commit)
            raise
    (release / 'source.bundle').unlink(missing_ok=True)
    try:
        prune_old_releases(service, runid, previous)
    except Exception as error:
        print(f'warning: could not prune old CI releases: {error}', file=sys.stderr)
    print(f'activated {service} {commit} ({role})', flush=True)


def main():
    role, action, service, runid, commit = read_command()
    if action == 'probe':
        print(f'Open Workshop deployment receiver ready ({role})')
    elif action == 'stage':
        stage(role, service, runid, commit)
    elif action == 'discard':
        release = ROOT / 'releases' / service / runid
        if (STATE / f'{service}-{runid}.json').exists():
            raise RuntimeError('cannot discard an activated release')
        if (release / 'STAGED').read_text().strip() != commit:
            raise ValueError('release identifier mismatch')
        shutil.rmtree(release)
        print(f'discarded staged {service} ({role})')
    elif action in {'activate', 'activate-reviewed'}:
        activate(role, service, runid, commit, migration_reviewed=action == 'activate-reviewed')
    else:
        rollback(role, service, runid, commit)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(f'deployment error: {error}', file=sys.stderr)
        sys.exit(1)
