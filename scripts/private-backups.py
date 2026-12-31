#!/usr/bin/env python3
"""Copy private SQLite snapshots over SSH; never publish credentials to Git."""
import contextlib
import datetime as dt
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time

UTC = dt.timezone.utc
INCOMPLETE = '.publication-incomplete'
RETENTION = dt.timedelta(days=30)
MAX_ARCHIVE = 256 * 1024 * 1024
# Allow bounded space for the manifest, tar headers and record padding.
MAX_FRAMING = 1024 * 1024
NAMES = re.compile(r'(sago-media/media|minisago-mail/mail)-([0-9]{8}T[0-9]{6}Z)\.sqlite')
PERSONAL_TAILNET = 'sago-cream.github'
LABEL = 'dev.hsichen.sago-cloud-private-backups'
LOCAL_ROOT = Path.home() / 'Library/Application Support/SagoCloud/backups'


def timestamp(name):
    match = NAMES.fullmatch(name)
    if not match:
        raise RuntimeError('Unexpected backup filename')
    return dt.datetime.strptime(match[2], '%Y%m%dT%H%M%SZ').replace(tzinfo=UTC)


def verify_database(path, mail=False):
    # SQLite treats a zero-byte file as a new database and reports integrity OK.
    if path.stat().st_size == 0:
        raise RuntimeError("Empty database snapshot")
    with contextlib.closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise RuntimeError('SQLite backup failed integrity check')
        if mail:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables != {'credentials'}:
                raise RuntimeError('Mail backup must contain only encrypted credentials')
            columns = [row[1] for row in db.execute('PRAGMA table_info(credentials)')]
            if columns != ['email', 'client', 'ciphertext']:
                raise RuntimeError('Unexpected mail credential schema')


def snapshot_digest(path):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(128 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def local_manifest(root):
    known = {}
    for directory in ('sago-media', 'minisago-mail'):
        folder = root / directory
        if folder.is_symlink():
            raise RuntimeError('Unexpected local backup symlink')
        for path in folder.glob('*.sqlite'):
            name = path.relative_to(root).as_posix()
            if NAMES.fullmatch(name) and not path.is_symlink() and path.is_file() and path.stat().st_size <= MAX_ARCHIVE:
                known[name] = snapshot_digest(path)
    return known


def check_freshness(root, now):
    """Report local timestamps only, without contacting either producer."""
    marker = root / 'last-success.json'
    completed = None
    if not marker.is_symlink() and marker.is_file():
        try:
            completed = dt.datetime.fromisoformat(json.loads(marker.read_text())['completedAt'])
            if completed.tzinfo is None:
                completed = None
        except (ValueError, KeyError, TypeError):
            pass

    def report(label, date, tolerance):
        if date is None:
            print(f'{label}: missing or invalid')
            return False
        state = 'current'
        if date > now + tolerance:
            state = 'future'
        elif date < now - dt.timedelta(hours=48):
            state = 'stale'
        print(f'{label}: {state} {date.isoformat()}')
        return state == 'current'

    healthy = report('transfer', completed, dt.timedelta())
    for directory in ('sago-media', 'minisago-mail'):
        folder = root / directory
        dates = []
        if not folder.is_symlink():
            for path in folder.glob('*.sqlite'):
                name = path.relative_to(root).as_posix()
                if NAMES.fullmatch(name) and not path.is_symlink() and path.is_file() and path.stat().st_size:
                    try:
                        dates.append(timestamp(name))
                    except ValueError:
                        dates.clear()
                        break
        if not report(directory, max(dates, default=None), dt.timedelta(minutes=5)):
            healthy = False
    if (root / INCOMPLETE).exists():
        print('publication incomplete: retry with pull --force before relying on this copy')
        return False
    return healthy


def snapshot_version(path):
    # SQLite and the digest reader open the path separately. Detect replacement
    # and in-place writes across the two reads without counting access time.
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def export_backups(root, output, known=None):
    now = dt.datetime.now(UTC)
    entries = {}
    manifest = {}
    total = 0
    for directory in ('sago-media', 'minisago-mail'):
        paths = [path for path in (root / directory).glob('*.sqlite')
                 if NAMES.fullmatch(path.relative_to(root).as_posix())]
        if not paths or max(timestamp(path.relative_to(root).as_posix()) for path in paths) < now - dt.timedelta(hours=48):
            raise RuntimeError('Missing or stale ' + directory + ' backup')
        for path in sorted(paths):
            name = path.relative_to(root).as_posix()
            if timestamp(name) < now - RETENTION:
                continue
            version = snapshot_version(path)
            if path.is_symlink():
                raise RuntimeError('Unexpected backup symlink')
            verify_database(path, mail=directory == 'minisago-mail')
            data = path.read_bytes()
            if snapshot_version(path) != version:
                raise RuntimeError('Backup snapshot changed during export')
            total += len(data)
            manifest[name] = hashlib.sha256(data).hexdigest()
            if not known or known.get(name) != manifest[name]:
                entries[name] = data
            # Release unchanged bytes before reading the next snapshot.
            del data
    if total > MAX_ARCHIVE:
        raise RuntimeError('Backup export exceeds size limit')
    with tarfile.open(fileobj=output, mode='w|') as archive:
        inventory = json.dumps(manifest).encode()
        if len(inventory) > MAX_FRAMING:
            raise RuntimeError('Backup manifest exceeds size limit')
        members = [('manifest.json', inventory), *entries.items()]
        # All names fit a single tar header. Include both end blocks before rounding.
        block = tarfile.BLOCKSIZE
        size = 2 * block + sum(block + len(data) + (-len(data) % block) for _, data in members)
        if size + (-size % tarfile.RECORDSIZE) > MAX_ARCHIVE + MAX_FRAMING:
            raise RuntimeError('Backup transfer exceeds size limit')
        for name, data in members:
            member = tarfile.TarInfo(name)
            member.mode = 0o600
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))


