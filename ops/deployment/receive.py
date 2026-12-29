#!/usr/bin/python3
"""Apply prebuilt Open Workshop releases delivered through a restricted SSH key."""

import json
import hashlib
import os
import pathlib
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

PYTHON_VERSION = '3.15.3'
PYTHON = f'/opt/ow-python/cpython-{PYTHON_VERSION}-linux-x86_64-gnu/bin/python3.15'
ROOT = pathlib.Path('/opt/ow-ci')
STATE = pathlib.Path('/var/lib/ow-ci')
RETENTION_FILE = pathlib.Path('/etc/ow-ci/retention-hours')
SERVICES = {
    'manager': ('open-workshop-manager', '/var/www/open-workshop-manager', 7776),
    'website': ('open-workshop-website', '/var/www/open-workshop-website', 6660),
    'access': ('open-workshop-access', '/var/www/open-workshop-access', 7778),
    'storage': ('open-workshop-storage', None, None),
}
ALLOWED = {'base': {'manager', 'website', 'access', 'botfilter'},
           'storage': {'access', 'storage', 'botfilter'}}
BOTFILTER_TARGETS = pathlib.Path('/etc/ow-ci/botfilter-assets.json')
BOTFILTER_MANAGED = STATE / 'botfilter-managed.json'
BOTFILTER_CONFIG = pathlib.Path('/etc/botfilter/botfilter-enforce.toml')
BOTFILTER_BROWSER_ASSETS = {
    'browser_check_template': 'browser-check.html',
    'browser_check_script': 'browser-check.js',
    'browser_check_obfuscator': 'obfuscate.cjs',
}
SIGNING_KEYS = pathlib.Path('/etc/ow-ci/signing')
TOKEN_MAX_SECONDS = pathlib.Path('/etc/ow-ci/token-max-seconds')


def file_hash(path):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def botfilter_targets():
    targets = json.loads(BOTFILTER_TARGETS.read_text())
    if set(targets) != {'module', 'challenge.html', 'challenge.js', 'denied.html', 'policy.lua'}:
        raise ValueError('invalid Botfilter target configuration')
    paths = {name: pathlib.Path(value) for name, value in targets.items()}
    if paths['module'] != pathlib.Path('/usr/lib/nginx/modules/ngx_http_botfilter_enforce_module.so'):
        raise ValueError('invalid Botfilter module target')
    if any(path.parent != pathlib.Path('/etc/botfilter') for name, path in paths.items() if name != 'module'):
        raise ValueError('invalid Botfilter asset target')
    if len(set(paths.values())) != len(paths):
        raise ValueError('Botfilter target paths must be distinct')
    if any(not path.is_file() or path.is_symlink() for path in paths.values()):
        raise ValueError('Botfilter target must be an existing regular file')
    for name in BOTFILTER_BROWSER_ASSETS.values():
        path = BOTFILTER_CONFIG.parent / name
        if path in paths.values() or path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError('invalid Botfilter browser check target')
        paths[name] = path
    return paths


def botfilter_fingerprints(paths):
    return {name: file_hash(path) for name, path in paths.items() if path.exists()}


def botfilter_candidate_settings(settings):
    # Keep host-specific settings, including secrets and service exceptions.
    additions = {**BOTFILTER_BROWSER_ASSETS, 'browser_check_node': '/usr/bin/node'}
    for key, value in additions.items():
        match = re.search(rf'^\s*{key}\s*=\s*"([^"]+)"\s*$', settings, re.MULTILINE)
        if match:
            if match.group(1) != value:
                raise RuntimeError(f'Botfilter {key} no longer matches managed target')
        else:
            settings = f'{key} = "{value}"\n' + settings
    return settings


