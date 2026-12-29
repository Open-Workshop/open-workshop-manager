import importlib.util
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest


SPEC = importlib.util.spec_from_file_location(
    'ow_ci_receive', Path(__file__).parents[1] / 'ops' / 'deployment' / 'receive.py'
)
receiver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(receiver)


def test_python_release_uses_same_runtime_as_receiver():
    root = Path(__file__).parents[1]
    workflow = (root / '.github/workflows/manual-deploy.yml').read_text(encoding='utf-8')
    version = receiver.PYTHON_VERSION
    assert f"python-version: '{version}'" in workflow
    assert f"cpython-{version}-" in receiver.PYTHON
    assert receiver.PYTHON.endswith('/python' + version.rsplit('.', 1)[0])
    assert f'--python-version {version} ' in (root / 'requirements.lock').read_text(encoding='utf-8')


def test_only_known_components_and_immutable_identifiers_are_accepted(monkeypatch):
    monkeypatch.setattr(receiver.sys, 'argv', ['receive.py', 'base', 'manager'])
    monkeypatch.setenv('SSH_ORIGINAL_COMMAND', 'stage manager 123-1 ' + 'a' * 40)
    assert receiver.read_command()[1:4] == ('stage', 'manager', '123-1')
    for command in ('stage storage 123-1 ' + 'a' * 40,
                    'stage access 123-1 ' + 'a' * 40,
                    'stage manager ../123 ' + 'a' * 40,
                    'stage manager 123-1 main', 'stage botfilter 123-1 ' + 'a' * 40, 'sh -c id'):
        monkeypatch.setenv('SSH_ORIGINAL_COMMAND', command)
        with pytest.raises(ValueError):
            receiver.read_command()
    monkeypatch.setattr(receiver.sys, 'argv', ['receive.py', 'base', 'botfilter'])
    monkeypatch.setenv('SSH_ORIGINAL_COMMAND', 'stage botfilter 123-1 ' + 'b' * 64)
    assert receiver.read_command()[1:4] == ('stage', 'botfilter', '123-1')
    monkeypatch.setenv('SSH_ORIGINAL_COMMAND', 'stage botfilter 123-1 ' + 'a' * 40)
    with pytest.raises(ValueError):
        receiver.read_command()


def artifact(members):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        for name, value in members.items():
            data = value.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return stream.getvalue()


def test_storage_artifact_is_staged_without_running_a_service(tmp_path, monkeypatch):
    monkeypatch.setattr(receiver, 'ROOT', tmp_path)
    commit = 'a' * 40
    package = artifact({'manifest.json': json.dumps({'component': 'storage', 'commit': commit,
                                                      'role': 'storage'}),
                        'bin/loader': 'loader', 'bin/distributor': 'distributor'})
    with patch.object(receiver.sys, 'stdin', type('Input', (), {'buffer': io.BytesIO(package)})()), \
         patch.object(receiver.subprocess, 'run', return_value=type('Result', (), {'stdout': ''})()):
        receiver.stage('storage', 'storage', '123-1', commit, hashlib.sha256(package).hexdigest())
    assert (tmp_path / 'releases/storage/123-1/STAGED').read_text().strip() == commit


def test_archive_cannot_escape_staging_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(receiver, 'ROOT', tmp_path)
    package = artifact({'../outside': 'bad'})
    with patch.object(receiver.sys, 'stdin', type('Input', (), {'buffer': io.BytesIO(package)})()):
        with pytest.raises(ValueError, match='unsafe artifact'):
            receiver.stage('storage', 'storage', '123-1', 'a' * 40, hashlib.sha256(package).hexdigest())
    assert not (tmp_path / 'outside').exists()


def test_staging_rejects_artifact_that_does_not_match_signed_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(receiver, 'ROOT', tmp_path)
    package = artifact({'manifest.json': '{}'})
    with patch.object(receiver.sys, 'stdin', type('Input', (), {'buffer': io.BytesIO(package)})()):
        with pytest.raises(ValueError, match='artifact digest'):
            receiver.stage('storage', 'storage', '123-1', 'a' * 40, 'b' * 64)
    assert not (tmp_path / 'releases' / 'storage' / '123-1').exists()