def publish_private_file(target, data):
    pending = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    try:
        with pending:
            pending.write(data)
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(pending.name, target)
    except BaseException:
        Path(pending.name).unlink(missing_ok=True)
        raise


def import_backups(data, root, *, track_publication=False):
    if len(data) > MAX_ARCHIVE + MAX_FRAMING:
        raise RuntimeError('Backup transfer exceeds size limit')
    if len(data) % tarfile.RECORDSIZE:
        raise RuntimeError('Incomplete backup transfer')
    total = 0
    entries = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as archive:
        for member in archive:
            if (not member.isfile() or member.name in entries or member.size < 0
                    or (member.name != 'manifest.json' and not NAMES.fullmatch(member.name))):
                raise RuntimeError('Unexpected backup archive member')
            if member.name == 'manifest.json':
                if member.size > MAX_FRAMING:
                    raise RuntimeError('Backup manifest exceeds size limit')
            else:
                total += member.size
                if total > MAX_ARCHIVE:
                    raise RuntimeError('Backup payload exceeds size limit')
            entries[member.name] = archive.extractfile(member).read()
        if len(data) - archive.offset < 2 * tarfile.BLOCKSIZE or any(memoryview(data)[archive.offset:]):
            raise RuntimeError('Invalid backup trailer')
    if 'manifest.json' not in entries:
        raise RuntimeError('Backup manifest is missing')
    manifest = json.loads(entries.pop('manifest.json'))
    if (not isinstance(manifest, dict) or not set(entries).issubset(manifest)
            or any(not NAMES.fullmatch(name) for name in manifest)):
        raise RuntimeError('Backup manifest does not match archive')
    now = dt.datetime.now(UTC)
    for directory in ('sago-media', 'minisago-mail'):
        dates = [timestamp(name) for name in manifest if name.startswith(directory + '/')]
        if not dates or max(dates) < now - dt.timedelta(hours=48) or max(dates) > now + dt.timedelta(minutes=5):
            raise RuntimeError('Missing or stale ' + directory + ' backup')
    # Omitted members must still match the complete remote manifest.
    reused = {}
    for name in manifest.keys() - entries.keys():
        path = root / name
        if path.parent.is_symlink() or not path.is_file():
            raise RuntimeError('Local backup checksum mismatch')
        reused[path] = snapshot_version(path)
        if (path.is_symlink()
                or path.stat().st_size > MAX_ARCHIVE
                or snapshot_digest(path) != manifest[name]):
            raise RuntimeError('Local backup checksum mismatch')
        total += path.stat().st_size
        if total > MAX_ARCHIVE:
            raise RuntimeError('Backup payload exceeds size limit')
        verify_database(path, mail=name.startswith('minisago-mail/'))
    # Validate every file before publishing any of them. Never extract tar paths.
    with tempfile.TemporaryDirectory(prefix='sago-private-') as temporary:
        for index, (name, value) in enumerate(entries.items()):
            if hashlib.sha256(value).hexdigest() != manifest[name]:
                raise RuntimeError('Backup checksum mismatch')
            check = Path(temporary) / str(index)
            check.write_bytes(value)
            check.chmod(0o600)
            verify_database(check, mail=name.startswith('minisago-mail/'))
    for path, version in reused.items():
        if path.parent.is_symlink() or snapshot_version(path) != version:
            raise RuntimeError('Local backup snapshot changed during verification')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    # Keep the previous success record for scheduling. A failed replacement
    # can leave two individually valid files from different transfers.
    if track_publication and entries:
        publish_private_file(root / INCOMPLETE, b'')
    for name, value in entries.items():
        target = root / name
        if target.is_symlink() or target.parent.is_symlink():
            raise RuntimeError('Unexpected local backup symlink')
        target.parent.mkdir(mode=0o700, exist_ok=True)
        target.parent.chmod(0o700)
        publish_private_file(target, value)
    # Expire by snapshot date, rather than by the date a file was downloaded.
    for directory in ('sago-media', 'minisago-mail'):
        for path in (root / directory).glob('*.sqlite'):
            name = path.relative_to(root).as_posix()
            if NAMES.fullmatch(name) and timestamp(name) < now - RETENTION:
                path.unlink()
    return len(manifest)


