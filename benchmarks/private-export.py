"""Offline, serial SQLite export benchmark. Run from the repository root."""
import contextlib
import datetime as dt
import importlib.util
import io
from pathlib import Path
import resource
import sqlite3
import statistics
import tempfile
import time
import tracemalloc

spec = importlib.util.spec_from_file_location('backup', 'scripts/private-backups.py')
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)

with tempfile.TemporaryDirectory(dir='.') as folder:
    root = Path(folder).resolve()
    now = dt.datetime.now(backup.UTC)
    for directory, prefix in [('sago-media', 'media'), ('minisago-mail', 'mail')]:
        (root / directory).mkdir()
        for day in range(30):
            stamp = (now - dt.timedelta(days=day)).strftime('%Y%m%dT%H%M%SZ')
            path = root / directory / f'{prefix}-{stamp}.sqlite'
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE credentials (email, client, ciphertext)')
                db.execute("INSERT INTO credentials VALUES ('fixture', 'test', zeroblob(2097152))")
                db.commit()
    known = backup.local_manifest(root)
    print('source bytes', sum((root / name).stat().st_size for name in known))
    connect = sqlite3.connect
    statements = []

    def counted_connect(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    backup.sqlite3.connect = counted_connect
    for changed in (0, 1):
        if changed:
            known.pop(next(iter(known)))
        times = []
        for _ in range(5):
            statements.clear()
            out = io.BytesIO()
            tracemalloc.start()
            start = time.perf_counter()
            backup.export_backups(root, out, known)
            times.append(round((time.perf_counter() - start) * 1000, 1))
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
        print('changed', changed, 'median ms', statistics.median(times), 'peak Python bytes', peak,
              'tar bytes', out.tell(), 'SQL statements', len(statements),
              'process max RSS (KiB on Linux)', resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
