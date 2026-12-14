"""One verified SQLite snapshot per local day of activity, shared by both hosts."""
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time

from reconcile import worker_lock


def enabled(home):
    config = home/'daily-backup.json'
    return config.exists() and json.loads(config.read_bytes()).get('enabled') is True


def status(home):
    path = home/'daily-backup-status.json'
    try:
        state = json.loads(path.read_bytes()) if path.exists() else {}
        return {**state, 'enabled': enabled(home)}
    except (OSError, ValueError, AttributeError) as error:
        return {'error': str(error)}


def kick(home):
    state = status(home)
    if not state.get('enabled'):
        return
    today = dt.date.today().isoformat()
    if state.get('date') == today and (home/'backups'/'daily'/f'{today}.sqlite3').exists():
        return
    if time.time() < state.get('retry_after', 0):
        return
    with worker_lock(home, 'daily-backup.lock') as available:
        if not available:
            return
    subprocess.Popen([sys.executable, str(Path(__file__).with_name('memory.py')),
                      '--home', str(home), 'daily-backup'], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), close_fds=True)


def snapshot(mem, target):
    temporary = target.with_suffix('.partial')
    # The daily lock excludes other writers. A killed backup may leave SQLite sidecars.
    for suffix in ('', '-journal', '-wal', '-shm'):
        Path(str(temporary) + suffix).unlink(missing_ok=True)
    required = mem.db.execute('PRAGMA page_count').fetchone()[0] * mem.db.execute('PRAGMA page_size').fetchone()[0]
    if shutil.disk_usage(target.parent).free < required + 64 * 1024**2:
        raise OSError('Insufficient free space for daily snapshot')
    try:
        with contextlib.closing(sqlite3.connect(temporary)) as dest:
            mem.db.backup(dest, pages=1024)
            dest.execute('PRAGMA journal_mode=DELETE')
            if dest.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or dest.execute('PRAGMA foreign_key_check').fetchone():
                raise sqlite3.DatabaseError('Daily snapshot failed validation')
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def run(mem, write_status):
    folder = mem.home/'backups'/'daily'
    state_file = mem.home/'daily-backup-status.json'
    with worker_lock(mem.home, 'daily-backup.lock') as acquired:
        if not acquired:
            return {'busy': True}
        today = dt.date.today().isoformat()
        target = folder/f'{today}.sqlite3'
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if status(mem.home).get('date') != today or not target.exists():
                snapshot(mem, target)
            copies = sorted(path for path in folder.glob('*.sqlite3')
                            if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', path.stem)
                            and path.is_file() and not path.is_symlink())
            for old in [path for path in copies if path != target][:-6]:
                old.unlink()
            result = {'date': today, 'path': str(target), 'bytes': target.stat().st_size,
                      'retained': min(7, len(copies))}
            write_status(state_file, result)
            return result
        except Exception as error:
            write_status(state_file, {'error': str(error), 'retry_after': time.time() + 3600})
            raise
