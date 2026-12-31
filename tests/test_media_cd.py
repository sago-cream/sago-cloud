"""Offline CD tests. Never call the live daemon, network or systemd."""
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch


class MediaCD(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.main = runpy.run_path('scripts/media-cd.py')['main']
        cd = self.main.__globals__
        self.refused = cd['Refused']
        self.lock = self.root / 'lock'
        self.lock.touch()
        cd.update(STATE=self.root, LOCK=self.lock, ROOT=Path.cwd(), BACKUPS=self.root,
                  run=self.run_command, api=self.api, fetch=lambda url: self.raw)
        self.backup = self.root / 'media-test.sqlite'
        self.backup.write_bytes(b'fixture')
        path = cd['COMPOSE']
        template = Path(path).read_text()
        self.old = cd['PIN'].search(template)[0]
        self.digest = 'sha256:' + 'a' * 64
        self.target = cd['IMAGE'] + ':v9.8.7@' + self.digest
        self.tip, merge, parent, head, source = [c * 40 for c in 'abcde']
        self.release = dict(version='9.8.7', image=cd['IMAGE'], digest=self.digest, sourceSha=source)
        self.raw = json.dumps(self.release).encode()
        bot = dict(login='github-actions[bot]')
        asset = dict(name='image.json', uploader=bot, digest='sha256:' + hashlib.sha256(self.raw).hexdigest())
        self.file = dict(filename=path, status='modified', additions=1, deletions=1)
        self.pr = dict(merged=True, merge_commit_sha=merge, merged_by=dict(login='sago-cream'),
                       base=dict(ref='main'), head=dict(sha=head, repo=dict(full_name=cd['CLOUD'])),
                       changed_files=1, merged_at='2026-12-30T02:00:00Z')
        self.checks = [dict(name=name, head_sha=head, conclusion='success', app=dict(slug='github-actions'),
                            completed_at='2026-12-30T01:00:00Z') for name in cd['CHECKS']]
        self.data = {
            f'commits?sha={self.tip}&path={path}&per_page=1': [dict(sha=merge)],
            f'commits/{merge}': dict(commit=dict(verification=dict(verified=True), tree='same'),
                                     parents=[dict(sha=parent)], files=[self.file]),
            f'commits/{merge}/pulls': [dict(number=1)],
            'pulls/1': self.pr,
            f'commits/{head}': dict(commit=dict(tree='same'), parents=[dict(sha=parent)]),
            f'commits/{head}/check-runs?per_page=100': dict(total_count=3, check_runs=self.checks),
            'releases/tags/v9.8.7': dict(tag_name='v9.8.7', draft=False, prerelease=False,
                                         author=bot, assets=[asset]),
            'git/ref/tags/v9.8.7': dict(object=dict(type='commit', sha=source)),
        }
        self.contents = {parent: template, self.tip: template.replace(self.old, self.target),
                         merge: template.replace(self.old, self.target)}
        self.calls = []
        self.applied = False
        self.healthy = True

    def api(self, path, *args):
        if path.startswith('contents/'):
            content = self.contents[path.split('=')[1]]
            return dict(type='file', content=base64.b64encode(content.encode()))
        return self.data[path]

    def run_command(self, *args, **kwargs):
        self.calls.append(args)
        if args[0] == 'git':
            return self.tip + ' refs/heads/main'
        if args[0] == 'findmnt':
            return '/dev/loop1'
        if args[0] == 'losetup':
            return '/dev/loop1: fixture'
        if args[0] == 'systemctl' or args[:2] in [('docker', 'exec'), ('docker', 'pull')]:
            return ''
        if args[:2] == ('docker', 'ps'):
            return 'f' * 12
        if args[:2] == ('docker', 'image'):
            return 'local-new' if args[-1].endswith(self.digest) else 'local-old'
        if args[:2] == ('docker', 'container'):
            if not self.applied:
                return 'local-old true healthy /srv/sago-media'
            return 'local-new true healthy /srv/sago-media' if self.healthy else 'wrong true unhealthy'
        self.assertEqual(args, (str(Path.cwd() / 'scripts/deploy-sago-media-api'), '--cd'))
        self.assertEqual(kwargs['env']['MEDIA_IMAGE'], self.target)
        self.assertEqual(kwargs['env']['SAGO_CLOUD_ROOT'], '/srv/sago-cloud')
        self.assertNotIn('COMPOSE_FILE', kwargs['env'])
        self.applied = True

    def test_once_even_with_later_unrelated_tip(self):
        with patch.dict(os.environ, MEDIA_IMAGE='untrusted', COMPOSE_FILE='untrusted'):
            self.main()
        self.assertTrue(self.applied)
        self.assertEqual(json.loads((self.root / 'verified').read_text())['pin'], self.target)
        self.calls.clear()
        self.main()
        self.assertEqual([call[0] for call in self.calls], ['git'])

    def test_busy_and_unchanged(self):
        with self.lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.main()
            self.assertFalse(self.calls)
        self.contents[self.tip] = self.contents['c' * 40]
        self.main()
        self.assertEqual([call[0] for call in self.calls], ['git'])

    def test_fail_closed(self):
        for obj, key, value in [
            (self.contents, self.tip, self.contents[self.tip] + 'extra: true'),
            (self.pr, 'merged_by', dict(login='other')),
            (self.pr, 'changed_files', 2),
            (self.checks[0], 'head_sha', '0' * 40),
            (self.checks[1], 'conclusion', 'failure'),
            (self.data['commits/' + 'd' * 40]['commit'], 'tree', 'other'),
            (self.data['git/ref/tags/v9.8.7']['object'], 'sha', '0' * 40),
            (self.data['releases/tags/v9.8.7']['assets'][0], 'digest', 'different'),
        ]:
            with self.subTest(key=key), patch.dict(obj, {key: value}), self.assertRaises(self.refused):
                self.main()
        self.backup.unlink()
        with self.assertRaisesRegex(self.refused, 'backup'):
            self.main()
        self.assertNotIn(('docker', 'pull', self.target), self.calls)
        self.assertFalse(self.applied)

    def test_mount_mismatch(self):
        def wrong_device(*args, **kwargs):
            if args[0] == 'losetup':
                return '/dev/loop2: wrong'
            return self.run_command(*args, **kwargs)

        with patch.dict(self.main.__globals__, run=wrong_device):
            with self.assertRaisesRegex(self.refused, 'mount'):
                self.main()
        self.assertFalse(self.applied)

    def test_stale_after_pull(self):
        with patch.dict(self.main.__globals__, main_sha=iter([self.tip, '0' * 40]).__next__):
            with self.assertRaisesRegex(self.refused, 'main moved'):
                self.main()
        self.assertFalse(self.applied)
        self.assertFalse((self.root / 'attempt').exists())

    def test_failed_health_freezes_retry(self):
        self.healthy = False
        with self.assertRaisesRegex(self.refused, 'unhealthy'):
            self.main()
        self.assertFalse((self.root / 'verified').exists())
        self.calls.clear()
        with self.assertRaisesRegex(self.refused, 'previous attempt'):
            self.main()
        self.assertFalse(self.calls)

    def test_real_deployer_scopes_compose(self):
        secrets = self.root / 'secrets'
        secrets.mkdir()
        (secrets / 'sago-media-api.env').write_text(
            'MEDIA_BASE_URL=https://example.test\nMEDIA_PUBLIC_URL=https://example.test\n'
            'MEDIA_ACCESS_NOTIFICATION_URL=http://bot-core:3000/api/internal/media-access-request\n'
            'MEDIA_GITHUB_CLIENT_ID=x\nMEDIA_GITHUB_CLIENT_SECRET=x\nMEDIA_OWNER_GITHUB_ID=x\n'
            'MEDIA_ACCESS_NOTIFICATION_SECRET=x\nGH_TOKEN=x\n')
        for tool, body in {
            'sudo': 'shift; exec "$@"',
            'findmnt': 'echo /dev/loop1',
            'systemctl': 'exit 1',
            'docker': 'echo "$*" >> "$LOG"; case "$*" in *"config --images") echo "$EFFECTIVE";; esac',
        }.items():
            script = self.root / tool
            script.write_text('#!/bin/sh\n' + body + '\n')
            script.chmod(0o700)
        log = self.root / 'log'
        env = dict(PATH=f'{self.root}:/usr/bin:/bin', LOG=str(log), MEDIA_IMAGE=self.target,
                   OPERATIONS_ROOT=str(Path.cwd()), SAGO_CLOUD_ROOT=str(self.root))
        for effective in ('other', self.target):
            log.write_text('')
            result = subprocess.run(['scripts/deploy-sago-media-api', '--cd'], env=dict(env, EFFECTIVE=effective))
            self.assertEqual(result.returncode == 0, effective == self.target)
            prefix = f'compose -f {Path.cwd()}/services/sago-media-api/compose.yaml '
            expected = ['info', prefix + 'config --images']
            if effective == self.target:
                expected.append(prefix + 'up -d --no-deps --no-build --pull never --wait --wait-timeout 120 api')
            self.assertEqual(log.read_text().splitlines(), expected)


if __name__ == '__main__':
    unittest.main()