def run(*args, check=True, payload=None):
    return subprocess.run(args, input=payload, check=check, capture_output=True, timeout=120)


def profiles(binary):
    return json.loads(run(binary, 'switch', '--list', '--json').stdout)


def selected_profile(binary):
    return next(profile for profile in profiles(binary) if profile['selected'])


@contextlib.contextmanager
def oracle_connection(binary):
    original = selected_profile(binary)
    running = json.loads(run(binary, 'debug', 'prefs').stdout)['WantRunning']
    personal = next(profile for profile in profiles(binary) if profile['tailnet'] == PERSONAL_TAILNET)

    # Preferences and status describe whichever profile was selected at the
    # time of each command. Stop before acting on a different selection.
    def require_selection(expected):
        if selected_profile(binary)['id'] != expected['id']:
            raise RuntimeError('Tailscale profile changed during backup setup')

    # No setup writes yet, so a user switch here must not trigger restoration.
    require_selection(original)
    transfer_failure = None
    try:
        if original['id'] != personal['id']:
            run(binary, 'switch', PERSONAL_TAILNET, check=False)
        if selected_profile(binary)['id'] != personal['id']:
            raise RuntimeError('Unable to select personal Tailscale profile')
        # Never change the NTHUSA profile's NAS exit-node preference.
        run(binary, 'set', '--exit-node=')
        require_selection(personal)
        run(binary, 'up')
        for _ in range(30):
            if json.loads(run(binary, 'status', '--json').stdout).get('BackendState') == 'Running':
                break
            time.sleep(1)
        else:
            raise RuntimeError('Personal Tailscale profile did not connect')
        require_selection(personal)
        try:
            yield
        except (Exception, KeyboardInterrupt) as error:
            transfer_failure = 'cancelled' if isinstance(error, KeyboardInterrupt) else 'failed'
            transfer_failure = f'transfer {transfer_failure} ({type(error).__name__})'
            raise
    finally:
        try:
            restore_profile(binary, personal, original, running)
        except Exception as error:
            if transfer_failure:
                error.backup_transfer_failure = transfer_failure
            raise


def restore_profile(binary, personal, original, running):
    if selected_profile(binary)['id'] != personal['id']:
        return
    # Selection and mutation are separate commands. Recheck before each write.
    if original['id'] != personal['id']:
        if selected_profile(binary)['id'] != personal['id']:
            return
        run(binary, 'switch', original['tailnet'], check=False)
    if selected_profile(binary)['id'] != original['id']:
        raise RuntimeError('Unable to restore original Tailscale profile')
    if selected_profile(binary)['id'] == original['id']:
        run(binary, 'up' if running else 'down')


