import contextlib
import datetime as dt
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('private_backups', REPO / 'scripts/private-backups.py')
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


class PrivateBackupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / 'source'
        self.target = self.root / 'target'
        self.stamp = dt.datetime.now(backup.UTC).strftime('%Y%m%dT%H%M%SZ')
        for directory, prefix in [('sago-media', 'media'), ('minisago-mail', 'mail')]:
            path = self.source / directory / (prefix + '-' + self.stamp + '.sqlite')
            path.parent.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE credentials (email TEXT PRIMARY KEY, client TEXT NOT NULL, ciphertext TEXT NOT NULL)')
                db.execute("INSERT INTO credentials VALUES ('sample@example.test', 'client', 'encrypted')")
                db.commit()

    def exported(self):
        stream = io.BytesIO()
        backup.export_backups(self.source, stream)
        return stream.getvalue()

    def test_fresh_transfer_does_not_hide_a_stalled_stream(self):
        now = dt.datetime.strptime(self.stamp, '%Y%m%dT%H%M%SZ').replace(tzinfo=backup.UTC)
        marker = self.source / 'last-success.json'
        marker.write_text(json.dumps({'completedAt': now.isoformat(), 'files': 2}))
        for directory in ('sago-media', 'minisago-mail'):
            path = next((self.source / directory).glob('*.sqlite'))
            for seconds, expected in ((-172800, 'current'), (-172801, 'stale'), (301, 'future')):
                stamp = (now + dt.timedelta(seconds=seconds)).strftime('%Y%m%dT%H%M%SZ')
                moved = path.rename(path.with_name(path.name.replace(self.stamp, stamp)))
                with contextlib.redirect_stdout(io.StringIO()) as report:
                    self.assertEqual(backup.check_freshness(self.source, now), expected == 'current')
                self.assertIn(directory + ': ' + expected, report.getvalue())
                self.assertIn('transfer: current', report.getvalue())
                moved.rename(path)

    def test_freshness_rejects_missing_or_invalid_evidence(self):
        now = dt.datetime.now(backup.UTC)
        marker = self.source / 'last-success.json'
        with contextlib.redirect_stdout(io.StringIO()) as report:
            self.assertFalse(backup.check_freshness(self.source, now))
            marker.write_text('{"completedAt":"private placeholder"}')
            self.assertFalse(backup.check_freshness(self.source, now))
            for delta in (dt.timedelta(seconds=1), -dt.timedelta(days=3)):
                marker.write_text(json.dumps({'completedAt': (now + delta).isoformat()}))
                self.assertFalse(backup.check_freshness(self.source, now))
            marker.write_text(json.dumps({'completedAt': now.isoformat()}))
            next(self.source.glob('sago-media/*.sqlite')).write_bytes(b'')
            self.assertFalse(backup.check_freshness(self.source, now))
        self.assertIn('sago-media: missing', report.getvalue())
        self.assertNotIn('private placeholder', report.getvalue())

    def test_invalid_snapshot_date_still_reports_other_stream(self):
        now = dt.datetime.now(backup.UTC)
        (self.source / 'last-success.json').write_text(json.dumps({'completedAt': now.isoformat()}))
        (self.source / 'sago-media/media-20260230T000000Z.sqlite').write_bytes(b'bad date')
        with contextlib.redirect_stdout(io.StringIO()) as report:
            self.assertFalse(backup.check_freshness(self.source, now))
        self.assertIn('sago-media: missing or invalid', report.getvalue())
        self.assertIn('minisago-mail: current', report.getvalue())

    def test_roundtrip_verifies_contents_and_preserves_private_permissions(self):
        self.assertEqual(backup.import_backups(self.exported(), self.target), 2)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o700)
        for path in self.source.glob('*/*.sqlite'):
            copied = self.target / path.relative_to(self.source)
            self.assertEqual(copied.read_bytes(), path.read_bytes())
            self.assertEqual(copied.stat().st_mode & 0o777, 0o600)

    def test_inventory_hashes_large_snapshots_through_the_last_byte(self):
        path = next(self.source.glob('sago-media/*.sqlite'))
        data = bytes(range(256)) * 2048 + b'tail'
        path.write_bytes(data)
        name = path.relative_to(self.source).as_posix()
        self.assertEqual(backup.local_manifest(self.source)[name], hashlib.sha256(data).hexdigest())

    def test_incremental_copy_reuses_only_verified_snapshots(self):
        backup.import_backups(self.exported(), self.target)
        known = backup.local_manifest(self.target)
        original = {name: (self.target / name).stat().st_ino for name in known}
        stream = io.BytesIO()
        backup.export_backups(self.source, stream, known)
        with tarfile.open(fileobj=io.BytesIO(stream.getvalue())) as archive:
            self.assertEqual(archive.getnames(), ['manifest.json'])
        self.assertEqual(backup.import_backups(stream.getvalue(), self.target), 2)
        self.assertEqual(original, {name: (self.target / name).stat().st_ino for name in known})
        file = self.target / next(iter(known))
        file.write_bytes(b'corrupt')
        with self.assertRaisesRegex(RuntimeError, 'checksum'):
            backup.import_backups(stream.getvalue(), self.target)
        repaired = io.BytesIO()
        backup.export_backups(self.source, repaired, backup.local_manifest(self.target))
        with tarfile.open(fileobj=io.BytesIO(repaired.getvalue())) as archive:
            self.assertEqual(len(archive.getnames()), 2)
        backup.import_backups(repaired.getvalue(), self.target)
        self.assertEqual(backup.local_manifest(self.target), known)

    def test_unchanged_files_still_count_toward_export_limit(self):
        known = backup.local_manifest(self.source)
        total = sum((self.source / name).stat().st_size for name in known)
        stream = io.BytesIO()
        with patch.object(backup, 'MAX_ARCHIVE', total - 1):
            with self.assertRaisesRegex(RuntimeError, 'size limit'):
                backup.export_backups(self.source, stream, known)
        self.assertEqual(stream.getvalue(), b'')

    def test_missing_mail_precedes_oversized_media(self):
        (self.source / 'minisago-mail').rename(self.source / 'missing')
        stream = io.BytesIO()
        with patch.object(backup, 'MAX_ARCHIVE', 1):
            with self.assertRaisesRegex(RuntimeError, 'Missing or stale minisago-mail'):
                backup.export_backups(self.source, stream)
        self.assertEqual(stream.getvalue(), b'')

    def test_dropped_incremental_transfer_can_be_retried(self):
        class DroppedConnection(io.BytesIO):
            def write(self, data):
                super().write(data[:512])
                raise BrokenPipeError()

        known = backup.local_manifest(self.source)
        known.pop(next(iter(known)))
        with self.assertRaises(BrokenPipeError):
            backup.export_backups(self.source, DroppedConnection(), known)
        retry = io.BytesIO()
        backup.export_backups(self.source, retry, known)
        with tarfile.open(fileobj=io.BytesIO(retry.getvalue())) as archive:
            self.assertEqual(len(archive.getnames()), 2)

    def test_corrupt_transfer_is_rejected_before_publication(self):
        data = self.exported().replace(b'encrypted', b'corrupted', 1)
        with self.assertRaisesRegex(RuntimeError, 'checksum'):
            backup.import_backups(data, self.target)
        self.assertFalse(self.target.exists())

    def test_export_rejects_change_after_database_check(self):
        path = next((self.source / 'minisago-mail').glob('*.sqlite'))
        verify = backup.verify_database

        def truncate_after_check(candidate, mail=False):
            verify(candidate, mail)
            if candidate == path:
                os.truncate(path, 4096)

        output = io.BytesIO()
        with patch.object(backup, 'verify_database', side_effect=truncate_after_check):
            with self.assertRaisesRegex(RuntimeError, 'changed'):
                backup.export_backups(self.source, output)
        self.assertEqual(output.getvalue(), b'')

    def test_reused_snapshot_replaced_between_digest_and_database_check(self):
        backup.import_backups(self.exported(), self.target)
        stream = io.BytesIO()
        backup.export_backups(self.source, stream, backup.local_manifest(self.target))
        path = next((self.target / 'minisago-mail').glob('*.sqlite'))
        replacement = self.root / 'replacement'
        replacement.write_bytes(path.read_bytes())
        with contextlib.closing(sqlite3.connect(replacement)) as db:
            db.execute("UPDATE credentials SET ciphertext = 'different'")
            db.commit()
        self.assertEqual(path.stat().st_size, replacement.stat().st_size)
        verify = backup.verify_database

        def replace_before_check(candidate, mail=False):
            if candidate == path:
                os.replace(replacement, path)
            verify(candidate, mail)

        with patch.object(backup, 'verify_database', side_effect=replace_before_check):
            with self.assertRaisesRegex(RuntimeError, 'changed'):
                backup.import_backups(stream.getvalue(), self.target)

    def test_truncated_last_database_does_not_publish_the_first(self):
        data = self.exported()
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            last = archive.getmembers()[-1]
        # A record-aligned cut passes the framing check and reaches the final payload.
        aligned = (last.offset_data // tarfile.RECORDSIZE + 1) * tarfile.RECORDSIZE
        self.assertLess(aligned, last.offset_data + last.size)
        with self.assertRaises(tarfile.ReadError):
            backup.import_backups(data[:aligned], self.target)
        self.assertFalse(self.target.exists())
        for cut in (last.offset, last.offset_data + last.size - 1):
            with self.subTest(cut=cut):
                with self.assertRaises((tarfile.ReadError, RuntimeError)):
                    backup.import_backups(data[:cut], self.target)
                self.assertFalse(self.target.exists())

    def test_export_to_closed_pipe_fails(self):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, 'wb', buffering=0) as stream:
            with self.assertRaises(BrokenPipeError):
                backup.export_backups(self.source, stream)

    def test_clock_rollback_warns_without_retrying_or_advancing_success(self):
        self.target.mkdir()
        marker = self.target / 'last-success.json'
        now = dt.datetime.now(backup.UTC)
        for offset in (dt.timedelta(minutes=4), dt.timedelta(days=3), -dt.timedelta(hours=1)):
            record = json.dumps({'completedAt': (now + offset).isoformat(), 'files': 2})
            marker.write_text(record)
            with patch.object(backup, 'oracle_connection') as connection, \
                    patch.object(backup, 'run', side_effect=AssertionError('unexpected command')), \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                backup.pull_backups(self.target)
            connection.assert_not_called()
            self.assertEqual(marker.read_text(), record)
            if offset > dt.timedelta():
                self.assertIn('last success is in the future', errors.getvalue())
            else:
                self.assertEqual(errors.getvalue(), '')

    def test_export_diagnostics_preserve_marker_and_hide_remote_text(self):
        self.target.mkdir()
        marker = self.target / 'last-success.json'
        marker.write_bytes(b'previous')
        for reason, hint in (
            ('Empty database snapshot', 'more than 30 days old'),
            ('Missing or stale sago-media backup', 'Check sago-media producer'),
            ('Missing or stale minisago-mail backup', 'Check minisago-mail producer'),
            ('Empty database snapshot private-value', None),
        ):
            stderr = f'private-value\nPrivate backup failed: {reason}\n'.encode()
            result = subprocess.CompletedProcess([], 1, stderr=stderr)
            with patch.object(backup, 'oracle_connection', return_value=contextlib.nullcontext()), \
                    patch.object(backup, 'run', return_value=result) as ssh, \
                    patch.object(backup.time, 'sleep'), self.assertRaises(RuntimeError) as error:
                backup.pull_backups(self.target, force=True)
            self.assertEqual(ssh.call_count, 4)
            self.assertEqual(marker.read_bytes(), b'previous')
            self.assertNotIn('private-value', str(error.exception))
            if hint:
                self.assertIn(hint, str(error.exception))
            else:
                self.assertEqual(str(error.exception), 'Oracle backup export failed (SSH exit 1)')

    def test_export_expiry_is_strict_even_with_newer_healthy_snapshots(self):
        now = dt.datetime.strptime(self.stamp, '%Y%m%dT%H%M%SZ').replace(tzinfo=backup.UTC)
        cutoff = now - dt.timedelta(days=30)
        empty = self.source / 'sago-media' / cutoff.strftime('media-%Y%m%dT%H%M%SZ.sqlite')
        empty.touch()
        with patch.object(backup.dt, 'datetime', wraps=dt.datetime) as clock:
            clock.now.return_value = now
            with self.assertRaisesRegex(RuntimeError, 'Empty database'):
                self.exported()
            clock.now.return_value = now + dt.timedelta(seconds=1)
            self.assertEqual(backup.import_backups(self.exported(), self.target), 2)
        self.assertTrue(empty.exists())

    def test_only_forced_pull_reports_lock_contention(self):
        self.target.mkdir()
        with (self.target / '.pull.lock').open('w') as lock, \
                patch.object(backup, 'oracle_connection') as connection, \
                patch.object(backup, 'run', side_effect=AssertionError('unexpected command')):
            backup.fcntl.flock(lock, backup.fcntl.LOCK_EX)
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                backup.pull_backups(self.target)
                self.assertEqual(errors.getvalue(), '')
                backup.pull_backups(self.target, force=True)
                self.assertIn('another pull holds the lock', errors.getvalue())
            connection.assert_not_called()
            self.assertFalse((self.target / 'last-success.json').exists())

    def test_disk_full_during_pull_preserves_success_record_and_allows_retry(self):
        self.target.mkdir()
        self.check_disk_full_retry(None)

    def test_disk_full_during_forced_replacement_preserves_marker_and_allows_retry(self):
        backup.import_backups(self.exported(), self.target)
        initial = backup.local_manifest(self.target)
        for path in self.source.glob('*/*.sqlite'):
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.execute("UPDATE credentials SET ciphertext = 'updated'")
                db.commit()
        self.check_disk_full_retry(initial)

    def check_disk_full_retry(self, initial):
        marker = self.target / 'last-success.json'
        force = initial is not None
        completed = dt.datetime.now(backup.UTC) if force else dt.datetime(2000, 1, 1, tzinfo=backup.UTC)
        previous = json.dumps({'completedAt': completed.isoformat(), 'files': 2 if force else 0})
        marker.write_text(previous)
        sync = os.fsync
        calls = 0

        def fail_second_snapshot_sync(fd):
            nonlocal calls
            if os.fstat(fd).st_size:
                calls += 1
            if calls == 2:
                raise OSError(errno.ENOSPC, 'No space left on device')
            sync(fd)

        def export(*args, payload, **kwargs):
            stream = io.BytesIO()
            backup.export_backups(self.source, stream, json.loads(payload))
            return subprocess.CompletedProcess(args, 0, stream.getvalue())

        expected = backup.local_manifest(self.source)
        with patch.object(backup, 'oracle_connection', return_value=contextlib.nullcontext()), \
                patch.object(backup, 'run', side_effect=export) as ssh:
            with patch.object(os, 'fsync', side_effect=fail_second_snapshot_sync):
                with self.assertRaises(OSError) as error:
                    backup.pull_backups(self.target, force=force)
            self.assertEqual(error.exception.errno, errno.ENOSPC)
            self.assertEqual(marker.read_text(), previous)
            partial = backup.local_manifest(self.target)
            self.assertEqual(sum(partial[k] == expected[k] for k in partial), 1)
            if force:
                self.assertEqual(partial.keys(), expected.keys())
                self.assertEqual(sum(partial[k] == initial[k] for k in partial), 1)
                # Both files still open, but only one belongs to this export.
                for name in partial:
                    backup.verify_database(self.target / name, mail=name.startswith('minisago-mail/'))
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertFalse(backup.check_freshness(self.target, dt.datetime.now(backup.UTC)))
                self.assertIn('publication incomplete', output.getvalue())
                backup.pull_backups(self.target)
                self.assertEqual(ssh.call_count, 1)
            else:
                self.assertEqual(len(partial), 1)
            backup.pull_backups(self.target, force=force)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(backup.check_freshness(self.target, dt.datetime.now(backup.UTC)))
            with patch.object(backup, 'publish_private_file', wraps=backup.publish_private_file) as publish:
                backup.pull_backups(self.target, force=True)
                self.assertEqual([call.args[0] for call in publish.call_args_list], [marker])
        self.assertEqual(backup.local_manifest(self.target), expected)
        self.assertEqual(json.loads(marker.read_text())['files'], 2)
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)

    def test_pending_oauth_tables_are_rejected(self):
        path = next((self.source / 'minisago-mail').glob('*.sqlite'))
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE flows (verifier TEXT)')
            db.commit()
        with self.assertRaisesRegex(RuntimeError, 'only encrypted credentials'):
            self.exported()

    def test_empty_media_snapshot_cannot_be_exported_or_restored(self):
        media = next(self.source.glob('sago-media/*.sqlite'))
        media.write_bytes(b'')
        # Simulate an archive produced by an older exporter with a matching digest.
        with patch.object(backup, 'verify_database'):
            data = self.exported()
        with self.assertRaisesRegex(RuntimeError, 'Empty database'):
            backup.import_backups(data, self.target)
        self.assertFalse(self.target.exists())
        with self.assertRaisesRegex(RuntimeError, 'Empty database'):
            self.exported()

    def test_missing_or_stale_backups_fail(self):
        path = next((self.source / 'minisago-mail').glob('*.sqlite'))
        path.rename(path.with_name('mail-20200101T000000Z.sqlite'))
        with self.assertRaisesRegex(RuntimeError, 'stale minisago-mail'):
            self.exported()

    def test_payload_limit_excludes_tar_framing(self):
        size = sum(p.stat().st_size for p in self.source.glob('*/*.sqlite'))
        with patch.object(backup, 'MAX_ARCHIVE', size):
            data = self.exported()
            self.assertGreater(len(data), size)
            self.assertEqual(backup.import_backups(data, self.target), 2)
        delta = io.BytesIO()
        backup.export_backups(self.source, delta, backup.local_manifest(self.target))
        with patch.object(backup, 'MAX_ARCHIVE', size - 1):
            with self.assertRaisesRegex(RuntimeError, 'payload exceeds'):
                backup.import_backups(delta.getvalue(), self.target)
            with self.assertRaisesRegex(RuntimeError, 'size limit'):
                backup.import_backups(data, self.root / 'oversize')
            self.assertFalse((self.root / 'oversize').exists())

    def test_incomplete_tar_and_excess_wire_bytes_are_rejected(self):
        data = self.exported()
        with self.assertRaises((tarfile.ReadError, RuntimeError)):
            backup.import_backups(data[:-1], self.target)
        with self.assertRaisesRegex(RuntimeError, 'trailer'):
            backup.import_backups(data[:-1] + b'x', self.target)
        with patch.object(backup, 'MAX_ARCHIVE', len(data)):
            with self.assertRaisesRegex(RuntimeError, 'transfer exceeds'):
                backup.import_backups(data + bytes(1024 * 1024 + 1), self.target)
        self.assertFalse(self.target.exists())

    def test_failed_publication_removes_staging_files(self):
        data = self.exported()
        for operation in ('fsync', 'replace'):
            with self.subTest(operation=operation):
                with patch.object(os, operation, side_effect=OSError('disk full')):
                    with self.assertRaisesRegex(OSError, 'disk full'):
                        backup.import_backups(data, self.target)
                self.assertEqual(list(self.target.glob('*/*')), [])
        self.assertEqual(backup.import_backups(data, self.target), 2)

    def test_second_file_and_marker_failures_leave_no_staging_files(self):
        self.target.mkdir()
        marker = self.target / 'last-success.json'
        marker.write_text('previous')
        result = subprocess.CompletedProcess([], 0, self.exported())
        replace = os.replace

        def fail_publication(source, target):
            if target == blocked:
                raise OSError('publication failed')
            replace(source, target)

        mail = self.target / 'minisago-mail' / ('mail-' + self.stamp + '.sqlite')
        with patch.object(backup, 'oracle_connection', return_value=contextlib.nullcontext()), \
                patch.object(backup, 'run', return_value=result):
            for blocked in (mail, marker):
                with self.subTest(blocked=blocked), patch.object(os, 'replace', side_effect=fail_publication):
                    with self.assertRaisesRegex(OSError, 'publication failed'):
                        backup.pull_backups(self.target, force=True)
                    self.assertEqual(marker.read_text(), 'previous')
                    self.assertEqual(mail.exists(), blocked == marker)
                    extras = {p.name for p in self.target.rglob('*') if p.is_file() and p.suffix != '.sqlite'}
                    self.assertEqual(extras, {'.pull.lock', marker.name, '.publication-incomplete'})

    def test_verified_no_change_retry_clears_interruption_after_marker_failure(self):
        backup.import_backups(self.exported(), self.target)
        flag = self.target / '.publication-incomplete'
        flag.touch()
        stream = io.BytesIO()
        backup.export_backups(self.source, stream, backup.local_manifest(self.target))
        result = subprocess.CompletedProcess([], 0, stream.getvalue())
        with patch.object(backup, 'oracle_connection', return_value=contextlib.nullcontext()), \
                patch.object(backup, 'run', return_value=result):
            backup.pull_backups(self.target, force=True)
        self.assertFalse(flag.exists())

    def test_expiry_uses_snapshot_date_and_leaves_current_files(self):
        old = self.target / 'sago-media/media-20200101T000000Z.sqlite'
        old.parent.mkdir(parents=True)
        old.write_text('old')
        backup.import_backups(self.exported(), self.target)
        self.assertFalse(old.exists())
        self.assertEqual(len(list(self.target.glob('*/*.sqlite'))), 2)

    def test_archive_paths_cannot_escape_destination(self):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as archive:
            member = tarfile.TarInfo('../outside')
            member.size = 1
            archive.addfile(member, io.BytesIO(b'x'))
        with self.assertRaisesRegex(RuntimeError, 'Unexpected backup archive'):
            backup.import_backups(stream.getvalue(), self.target)
        self.assertFalse((self.root / 'outside').exists())

    def test_mail_snapshot_excludes_sessions_and_preserves_ciphertext(self):
        source = self.root / 'live.sqlite'
        with contextlib.closing(sqlite3.connect(source)) as db:
            db.executescript("CREATE TABLE credentials (email TEXT PRIMARY KEY, client TEXT NOT NULL, ciphertext TEXT NOT NULL);"
                             "INSERT INTO credentials VALUES ('sample@example.test', 'client', 'encrypted');"
                             "CREATE TABLE flows (verifier TEXT); INSERT INTO flows VALUES ('private-session');")
            db.commit()
        script = (REPO / 'scripts/backup-minisago-mail-state').read_text().split("exec -T bot-core bun -e '", 1)[1].split("\n' >", 1)[0]
        data = subprocess.check_output(['bun', '-e', script], env={**os.environ, 'MINISAGO_MAIL_STORE_PATH': str(source)})
        target = self.root / 'mail.sqlite'
        target.write_bytes(data)
        backup.verify_database(target, mail=True)
        with contextlib.closing(sqlite3.connect(target)) as db:
            self.assertEqual(db.execute('SELECT ciphertext FROM credentials').fetchall(), [('encrypted',)])
        self.assertNotIn(b'private-session', data)


