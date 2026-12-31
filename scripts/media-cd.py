"""Installed host reconciler. Remote data selects only an immutable image."""
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.request

ROOT = Path('/usr/local/libexec/sago-cloud-media-cd')
STATE = Path('/var/lib/sago-cloud-media-cd')
BACKUPS = Path('/srv/sago-cloud/backups/sago-media')
LOCK = '/srv/sago-cloud/state/minisago-deploy/lock'
COMPOSE = 'services/sago-media-api/compose.yaml'
CLOUD = 'sago-cream/sago-cloud'
MEDIA = 'sago-cream/sago-media'
IMAGE = 'ghcr.io/' + MEDIA
PIN = re.compile(re.escape(IMAGE) + r':v([0-9]+\.[0-9]+\.[0-9]+)@(sha256:[0-9a-f]{64})')
SHA = re.compile('[0-9a-f]{40}')
CHECKS = {'deployment-socket', 'health-watch', 'regression'}


class Refused(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Refused(reason)


def run(*args, **kwargs):
    return subprocess.check_output(args, stderr=subprocess.DEVNULL, text=True, **kwargs).strip()


def fetch(url):
    with urllib.request.urlopen(url, timeout=15) as response:
        data = response.read(2**20)
        require(len(data) < 2**20, 'oversized response')
        return data


def api(path, repo=CLOUD):
    return json.loads(fetch(f'https://api.github.com/repos/{repo}/{path}'))


def main_sha():
    sha, ref = run('git', 'ls-remote', '--exit-code', f'https://github.com/{CLOUD}.git',
                   'refs/heads/main').split()
    require(SHA.fullmatch(sha) and ref == 'refs/heads/main', 'invalid main')
    return sha


def pin_at(sha, template):
    require(SHA.fullmatch(sha), 'bad revision')
    data = api(f'contents/{COMPOSE}?ref={sha}')
    require(data['type'] == 'file', 'unexpected compose type')
    content = base64.b64decode(data['content']).decode()
    match = PIN.search(content)
    require(match and content == PIN.sub(match[0], template), 'compose drift')
    return match[0]


def approved(sha, previous, target, template):
    change, = api(f'commits?sha={sha}&path={COMPOSE}&per_page=1')
    merged = change['sha']
    require(SHA.fullmatch(merged), 'invalid pin commit')
    commit = api(f'commits/{merged}')
    parent, = commit['parents']
    file, = commit['files']
    require(commit['commit']['verification']['verified'] and file['filename'] == COMPOSE
            and file['status'] == 'modified' and file['additions'] == file['deletions'] == 1
            and pin_at(parent['sha'], template) == previous and pin_at(merged, template) == target,
            'not a pin-only transition')
    link, = api(f'commits/{merged}/pulls')
    pr = api(f"pulls/{int(link['number'])}")
    head = pr['head']['sha']
    require(pr['merged'] and pr['merge_commit_sha'] == merged and pr['base']['ref'] == 'main'
            and pr['merged_by']['login'] == 'sago-cream' and SHA.fullmatch(head)
            and pr['head']['repo']['full_name'] == CLOUD and pr['changed_files'] == 1, 'untrusted merge')
    reviewed = api(f'commits/{head}')
    require(reviewed['commit']['tree'] == commit['commit']['tree']
            and reviewed['parents'] == commit['parents'], 'reviewed tree differs')
    checks = api(f'commits/{head}/check-runs?per_page=100')
    runs = checks['check_runs']
    require(checks['total_count'] == len(runs) == len(CHECKS)
            and {job['name'] for job in runs} == CHECKS
            and all(job['app']['slug'] == 'github-actions' and job['head_sha'] == head
                    and job['conclusion'] == 'success' and job['completed_at'] <= pr['merged_at']
                    for job in runs), 'checks incomplete')
    return merged, head


def release(pin):
    version, digest = PIN.fullmatch(pin).groups()
    tag = 'v' + version
    info = api('releases/tags/' + tag, MEDIA)
    asset, = [item for item in info['assets'] if item['name'] == 'image.json']
    require(info['tag_name'] == tag and not info['draft'] and not info['prerelease']
            and info['author']['login'] == asset['uploader']['login'] == 'github-actions[bot]',
            'invalid release')
    raw = fetch(f'https://github.com/{MEDIA}/releases/download/{tag}/image.json')
    source = api('git/ref/tags/' + tag, MEDIA)['object']
    require(source['type'] == 'commit' and SHA.fullmatch(source['sha'])
            and asset['digest'] == 'sha256:' + hashlib.sha256(raw).hexdigest()
            and json.loads(raw) == dict(version=version, sourceSha=source['sha'],
                                        image=IMAGE, digest=digest), 'release mismatch')
    return source['sha']


def storage():
    loop = run('findmnt', '-rn', '-o', 'SOURCE', '-t', 'ext4', '--mountpoint', '/srv/sago-media')
    require(re.fullmatch('/dev/loop[0-9]+', loop)
            and run('losetup', '-j', '/srv/sago-cloud/state/sago-media.ext4').split(':')[0] == loop,
            'wrong media mount')
    run('systemctl', 'is-active', '--quiet', 'sago-cloud-media-backup.timer')
    backups = BACKUPS.glob('media-*.sqlite')
    require(any(not p.is_symlink() and p.is_file() and p.stat().st_size
                and 0 <= time.time() - p.stat().st_mtime < 48 * 3600 for p in backups),
            'missing recent backup')


def live(pin):
    container = run('docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=sago-cloud-media-api',
                    '--filter', 'label=com.docker.compose.service=api')
    require(re.fullmatch('[0-9a-f]{12,64}', container), 'ambiguous service')
    # The index digest selects a local platform image. Compare config IDs,
    # never the multi-platform index digest with the container image ID.
    expected = run('docker', 'image', 'inspect', '--format', '{{.Id}}', IMAGE + '@' + pin.split('@')[1])
    actual = run('docker', 'container', 'inspect', '--format',
                 '{{.Image}} {{.State.Running}} {{.State.Health.Status}} '
                 '{{range .Mounts}}{{if eq .Destination "/srv/sago-media"}}{{.Source}}{{end}}{{end}}',
                 container)
    require(actual == expected + ' true healthy /srv/sago-media', 'wrong image or mount, or unhealthy')
    run('docker', 'exec', container, 'bun', '-e',
        'process.exit((await fetch("http://127.0.0.1:3000/health")).ok?0:1)')


def reconcile():
    pending = STATE / 'attempt'
    require(not pending.exists(), 'inspect previous attempt before retry')
    template = (ROOT / COMPOSE).read_text()
    previous = PIN.search(template)[0]
    record = STATE / 'verified'
    if record.exists():
        previous = json.loads(record.read_text())['pin']
    sha = main_sha()
    seen = STATE / 'seen'
    if seen.exists() and seen.read_text() == sha + previous:
        return
    target = pin_at(sha, template)
    if target == previous:
        seen.write_text(sha + previous)
        return
    merged, head = approved(sha, previous, target, template)
    source = release(target)
    storage()
    run('docker', 'pull', target)
    storage()
    live(previous)
    require(main_sha() == sha, 'main moved during pull')
    pending.write_text(json.dumps(dict(pin=target, main=sha, merged=merged, head=head, source=source)))
    run(str(ROOT / 'scripts/deploy-sago-media-api'), '--cd',
        env=dict(PATH='/usr/bin:/bin', HOME='/root', OPERATIONS_ROOT=str(ROOT),
                 SAGO_CLOUD_ROOT='/srv/sago-cloud',
                 MEDIA_IMAGE=target, COMPOSE_DISABLE_ENV_FILE='1'))
    live(target)
    storage()
    pending.replace(record)
    seen.write_text(sha + target)
    print('Verified', merged, target)


def main():
    with os.fdopen(os.open(LOCK, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        reconcile()


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        # Remote responses and Docker diagnostics can contain sensitive data.
        sys.exit('Media CD stopped: ' + (str(error) if type(error) is Refused else type(error).__name__))