def pull_backups(root=LOCAL_ROOT, force=False):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    with (root / '.pull.lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if force:
                print('Forced backup skipped: another pull holds the lock. Retry after it finishes.',
                      file=sys.stderr)
            return
        success = root / 'last-success.json'
        if not force and success.exists():
            completed = dt.datetime.fromisoformat(json.loads(success.read_text())['completedAt'])
            age = dt.datetime.now(UTC) - completed
            if age < dt.timedelta():
                print('Backup skipped: last success is in the future. Check the recovery Mac clock.',
                      file=sys.stderr)
            if age < dt.timedelta(hours=24):
                return
        inventory = json.dumps(local_manifest(root)).encode()
        binary = shutil.which('tailscale') or '/usr/local/bin/tailscale'
        with oracle_connection(binary):
            # DNS may settle after the profile connects. Retrying a read-only
            # export is safe and does not create another snapshot or Git commit.
            for attempt in range(4):
                result = run('/usr/bin/ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                             '-o', 'ConnectTimeout=15', 'sago-cloud',
                             'sudo -n python3 /usr/local/libexec/sago-cloud-private-backups export --incremental',
                             check=False, payload=inventory)
                if result.returncode == 0:
                    break
                if attempt == 3:
                    message = f'Oracle backup export failed (SSH exit {result.returncode})'
                    # SSH stderr can contain secrets. Only describe known exporter failures.
                    lines = (result.stderr or b'').splitlines()
                    if b'Private backup failed: Empty database snapshot' in lines:
                        message += ('. Empty snapshot blocks both streams until repaired or '
                                    'its filename timestamp is more than 30 days old')
                    for directory in ('sago-media', 'minisago-mail'):
                        if f'Private backup failed: Missing or stale {directory} backup'.encode() in lines:
                            message += f'. Check {directory} producer: missing or stale backup'
                    raise RuntimeError(message)
                time.sleep(3)
            count = import_backups(result.stdout, root, track_publication=True)
        record = json.dumps({'completedAt': dt.datetime.now(UTC).isoformat(), 'files': count}) + '\n'
        publish_private_file(success, record.encode())
        (root / INCOMPLETE).unlink(missing_ok=True)
        print('Verified %s private database snapshots off Oracle.' % count)


def install_mac():
    if sys.platform != 'darwin':
        raise RuntimeError('Install this LaunchAgent on the recovery Mac')
    application = LOCAL_ROOT.parent
    application.mkdir(parents=True, exist_ok=True, mode=0o700)
    application.chmod(0o700)
    script = application / 'private-backups.py'
    temporary = application / 'private-backups.pending'
    temporary.write_bytes(Path(__file__).read_bytes())
    temporary.chmod(0o700)
    os.replace(temporary, script)
    logs = Path.home() / 'Library/Logs/SagoCloud'
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    plist = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
    config = {'Label': LABEL, 'ProgramArguments': [shutil.which('python3') or sys.executable, str(script), 'pull'],
              'RunAtLoad': True, 'StartInterval': 3600, 'ProcessType': 'Background', 'Umask': 0o077,
              'EnvironmentVariables': {'PATH': '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'},
              'StandardOutPath': str(logs / 'private-backups.log'),
              'StandardErrorPath': str(logs / 'private-backups.log')}
    plist.write_bytes(plistlib.dumps(config))
    plist.chmod(0o600)
    domain = 'gui/%s' % os.getuid()
    run('/bin/launchctl', 'bootout', domain + '/' + LABEL, check=False)
    run('/bin/launchctl', 'bootstrap', domain, str(plist))
    print('Installed daily private backup copy with hourly retries while the Mac is awake.')


def main():
    os.umask(0o077)
    command = sys.argv[1:]
    if command == ['export']:
        export_backups(Path('/srv/sago-cloud/backups'), sys.stdout.buffer)
    elif command == ['export', '--incremental']:
        known = json.loads(sys.stdin.buffer.read(1024 * 1024))
        if not isinstance(known, dict):
            raise RuntimeError('Invalid local inventory')
        export_backups(Path('/srv/sago-cloud/backups'), sys.stdout.buffer, known)
    elif command in (['pull'], ['pull', '--force']):
        pull_backups(force='--force' in command)
    elif command == ['freshness']:
        if not check_freshness(LOCAL_ROOT, dt.datetime.now(UTC)):
            sys.exit(1)
    elif command == ['install-mac']:
        install_mac()
    else:
        raise RuntimeError('Usage: private-backups.py export|pull [--force]|freshness|install-mac')


def failure_message(error):
    # Commands and exception messages can contain private values.
    primary = getattr(error, 'backup_transfer_failure', None)
    if primary:
        return f'{primary}; profile restoration failed ({type(error).__name__})'
    return str(error)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, sqlite3.Error, tarfile.TarError) as error:
        print('Private backup failed: ' + failure_message(error), file=sys.stderr)
        sys.exit(1)