def verify_botfilter_candidate(release, version, paths):
    actual = subprocess.run(['/usr/sbin/nginx', '-v'], capture_output=True, text=True, check=True).stderr.strip()
    if actual != f'nginx version: nginx/{version}':
        raise RuntimeError(f'Nginx version mismatch: {actual}')
    module = release / 'bin/module.so'
    if not module.is_file():
        raise ValueError('missing Botfilter module')
    dependencies = subprocess.run(['/usr/sbin/runuser', '-u', 'nobody', '--', '/usr/bin/ldd', str(module)],
                                  text=True, capture_output=True, check=True)
    if 'not found' in dependencies.stdout:
        raise RuntimeError('Botfilter module has missing runtime libraries')
    settings = botfilter_candidate_settings(BOTFILTER_CONFIG.read_text())
    for key, name in (('challenge_template', 'challenge.html'), ('browser_script', 'challenge.js'),
                      ('denied_template', 'denied.html'), ('policy_file', 'policy.lua')):
        match = re.search(rf'^\s*{key}\s*=\s*"([^"]+)"\s*$', settings, re.MULTILINE)
        if not match or (pathlib.Path('/etc/botfilter') / match.group(1)).resolve() != paths[name]:
            raise RuntimeError(f'Botfilter {key} no longer matches managed target')
        if not (release / 'files' / name).is_file():
            raise ValueError(f'missing Botfilter asset {name}')
    for name in BOTFILTER_BROWSER_ASSETS.values():
        if not (release / 'files' / name).is_file():
            raise ValueError(f'missing Botfilter asset {name}')
    config = pathlib.Path('/etc/nginx/nginx.conf').read_text()
    old_module = f'load_module {paths["module"]};'
    old_config = 'botfilter_config /etc/botfilter/botfilter-enforce.toml;'
    if config.count(old_module) != 1 or config.count(old_config) != 1:
        raise RuntimeError('Nginx Botfilter configuration changed')
    with tempfile.TemporaryDirectory(prefix='ow-ci-botfilter-', dir='/run') as temp:
        tmp = pathlib.Path(temp)
        for path in pathlib.Path('/etc/botfilter').iterdir():
            if path.name != 'botfilter-enforce.toml':
                (tmp / path.name).symlink_to(path)
        for name, destination in paths.items():
            if name == 'module':
                continue
            link = tmp / destination.name
            link.unlink(missing_ok=True)
            link.symlink_to(release / 'files' / name)
        (tmp / 'botfilter-enforce.toml').write_text(settings)
        config = config.replace(old_module, f'load_module {module};', 1)
        config = config.replace(old_config, f'botfilter_config {tmp}/botfilter-enforce.toml;', 1)
        fd, name = tempfile.mkstemp(prefix='.ow-ci-', suffix='.conf', dir='/etc/nginx')
        candidate = pathlib.Path(name)
        try:
            with os.fdopen(fd, 'w') as stream:
                stream.write(config)
            run('/usr/sbin/nginx', '-t', '-c', str(candidate), '-p', '/etc/nginx')
        finally:
            candidate.unlink(missing_ok=True)


def atomic_copy(source, destination):
    original = destination.stat() if destination.exists() else None
    fd, filename = tempfile.mkstemp(prefix='.ow-ci-', dir=destination.parent)
    temporary = pathlib.Path(filename)
    try:
        with os.fdopen(fd, 'wb') as output, source.open('rb') as input_file:
            shutil.copyfileobj(input_file, output)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, stat.S_IMODE(original.st_mode) if original else 0o644)
        if original:
            os.chown(temporary, original.st_uid, original.st_gid)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def restart_nginx():
    run('/usr/sbin/nginx', '-t')
    # A configuration reload can keep the previously loaded .so mapped in the master.
    run('systemctl', 'restart', 'nginx')
    run('systemctl', 'is-active', '--quiet', 'nginx')
    with socket.create_connection(('127.0.0.1', 80), timeout=5) as conn:
        conn.sendall(b'GET / HTTP/1.0\r\nHost: localhost\r\n\r\n')
        if not conn.recv(128).startswith(b'HTTP/'):
            raise RuntimeError('Nginx did not return an HTTP response')


def run(*args, **kw):
    subprocess.run(args, check=True, **kw)


def git(repo, *args, capture=False):
    return subprocess.run(['git', '-c', f'safe.directory={repo}', '-c',
                           'core.hooksPath=/dev/null', '-C', repo, *args],
                          check=True, text=True, capture_output=capture).stdout


