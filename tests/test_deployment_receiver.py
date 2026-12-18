import importlib.util
import io
import json
import os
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


def test_only_known_components_and_immutable_identifiers_are_accepted(monkeypatch):
    monkeypatch.setattr(receiver.sys, 'argv', ['receive.py', 'base'])
    monkeypatch.setenv('SSH_ORIGINAL_COMMAND', 'stage manager 123-1 ' + 'a' * 40)
    assert receiver.read_command()[1:4] == ('stage', 'manager', '123-1')
    for command in ('stage storage 123-1 ' + 'a' * 40,
                    'stage manager ../123 ' + 'a' * 40,
                    'stage manager 123-1 main', 'sh -c id'):
        monkeypatch.setenv('SSH_ORIGINAL_COMMAND', command)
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
        receiver.stage('storage', 'storage', '123-1', commit)
    assert (tmp_path / 'releases/storage/123-1/STAGED').read_text().strip() == commit


def test_archive_cannot_escape_staging_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(receiver, 'ROOT', tmp_path)
    package = artifact({'../outside': 'bad'})
    with patch.object(receiver.sys, 'stdin', type('Input', (), {'buffer': io.BytesIO(package)})()):
        with pytest.raises(ValueError, match='unsafe artifact'):
            receiver.stage('storage', 'storage', '123-1', 'a' * 40)
    assert not (tmp_path / 'outside').exists()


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