def test_signed_authorization_is_bound_to_service_action_and_lifetime(tmp_path, monkeypatch):
    import struct
    import tempfile

    maximum = tmp_path / 'max-seconds'
    maximum.write_text('120')
    monkeypatch.setattr(receiver, 'TOKEN_MAX_SECONDS', maximum)
    monkeypatch.setattr(receiver, 'run', lambda *args, **kwargs: None)
    original_tempdir = tempfile.TemporaryDirectory
    monkeypatch.setattr(receiver.tempfile, 'TemporaryDirectory',
                        lambda **kwargs: original_tempdir(dir=tmp_path))
    payload = {'version': 1, 'role': 'base', 'component': 'manager', 'runid': '123-1',
               'commit': 'a' * 40, 'action': 'stage', 'issued': 1000, 'expires': 1100,
               'sha256': 'b' * 64}
    monkeypatch.setattr(receiver.time, 'time', lambda: 1050)

    def packet():
        auth, sig = json.dumps(payload).encode(), b'signature'
        return io.BytesIO(struct.pack('!II', len(auth), len(sig)) + auth + sig)

    with patch.object(receiver.sys, 'stdin', type('Input', (), {'buffer': packet()})()):
        assert receiver.verify_authorization('base', 'stage', 'manager', '123-1', 'a' * 40) == 'b' * 64
    with patch.object(receiver.sys, 'stdin', type('Input', (), {'buffer': packet()})()):
        with pytest.raises(ValueError, match='does not match'):
            receiver.verify_authorization('base', 'stage', 'website', '123-1', 'a' * 40)
    with patch.object(receiver.sys, 'stdin', type('Input', (), {'buffer': packet()})()):
        with pytest.raises(ValueError, match='does not match'):
            receiver.verify_authorization('base', 'activate', 'manager', '123-1', 'a' * 40)
    monkeypatch.setattr(receiver.time, 'time', lambda: 1101)
    with patch.object(receiver.sys, 'stdin', type('Input', (), {'buffer': packet()})()):
        with pytest.raises(ValueError, match='expired'):
            receiver.verify_authorization('base', 'stage', 'manager', '123-1', 'a' * 40)


def test_probe_signing_does_not_authorize_deployment(tmp_path, monkeypatch):
    signer_path = Path(__file__).parents[1] / 'ops' / 'deployment' / 'sign-release.py'
    spec = importlib.util.spec_from_file_location('ow_ci_sign_probe', signer_path)
    signer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(signer)
    monkeypatch.chdir(tmp_path)
    for key, value in {'COMPONENT': 'access', 'COMMIT': '0' * 40, 'RUN_ID': '123',
                       'RUN_ATTEMPT': '1', 'MODE': 'probe', 'MIGRATIONS_PREPARED': 'false',
                       'TOKEN_LIFETIME_SECONDS': '120', 'SIGNING_KEY_PATH': 'unused'}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(signer.subprocess, 'run', lambda *args, **kwargs: None)
    signer.main()
    for role in ('base', 'storage'):
        files = list((tmp_path / f'auth-{role}').glob('*.json'))
        assert [p.name for p in files] == ['probe-signed.json']


