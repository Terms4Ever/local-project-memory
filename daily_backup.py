"""One verified SQLite snapshot per local day of activity, shared by both hosts."""
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

from reconcile import worker_lock
import backup_space
import output_storage
import snapshot_archive


def enabled(home):
    config = home/'daily-backup.json'
    return config.exists() and json.loads(config.read_bytes()).get('enabled') is True


def status(home, db=None):
    path = home/'daily-backup-status.json'
    try:
        state = json.loads(path.read_bytes()) if path.exists() else {}
        if not isinstance(state,dict):
            raise ValueError('Invalid daily backup status.')
        state['enabled'] = enabled(home)
        if state.get('path'):
            target = Path(state['path'])
            state['available'] = target.is_file() and target.stat().st_size==state.get('bytes')
        if db is not None or (home/'memory.sqlite3').exists():
            state.update(backup_space.capacity(home,db))
        state['warning'] = backup_space.warning(state)
        return state
    except (OSError, ValueError, AttributeError, TypeError) as error:
        return {'error': str(error),'warning': 'Nelze ověřit zálohu paměti: '+str(error)[:150]}


def kick(home):
    state = status(home)
    if not state.get('enabled'):
        return
    today = dt.date.today().isoformat()
    if state.get('date') == today and state.get('available'):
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
    temporary = target.parent/'snapshot.partial'
    packed = target.parent/'snapshot.partial.gz'
    packed.unlink(missing_ok=True)
    # The daily lock excludes other writers. A killed backup may leave SQLite sidecars.
    for suffix in ('', '-journal', '-wal', '-shm'):
        Path(str(temporary) + suffix).unlink(missing_ok=True)
    capacity = backup_space.capacity(mem.home,mem.db)
    if capacity['missing_bytes']:
        raise OSError(f"Insufficient free space for daily snapshot: missing {capacity['missing_bytes']} bytes")
    try:
        with contextlib.closing(sqlite3.connect(temporary)) as dest:
            # Pin one consistent read snapshot so active writers do not restart the backup.
            mem.db.execute('BEGIN')
            try:
                mem.db.execute('SELECT max(id) FROM entries').fetchone()
                mem.db.backup(dest, pages=1024)
            finally:
                mem.db.execute('ROLLBACK')
            dest.execute('PRAGMA journal_mode=DELETE')
            output_storage.validate(dest)
            if dest.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or dest.execute('PRAGMA foreign_key_check').fetchone():
                raise sqlite3.DatabaseError('Daily snapshot failed validation')
        if target.suffix=='.gz':
            snapshot_archive.compress(temporary,packed)
            os.replace(packed,target)
        else:
            os.replace(temporary,target)
    finally:
        temporary.unlink(missing_ok=True)
        packed.unlink(missing_ok=True)


def run(mem, write_status):
    folder = mem.home/'backups'/'daily'
    state_file = mem.home/'daily-backup-status.json'
    with worker_lock(mem.home, 'daily-backup.lock') as acquired:
        if not acquired:
            return {'busy': True}
        today = dt.date.today().isoformat()
        suffix = '.sqlite3.gz' if output_storage.version(mem.db)==4 else '.sqlite3'
        target = folder/(today+suffix)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            previous = status(mem.home,mem.db)
            if (previous.get('date') != today or not previous.get('available')
                    or previous.get('path') != str(target)):
                snapshot(mem, target)
            copies = {}
            for path in folder.glob('*.sqlite3*'):
                match = re.fullmatch(r'([0-9]{4}-[0-9]{2}-[0-9]{2})\.sqlite3(?:\.gz)?', path.name)
                if match and path.is_file() and not path.is_symlink():
                    copies.setdefault(match[1], []).append(path)
            for day in sorted(key for key in copies if key != today)[:-6]:
                for old in copies[day]:
                    old.unlink()
            result = {'date': today, 'path': str(target), 'bytes': target.stat().st_size,
                      'format':'gzip' if suffix.endswith('.gz') else 'sqlite',
                      'retained': min(7, len(copies))}
            write_status(state_file, result)
            return result
        except Exception as error:
            write_status(state_file, {'error': str(error), 'failed_at':dt.datetime.now().astimezone().isoformat(),
                                      'retry_after': time.time() + 3600})
            raise
