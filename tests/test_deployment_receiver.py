import importlib.util
import io
import json
import tarfile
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
    with patch.object(receiver.sys, 'stdin', type('Input', (), {'buffer': io.BytesIO(package)})()):
        receiver.stage('storage', 'storage', '123-1', commit)
    assert (tmp_path / 'releases/storage/123-1/STAGED').read_text().strip() == commit


def test_archive_cannot_escape_staging_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(receiver, 'ROOT', tmp_path)
    package = artifact({'../outside': 'bad'})
    with patch.object(receiver.sys, 'stdin', type('Input', (), {'buffer': io.BytesIO(package)})()):
        with pytest.raises(ValueError, match='unsafe artifact'):
            receiver.stage('storage', 'storage', '123-1', 'a' * 40)
    assert not (tmp_path / 'outside').exists()