@pytest.mark.skipif(not shutil.which('openssl'), reason='requires OpenSSL')
def test_real_signature_verification_and_stage_mode_scope(tmp_path, monkeypatch):
    import struct
    import tempfile

    signer_path = Path(__file__).parents[1] / 'ops' / 'deployment' / 'sign-release.py'
    spec = importlib.util.spec_from_file_location('ow_ci_sign', signer_path)
    signer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(signer)
    monkeypatch.chdir(tmp_path)
    private = tmp_path / 'private.pem'
    public = tmp_path / 'manager.pub'
    subprocess.run(['openssl', 'genpkey', '-quiet', '-algorithm', 'RSA', '-pkeyopt',
                    'rsa_keygen_bits:2048', '-out', str(private)], check=True)
    subprocess.run(['openssl', 'pkey', '-in', str(private), '-pubout', '-out', str(public)], check=True)
    commit = 'a' * 40
    Path('release-base.tgz').write_bytes(artifact({'manifest.json': json.dumps({
        'component': 'manager', 'role': 'base', 'commit': commit})}))
    for key, value in {'COMPONENT': 'manager', 'COMMIT': commit, 'RUN_ID': '123',
                       'RUN_ATTEMPT': '1', 'MODE': 'stage', 'MIGRATIONS_PREPARED': 'false',
                       'TOKEN_LIFETIME_SECONDS': '120', 'SIGNING_KEY_PATH': str(private)}.items():
        monkeypatch.setenv(key, value)
    signer.main()
    assert not Path('auth-base/activate.json').exists()
    auth = Path('auth-base/stage.json').read_bytes()
    sig = Path('auth-base/stage.sig').read_bytes()
    maximum = tmp_path / 'max-seconds'
    maximum.write_text('120')
    monkeypatch.setattr(receiver, 'TOKEN_MAX_SECONDS', maximum)
    monkeypatch.setattr(receiver, 'SIGNING_KEYS', tmp_path)
    original_tempdir = tempfile.TemporaryDirectory
    monkeypatch.setattr(receiver.tempfile, 'TemporaryDirectory', lambda **kwargs: original_tempdir(dir=tmp_path))

    def packet(payload):
        return io.BytesIO(struct.pack('!II', len(payload), len(sig)) + payload + sig)

    with patch.object(receiver.sys, 'stdin', type('Input', (), {'buffer': packet(auth)})()):
        assert receiver.verify_authorization('base', 'stage', 'manager', '123-1', commit) == signer.sha256(Path('release-base.tgz'))
    with patch.object(receiver.sys, 'stdin', type('Input', (), {'buffer': packet(auth + b' ')})()):
        with pytest.raises(subprocess.CalledProcessError):
            receiver.verify_authorization('base', 'stage', 'manager', '123-1', commit)


def test_cleanup_preserves_current_and_rollback_releases(tmp_path, monkeypatch):
    monkeypatch.setattr(receiver, 'ROOT', tmp_path)
    monkeypatch.setattr(receiver, 'STATE', tmp_path / 'state')
    retention = tmp_path / 'retention-hours'
    retention.write_text('1')
    monkeypatch.setattr(receiver, 'RETENTION_FILE', retention)
    parent = tmp_path / 'releases' / 'manager'
    for index in range(1, 5):
        path = parent / f'{index}-1'
        path.mkdir(parents=True)
        os.utime(path, (time.time() - 7200 + index, time.time() - 7200 + index))
    previous = {'old_venv': str(parent / '1-1' / 'venv')}
    receiver.prune_old_releases('manager', '4-1', previous)
    assert (parent / '1-1').exists()
    assert not (parent / '2-1').exists()
    assert (parent / '3-1').exists()
    assert (parent / '4-1').exists()