class TailscaleRestoreTests(unittest.TestCase):
    def test_setup_stops_when_selection_changes_between_commands(self):
        personal = backup.PERSONAL_TAILNET
        for after in ('debug', 'set', 'status'):
            with self.subTest(after=after):
                selected = 'work'
                later_writes = []
                changed = False

                def run(binary, *args, **kwargs):
                    nonlocal selected, changed
                    value = {}
                    if args == ('switch', '--list', '--json'):
                        value = [{'id': name, 'tailnet': name, 'selected': selected == name}
                                 for name in ('work', personal, 'user')]
                    elif args == ('debug', 'prefs'):
                        value = {'WantRunning': False}
                    elif args == ('status', '--json'):
                        value = {'BackendState': 'Running'}
                    else:
                        if changed:
                            later_writes.append((selected, args))
                        if args[0] == 'switch':
                            selected = args[1]
                    if args[0] == after:
                        selected = 'user'
                        changed = True
                    return subprocess.CompletedProcess(args, 0, json.dumps(value).encode())

                with patch.object(backup, 'run', side_effect=run):
                    with self.assertRaisesRegex(RuntimeError, 'profile changed'):
                        with backup.oracle_connection('stub'):
                            self.fail('transfer started after profile change')
                self.assertEqual(later_writes, [])
                self.assertEqual(selected, 'user')

    def test_late_selection_is_not_switched_or_reconnected_during_restore(self):
        work = {'id': '1', 'tailnet': 'work'}
        personal = {'id': '2', 'tailnet': backup.PERSONAL_TAILNET}
        user = {'id': '3', 'tailnet': 'user'}
        for selection, expected in (([personal, user], []),
                                    ([personal, personal, work, user], [('switch', 'work')])):
            with self.subTest(selection=selection):
                edits = []

                def stub(binary, *args, **kwargs):
                    edits.append(args)
                    return subprocess.CompletedProcess(args, 0, b'{"WantRunning":true,"BackendState":"Running"}')

                setup = [work, work, personal, personal, personal]
                with patch.object(backup, 'profiles', return_value=[work, personal]), \
                        patch.object(backup, 'selected_profile', side_effect=setup) as selected, \
                        patch.object(backup, 'run', side_effect=stub):
                    with self.assertRaisesRegex(RuntimeError, 'transfer failed'):
                        with backup.oracle_connection('stub'):
                            selected.side_effect = selection
                            edits.clear()
                            raise RuntimeError('transfer failed')
                self.assertEqual(edits, expected)

    def test_restoration_failure_reports_the_transfer_without_logging_values(self):
        personal = {'id': '1', 'tailnet': backup.PERSONAL_TAILNET}
        for primary, expected in (
            (RuntimeError('private payload'), 'transfer failed (RuntimeError)'),
            (KeyboardInterrupt('private payload'), 'transfer cancelled (KeyboardInterrupt)'),
        ):
            with self.subTest(primary=type(primary).__name__):
                restore = subprocess.CalledProcessError(1, ['private command'])

                def stub(binary, *args):
                    if args == ('down',):
                        raise restore
                    return subprocess.CompletedProcess(args, 0, b'{"WantRunning":false,"BackendState":"Running"}')

                with patch.object(backup, 'profiles', return_value=[personal]), \
                        patch.object(backup, 'selected_profile', return_value=personal), \
                        patch.object(backup, 'run', side_effect=stub):
                    with self.assertRaises(subprocess.CalledProcessError) as caught:
                        with backup.oracle_connection('stub'):
                            raise primary
                self.assertIs(caught.exception, restore)
                self.assertIs(restore.__context__, primary)
                self.assertEqual(backup.failure_message(restore),
                                 expected + '; profile restoration failed (CalledProcessError)')

    def test_original_profile_and_connection_are_restored_on_success_and_failure(self):
        for originally_running in (True, False):
            for fail in (True, False):
                with self.subTest(running=originally_running, fail=fail):
                    state = {'tailnet': 'NTHUSA', 'running': originally_running}
                    calls = []

                    def run(binary, *args, **kwargs):
                        calls.append((state['tailnet'], args))
                        value = {}
                        if args == ('switch', '--list', '--json'):
                            value = [{'id': name, 'tailnet': name, 'selected': state['tailnet'] == name}
                                     for name in ('NTHUSA', backup.PERSONAL_TAILNET)]
                        elif args == ('debug', 'prefs'):
                            value = {'WantRunning': state['running']}
                        elif args[0] == 'switch':
                            state['tailnet'] = args[1]
                        elif args[0] in ('up', 'down'):
                            state['running'] = args[0] == 'up'
                        elif args == ('status', '--json'):
                            value = {'BackendState': 'Running'}
                        return subprocess.CompletedProcess(args, 0, json.dumps(value).encode(), b'')

                    with patch.object(backup, 'run', side_effect=run):
                        try:
                            with backup.oracle_connection('tailscale'):
                                self.assertEqual(state['tailnet'], backup.PERSONAL_TAILNET)
                                if fail:
                                    raise RuntimeError('transfer failed')
                        except RuntimeError as error:
                            self.assertEqual(str(error), 'transfer failed')
                    self.assertEqual(state, {'tailnet': 'NTHUSA', 'running': originally_running})
                    self.assertEqual([name for name, args in calls if args[0] == 'set'], [backup.PERSONAL_TAILNET])


if __name__ == '__main__':
    unittest.main()
