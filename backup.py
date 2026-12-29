"""Weekly copies of the database, as ordinary SQLite files in a normal folder."""
import glob
import os
import shutil
import sqlite3
import time

EVERY = 7 * 86400
KEEP = 8


def existing(folder):
    return sorted(glob.glob(os.path.join(folder, 'metrics-????-??-??.sqlite')))


def last_time(folder):
    files = existing(folder)
    if not files:
        return None
    return time.mktime(time.strptime(os.path.basename(files[-1])[8:18], '%Y-%m-%d'))


def run_if_due(db_path, folder, now=None, every=EVERY):
    """Back up when the newest copy is a week old, so restarts and downtime don't matter."""
    now = now or time.time()
    last = last_time(folder)
    # An hour's slack for daylight saving: both dates are local midnights.
    if last is not None and now - last < every - 3600:
        return None
    os.makedirs(folder, exist_ok=True)
    final = os.path.join(folder, time.strftime('metrics-%Y-%m-%d.sqlite', time.localtime(now)))
    local, partial = db_path + '.backup', final + '.partial'
    try:
        # Snapshot next to the live database first: SQLite is unreliable on Docker's Mac folder mounts.
        if os.path.exists(local):
            os.remove(local)
        src = sqlite3.connect(db_path, timeout=30)
        try:
            src.execute('VACUUM INTO ?', (local,))
        finally:
            src.close()
        check = sqlite3.connect(local)
        try:
            result = check.execute('PRAGMA integrity_check').fetchone()[0]
        finally:
            check.close()
        if result != 'ok':
            raise RuntimeError('backup failed its integrity check: ' + result)
        shutil.copyfile(local, partial)
        if os.path.getsize(partial) != os.path.getsize(local):
            raise RuntimeError('backup was not fully written')
        os.replace(partial, final)  # a dated file is always a complete one
    finally:
        for f in (local, partial):
            if os.path.exists(f):
                os.remove(f)
    for old in existing(folder)[:-KEEP]:
        try:
            os.remove(old)
        except FileNotFoundError:
            pass
    return final