def test_failed_health_check_restores_checkout_and_venv(tmp_path, monkeypatch):
    old, new = 'a' * 40, 'b' * 40
    repo = tmp_path / 'repo'
    repo.mkdir()
    release = tmp_path / 'releases' / 'manager' / '123-1'
    release.mkdir(parents=True)
    (release / 'STAGED').write_text(new)
    (release / 'source.bundle').write_text('bundle')
    state = {'commit': old, 'venv': '/old/venv', 'health_checks': 0}
    monkeypatch.setattr(receiver, 'ROOT', tmp_path)
    monkeypatch.setattr(receiver, 'STATE', tmp_path / 'state')
    monkeypatch.setitem(receiver.SERVICES, 'manager', ('service', str(repo), 1234))
    dropin = tmp_path / 'systemd' / 'ow-ci.conf'
    monkeypatch.setattr(receiver, 'base_dropin', lambda service: (dropin, '[Service]\n'))
    original_is_symlink = type(repo).is_symlink
    monkeypatch.setattr(type(repo), 'is_symlink', lambda p: p.name == 'venv' or original_is_symlink(p))
    monkeypatch.setattr(receiver.os, 'readlink', lambda p: state['venv'])
    monkeypatch.setattr(receiver, 'replace_link', lambda p, target: state.update(venv=target))
    monkeypatch.setattr(receiver, 'run', lambda *args, **kwargs: None)

    def fake_git(_repo, *args, capture=False):
        if args[:2] == ('symbolic-ref', '--short'):
            return 'main\n'
        if args[:2] == ('rev-parse', 'HEAD'):
            return state['commit'] + '\n'
        if args[:2] == ('rev-parse', 'FETCH_HEAD'):
            return new + '\n'
        if args[0] == 'merge':
            state['commit'] = new
        if args[0] == 'reset':
            state['commit'] = old
        return ''

    def fake_health(*args):
        state['health_checks'] += 1
        if state['health_checks'] == 1:
            raise RuntimeError('unhealthy')

    monkeypatch.setattr(receiver, 'git', fake_git)
    monkeypatch.setattr(receiver, 'healthy', fake_health)
    with pytest.raises(RuntimeError, match='unhealthy'):
        receiver.activate('base', 'manager', '123-1', new)
    assert state['commit'] == old
    assert state['venv'] == '/old/venv'
    assert state['health_checks'] == 2
    assert not dropin.exists()
    assert not (tmp_path / 'state' / 'manager-123-1.json').exists()


def test_botfilter_rollback_restores_each_managed_file(tmp_path, monkeypatch):
    monkeypatch.setattr(receiver, 'ROOT', tmp_path)
    release = tmp_path / 'releases' / 'botfilter' / '123-1'
    backup = release / 'previous'
    backup.mkdir(parents=True)
    targets = {}
    old_hashes, new_hashes = {}, {}
    for name in ('module', 'challenge.html', 'challenge.js', 'denied.html', 'policy.lua'):
        target = tmp_path / ('target-' + name)
        target.write_text('new-' + name)
        (backup / name).write_text('old-' + name)
        targets[name] = target
        old_hashes[name] = receiver.file_hash(backup / name)
        new_hashes[name] = receiver.file_hash(target)
    monkeypatch.setattr(receiver, 'botfilter_targets', lambda: targets)
    monkeypatch.setattr(receiver, 'atomic_copy', lambda source, target: target.write_bytes(source.read_bytes()))
    monkeypatch.setattr(receiver, 'restart_nginx', lambda: None)
    recorded = []
    monkeypatch.setattr(receiver, 'write_botfilter_fingerprints', recorded.append)
    receiver.rollback_botfilter('123-1', {'old_hashes': old_hashes, 'new_hashes': new_hashes})
    assert receiver.botfilter_fingerprints(targets) == old_hashes
    assert recorded == [old_hashes]


def test_botfilter_rollback_refuses_to_overwrite_a_later_manual_change(tmp_path, monkeypatch):
    monkeypatch.setattr(receiver, 'ROOT', tmp_path)
    backup = tmp_path / 'releases' / 'botfilter' / '123-1' / 'previous'
    backup.mkdir(parents=True)
    target = tmp_path / 'module'
    target.write_text('manually changed')
    (backup / 'module').write_text('old')
    monkeypatch.setattr(receiver, 'botfilter_targets', lambda: {'module': target})
    old = receiver.file_hash(backup / 'module')
    with pytest.raises(RuntimeError, match='changed after deployment'):
        receiver.rollback_botfilter('123-1', {'old_hashes': {'module': old},
                                             'new_hashes': {'module': 'different'}})
    assert target.read_text() == 'manually changed'