def read_command():
    role, bound_service = sys.argv[1:] if len(sys.argv) == 3 else ('', '')
    words = os.environ.get('SSH_ORIGINAL_COMMAND', '').split()
    if role not in ALLOWED or bound_service not in ALLOWED[role]:
        raise ValueError('invalid server role or service')
    if words == ['probe']:
        return role, 'probe', bound_service, None, None
    if len(words) != 4:
        raise ValueError('invalid deployment command')
    action, service, runid, commit = words
    commit_pattern = r'[0-9a-f]{64}' if service == 'botfilter' else r'[0-9a-f]{40}'
    if (action not in {'probe-signed', 'stage', 'discard', 'activate', 'activate-reviewed', 'rollback'} or service != bound_service
            or not re.fullmatch(r'[0-9]+-[0-9]+', runid)
            or not re.fullmatch(commit_pattern, commit)):
        raise ValueError('invalid deployment parameters')
    return role, action, service, runid, commit


def read_exact(size):
    data = sys.stdin.buffer.read(size)
    if len(data) != size:
        raise ValueError('incomplete signed authorization')
    return data


def verify_authorization(role, action, service, runid, commit):
    auth_size, sig_size = struct.unpack('!II', read_exact(8))
    if not (1 <= auth_size <= 4096 and 1 <= sig_size <= 8192):
        raise ValueError('invalid signed authorization size')
    auth, signature = read_exact(auth_size), read_exact(sig_size)
    with tempfile.TemporaryDirectory(prefix='ow-ci-auth-', dir='/run') as temp:
        auth_path, sig_path = pathlib.Path(temp) / 'auth', pathlib.Path(temp) / 'signature'
        auth_path.write_bytes(auth)
        sig_path.write_bytes(signature)
        run('/usr/bin/openssl', 'dgst', '-sha256', '-verify', str(SIGNING_KEYS / f'{service}.pub'),
            '-signature', str(sig_path), str(auth_path), stdout=subprocess.DEVNULL)
    payload = json.loads(auth)
    expected = {'version', 'role', 'component', 'runid', 'commit', 'action', 'issued', 'expires', 'sha256'}
    if not isinstance(payload, dict) or set(payload) != expected:
        raise ValueError('invalid signed authorization fields')
    if any(payload[key] != value for key, value in {'version': 1, 'role': role, 'component': service,
           'runid': runid, 'commit': commit, 'action': action}.items()):
        raise ValueError('signed authorization does not match the request')
    issued, expires = payload['issued'], payload['expires']
    maximum = int(TOKEN_MAX_SECONDS.read_text().strip())
    if (type(issued) is not int or type(expires) is not int or maximum <= 0
            or issued > int(time.time()) + 30 or expires < int(time.time())
            or expires <= issued or expires - issued > maximum):
        raise ValueError('signed authorization has expired or has an invalid lifetime')
    digest = payload['sha256']
    if action == 'stage':
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise ValueError('invalid signed artifact digest')
    elif digest is not None:
        raise ValueError('unexpected artifact digest')
    return digest


