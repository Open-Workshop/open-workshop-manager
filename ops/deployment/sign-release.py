"""Sign short-lived, service-scoped deployment operations for a tested build."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import time


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def main():
    component = os.environ['COMPONENT']
    commit = os.environ['COMMIT']
    runid = os.environ['RUN_ID'] + '-' + os.environ['RUN_ATTEMPT']
    mode = os.environ['MODE']
    reviewed = os.environ['MIGRATIONS_PREPARED'] == 'true'
    ttl = int(os.environ['TOKEN_LIFETIME_SECONDS'])
    key = Path(os.environ['SIGNING_KEY_PATH'])
    roles = {'manager': ('base',), 'website': ('base',), 'access': ('base', 'storage'),
             'storage': ('storage',), 'botfilter': ('base', 'storage')}
    if (component not in roles or mode not in {'probe', 'stage', 'deploy'} or ttl <= 0
            or not re.fullmatch(r'[0-9]+-[0-9]+', runid)
            or not re.fullmatch(r'[0-9a-f]{64}' if component == 'botfilter' else r'[0-9a-f]{40}', commit)):
        raise ValueError('invalid release parameters')
    issued = int(time.time())
    for role in roles[component]:
        digest = None
        if mode == 'probe':
            actions = ['probe-signed']
        else:
            artifact = Path(f'release-{role}.tgz')
            with tarfile.open(artifact, 'r:gz') as archive:
                item = archive.getmember('manifest.json')
                if not item.isfile() or item.size > 4096:
                    raise ValueError('invalid release manifest')
                manifest = json.load(archive.extractfile(item))
            if any(manifest.get(k) != v for k, v in
                   {'component': component, 'role': role, 'commit': commit}.items()):
                raise ValueError('release manifest does not match the tested build')
            digest = sha256(artifact)
            actions = ['stage', 'discard']
            if mode == 'deploy':
                actions.extend(['activate-reviewed' if component == 'manager' and reviewed else 'activate', 'rollback'])
        out = Path(f'auth-{role}')
        out.mkdir()
        for action in actions:
            payload = {'version': 1, 'role': role, 'component': component, 'runid': runid,
                       'commit': commit, 'action': action, 'issued': issued,
                       'expires': issued + ttl, 'sha256': digest if action == 'stage' else None}
            auth = out / f'{action}.json'
            signature = out / f'{action}.sig'
            auth.write_text(json.dumps(payload, sort_keys=True, separators=(',', ':')))
            subprocess.run(['openssl', 'dgst', '-sha256', '-sign', str(key), '-out',
                            str(signature), str(auth)], check=True)
    print(f'Signed {component} {commit} for {", ".join(roles[component])}')


if __name__ == '__main__':
    main()