def test_botfilter_activation_and_rollback_preserve_managed_assets(tmp_path, monkeypatch):
    monkeypatch.setattr(receiver, 'ROOT', tmp_path)
    monkeypatch.setattr(receiver, 'STATE', tmp_path / 'state')
    managed = tmp_path / 'state' / 'botfilter-managed.json'
    monkeypatch.setattr(receiver, 'BOTFILTER_MANAGED', managed)
    release = tmp_path / 'releases' / 'botfilter' / '123-1'
    (release / 'bin').mkdir(parents=True)
    (release / 'files').mkdir()
    targets = {}
    for name in ('module', 'challenge.html', 'challenge.js', 'denied.html', 'policy.lua'):
        target = tmp_path / ('target-' + name)
        target.write_text('old-' + name)
        candidate = release / ('bin/module.so' if name == 'module' else f'files/{name}')
        candidate.write_text('new-' + name)
        targets[name] = target
    old = receiver.botfilter_fingerprints(targets)
    managed.parent.mkdir()
    managed.write_text(json.dumps(old))
    (release / 'baseline.json').write_text(json.dumps(old))
    monkeypatch.setattr(receiver, 'botfilter_targets', lambda: targets)
    monkeypatch.setattr(receiver, 'atomic_copy', lambda source, target: target.write_bytes(source.read_bytes()))
    restarts = []
    monkeypatch.setattr(receiver, 'restart_nginx', lambda: restarts.append(True))
    commit = 'a' * 64
    receiver.activate_botfilter('storage', '123-1', commit, release)
    assert receiver.botfilter_fingerprints(targets) != old
    receiver.rollback('storage', 'botfilter', '123-1', commit)
    assert receiver.botfilter_fingerprints(targets) == old
    assert json.loads(managed.read_text()) == old
    assert len(restarts) == 2


def test_botfilter_browser_assets_and_config_are_added_and_rolled_back(tmp_path, monkeypatch):
    monkeypatch.setattr(receiver, 'ROOT', tmp_path)
    monkeypatch.setattr(receiver, 'STATE', tmp_path / 'state')
    managed = tmp_path / 'state' / 'managed.json'
    monkeypatch.setattr(receiver, 'BOTFILTER_MANAGED', managed)
    config = tmp_path / 'botfilter.toml'
    monkeypatch.setattr(receiver, 'BOTFILTER_CONFIG', config)
    original_config = 'node_mode = "issuer"\n[crawlers]\n'
    config.write_text(original_config)
    release = tmp_path / 'releases' / 'botfilter' / '123-1'
    (release / 'files').mkdir(parents=True)
    targets = {name: tmp_path / name for name in receiver.BOTFILTER_BROWSER_ASSETS.values()}
    for name in targets:
        (release / 'files' / name).write_text('new-' + name)
    managed.parent.mkdir()
    managed.write_text('{}')
    (release / 'baseline.json').write_text('{}')
    (release / 'config-baseline').write_text(receiver.file_hash(config))
    monkeypatch.setattr(receiver, 'botfilter_targets', lambda: targets)
    monkeypatch.setattr(receiver, 'atomic_copy', lambda source, target: target.write_bytes(source.read_bytes()))
    monkeypatch.setattr(receiver, 'restart_nginx', lambda: None)
    commit = 'a' * 64
    receiver.activate_botfilter('base', '123-1', commit, release)
    assert config.read_text().endswith(original_config)
    assert 'browser_check_script = "browser-check.js"' in config.read_text()
    assert receiver.botfilter_candidate_settings(config.read_text()) == config.read_text()
    assert all(path.exists() for path in targets.values())
    receiver.rollback('base', 'botfilter', '123-1', commit)
    assert config.read_text() == original_config
    assert not any(path.exists() for path in targets.values())
    assert json.loads(managed.read_text()) == {}


def test_botfilter_restart_loads_new_module_after_config_check(monkeypatch):
    commands = []
    monkeypatch.setattr(receiver, 'run', lambda *args: commands.append(args))

    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): pass
        def sendall(self, _data): pass
        def recv(self, _size): return b'HTTP/1.1 200 OK\r\n'

    monkeypatch.setattr(receiver.socket, 'create_connection', lambda *_args, **_kwargs: Connection())
    receiver.restart_nginx()
    assert commands[:2] == [('/usr/sbin/nginx', '-t'), ('systemctl', 'restart', 'nginx')]