def stage(role, service, runid, commit, expected_digest):
    directory = ROOT / 'releases' / service / runid
    if directory.exists():
        raise ValueError('release identifier already exists')
    directory.mkdir(parents=True, mode=0o755)
    archive = directory / 'incoming.tgz'
    try:
        total = 0
        digest = hashlib.sha256()
        with archive.open('wb') as output:
            while True:
                block = sys.stdin.buffer.read(1024 * 1024)
                if not block:
                    break
                total += len(block)
                if total > 2 * 1024**3:
                    raise ValueError('artifact exceeds transfer limit')
                digest.update(block)
                output.write(block)
        if digest.hexdigest() != expected_digest:
            raise ValueError('artifact digest does not match the signed authorization')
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
        expected = {'component': service, 'commit': commit, 'role': role}
        if service == 'botfilter':
            version = manifest.get('nginx_version', '')
            if not isinstance(version, str) or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
                raise ValueError('invalid Nginx version')
            expected['nginx_version'] = version
        if manifest != expected:
            raise ValueError('artifact metadata mismatch')
        if service == 'botfilter':
            paths = botfilter_targets()
            baseline = json.loads(BOTFILTER_MANAGED.read_text())
            if botfilter_fingerprints(paths) != baseline:
                raise RuntimeError('Botfilter production files changed outside CI')
            verify_botfilter_candidate(directory, version, paths)
            (directory / 'baseline.json').write_text(json.dumps(baseline))
            (directory / 'config-baseline').write_text(file_hash(BOTFILTER_CONFIG))
        elif service == 'storage':
            for name in ('loader', 'distributor'):
                binary = directory / 'bin' / name
                if not binary.is_file():
                    raise ValueError(f'missing {name}')
                binary.chmod(0o755)
                result = subprocess.run(['/usr/sbin/runuser', '-u', 'nobody', '--', '/usr/bin/ldd', str(binary)], text=True,
                                        capture_output=True, check=True)
                if 'not found' in result.stdout:
                    raise RuntimeError(f'{name} has missing runtime libraries')
        else:
            import pwd

            interpreter = PYTHON
            installer = '/opt/ow-ci/bootstrap/bin/python'
            if role == 'base':
                repo = SERVICES[service][1]
                git(repo, 'bundle', 'verify', str(directory / 'source.bundle'))
            venv = directory / 'venv'
            stage_user = pwd.getpwnam('nobody')
            os.chown(directory, stage_user.pw_uid, stage_user.pw_gid)
            run('/usr/sbin/runuser', '-u', 'nobody', '--', interpreter, '-c',
                'import platform, sys; sys.exit(platform.python_version() != sys.argv[1])', PYTHON_VERSION)
            run('/usr/sbin/runuser', '-u', 'nobody', '--', interpreter, '-m', 'venv', '--without-pip', str(venv))
            run('/usr/sbin/runuser', '-u', 'nobody', '--', installer, '-m', 'pip', '--python', str(venv), 'install',
                '--no-index', '--no-cache-dir', '--only-binary=:all:', '--find-links', str(directory / 'wheels'),
                '-r', str(directory / 'requirements.lock'))
            imports = {'manager': 'import aiohttp, aiomysql, granian, pydantic_core',
                       'access': 'import granian, httpx, pydantic_core',
                       'website': 'import MySQLdb, aiohttp, flask'}
            run('/usr/sbin/runuser', '-u', 'nobody', '--', str(venv / 'bin/python'), '-c', imports[service])
            run('/usr/bin/chown', '-R', 'root:root', str(venv))
            os.chown(directory, 0, 0)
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


def base_dropin(service):
    unit, repo, _ = SERVICES[service]
    if service == 'manager':
        command = f'/usr/bin/env PYTHONPATH={repo}/src:{repo} {repo}/venv/bin/python -m open_workshop_manager'
    elif service == 'access':
        command = (f'/usr/bin/env PYTHONPATH={repo}/src {repo}/venv/bin/granian --interface asgi '
                   '--host 127.0.0.1 --port 7778 open_workshop_access:app')
    else:
        command = f'/usr/bin/env PYTHONPATH={repo} {repo}/venv/bin/python {repo}/main.py'
    path = pathlib.Path('/etc/systemd/system') / f'{unit}.service.d' / 'zzzzzzzzzz-ow-ci.conf'
    return path, f'[Service]\nExecStart=\nExecStart={command}\n'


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


def write_botfilter_fingerprints(values):
    BOTFILTER_MANAGED.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = BOTFILTER_MANAGED.with_name('botfilter-managed.json.new')
    temporary.write_text(json.dumps(values, sort_keys=True))
    temporary.chmod(0o600)
    os.replace(temporary, BOTFILTER_MANAGED)


def activate_botfilter(role, runid, commit, release):
    paths = botfilter_targets()
    baseline = json.loads((release / 'baseline.json').read_text())
    if botfilter_fingerprints(paths) != baseline or json.loads(BOTFILTER_MANAGED.read_text()) != baseline:
        raise RuntimeError('Botfilter files changed after staging')
    backup = release / 'previous'
    backup.mkdir(mode=0o700)
    for name, target in paths.items():
        if name in baseline:
            shutil.copy2(target, backup / name)
    new = {name: file_hash(release / ('bin/module.so' if name == 'module' else f'files/{name}'))
           for name in paths}
    values = {'role': role, 'commit': commit, 'old_hashes': baseline, 'new_hashes': new}
    if (release / 'config-baseline').exists():
        old_config_hash = (release / 'config-baseline').read_text()
        if file_hash(BOTFILTER_CONFIG) != old_config_hash:
            raise RuntimeError('Botfilter configuration changed after staging')
        shutil.copy2(BOTFILTER_CONFIG, backup / 'config.toml')
        candidate = backup / 'candidate.toml'
        candidate.write_text(botfilter_candidate_settings(BOTFILTER_CONFIG.read_text()))
        values.update(old_config_hash=old_config_hash, new_config_hash=file_hash(candidate))
    save_state('botfilter', runid, values)
    try:
        for name, target in paths.items():
            atomic_copy(release / ('bin/module.so' if name == 'module' else f'files/{name}'), target)
        if 'new_config_hash' in values:
            atomic_copy(candidate, BOTFILTER_CONFIG)
        restart_nginx()
        write_botfilter_fingerprints(new)
    except BaseException:
        rollback(role, 'botfilter', runid, commit)
        raise
    return values


def rollback_botfilter(runid, values):
    release = ROOT / 'releases' / 'botfilter' / runid
    paths = botfilter_targets()
    for name, target in paths.items():
        current = file_hash(target) if target.exists() else None
        if current not in {values['old_hashes'].get(name), values['new_hashes'].get(name)}:
            raise RuntimeError(f'Botfilter {name} changed after deployment; refusing rollback')
    for name, old_hash in values['old_hashes'].items():
        backup = release / 'previous' / name
        if file_hash(backup) != old_hash:
            raise RuntimeError(f'Botfilter {name} backup is damaged')
    if 'old_config_hash' in values:
        if file_hash(BOTFILTER_CONFIG) not in {values['old_config_hash'], values['new_config_hash']}:
            raise RuntimeError('Botfilter configuration changed after deployment; refusing rollback')
        if file_hash(release / 'previous/config.toml') != values['old_config_hash']:
            raise RuntimeError('Botfilter configuration backup is damaged')
    for name, target in paths.items():
        if name in values['old_hashes']:
            atomic_copy(release / 'previous' / name, target)
        elif name in values['new_hashes']:
            target.unlink(missing_ok=True)
    if 'old_config_hash' in values:
        atomic_copy(release / 'previous/config.toml', BOTFILTER_CONFIG)
    restart_nginx()
    write_botfilter_fingerprints(values['old_hashes'])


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
    if service == 'botfilter':
        rollback_botfilter(runid, values)
    elif role == 'base':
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
        if 'old_dropin' in values:
            dropin, _ = base_dropin(service)
            if values['old_dropin'] is None:
                dropin.unlink(missing_ok=True)
            else:
                dropin.write_text(values['old_dropin'])
            run('systemctl', 'daemon-reload')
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
    if service == 'botfilter':
        previous = activate_botfilter(role, runid, commit, release)
    elif role == 'base':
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
        dropin, dropin_content = base_dropin(service)
        old_dropin = dropin.read_text() if dropin.exists() else None
        git(repo, 'fetch', '--no-tags', str(release / 'source.bundle'), 'HEAD')
        if git(repo, 'rev-parse', 'FETCH_HEAD', capture=True).strip() != commit:
            raise RuntimeError('bundle does not match the requested commit')
        git(repo, 'merge-base', '--is-ancestor', old_commit, commit)
        if (service == 'manager' and not migration_reviewed
                and git(repo, 'diff', '--name-only', old_commit, commit,
                        '--', 'migration_scripts', 'db', capture=True).strip()):
            raise RuntimeError('database migration files changed; review and apply the migration first')
        previous = {'role': role, 'commit': commit, 'old_commit': old_commit,
                    'old_venv': old_venv, 'old_dropin': old_dropin}
        save_state(service, runid, previous)
        try:
            run('systemctl', 'stop', unit)
            git(repo, 'merge', '--ff-only', commit)
            replace_link(link, str(release / 'venv'))
            dropin.parent.mkdir(parents=True, exist_ok=True)
            dropin.write_text(dropin_content)
            run('systemctl', 'daemon-reload')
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
    os.umask(0o022)
    role, action, service, runid, commit = read_command()
    if action == 'probe':
        print(f'Open Workshop deployment receiver ready ({role}/{service})')
        return
    digest = verify_authorization(role, action, service, runid, commit)
    if action == 'probe-signed':
        print(f'Signed probe accepted ({role}/{service})')
    elif action == 'stage':
        stage(role, service, runid, commit, digest)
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
