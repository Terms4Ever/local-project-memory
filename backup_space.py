"""Space checks and explicit, lossless packing of closed local snapshots."""
import contextlib
import datetime as dt
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
import uuid

import snapshot_archive
from reconcile import worker_lock


MIB = 1024**2
MANUAL = re.compile(r'memory-[0-9]{8}-[0-9]{6}-[0-9a-f]{6}\.sqlite3')
DAILY = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}\.sqlite3')


def capacity(home, db=None):
    if db is None:
        size = (home/'memory.sqlite3').stat().st_size
    else:
        size = db.execute('PRAGMA page_count').fetchone()[0] * db.execute('PRAGMA page_size').fetchone()[0]
    free = shutil.disk_usage(home).free
    needed = 2*size + 64*MIB
    return {'free_bytes':free, 'required_bytes':needed, 'missing_bytes':max(0,needed-free),
            'space':'insufficient' if free<needed else 'low' if free<needed+1024*MIB else 'ok'}


def warning(state):
    error = 'Poslední záloha paměti selhala: '+str(state['error'])[:200] if state.get('error') else ''
    if state.get('enabled') and state.get('space') in ('low','insufficient'):
        label = 'Nedostatek místa' if state['space']=='insufficient' else 'Malá rezerva místa'
        return (error+' ' if error else '') + (f"{label} pro další zálohu paměti. Volno {state['free_bytes']/1e9:.2f} GB, "
                f"potřeba {state['required_bytes']/1e9:.2f} GB. Zkontroluj backup-cleanup.")
    if error:
        return error
    if state.get('enabled') and state.get('date') and not state.get('available',True):
        return 'Poslední záloha paměti chybí nebo má jinou velikost.'
    return None


def ordinary(path):
    return not path.is_symlink() and not (getattr(path.stat(),'st_file_attributes',0) & 0x400)


def candidates(home):
    folder = home/'backups'
    if not folder.is_dir() or not ordinary(folder):
        return
    for src in sorted(folder.glob('memory-*.sqlite3')):
        if MANUAL.fullmatch(src.name):
            yield src,src.with_suffix('.sqlite3.gz')
    daily = folder/'daily'
    if not daily.is_dir() or not ordinary(daily):
        return
    for src in sorted(daily.glob('*.sqlite3')):
        # Two snapshots on the migration day can contain different history.
        # Save the earlier one separately, without replacing the daily archive.
        if (DAILY.fullmatch(src.name) and src.stem < dt.date.today().isoformat()
                and src.with_suffix('.sqlite3.gz').is_file()):
            yield src,folder/('legacy-daily-'+src.name+'.gz')


def stamp(path):
    stat = path.stat()
    if not ordinary(path) or not path.is_file() or stat.st_nlink!=1:
        raise ValueError('Not a standalone regular snapshot')
    for suffix in ('-wal','-journal'):
        sidecar=Path(str(path)+suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise ValueError('SQLite journal is active or contains pending changes')
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def pack(src, dest):
    before = stamp(src)
    if os.path.lexists(dest):
        raise FileExistsError('Archive already exists')
    if shutil.disk_usage(src.parent).free < before[2]+64*MIB:
        raise OSError('Insufficient space to pack this snapshot safely')
    with contextlib.closing(sqlite3.connect(src.as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entries'").fetchone():
            raise ValueError('Not a project memory snapshot')
    temporary = dest.with_name(dest.name+'.'+uuid.uuid4().hex+'.partial')
    try:
        # compress checks the complete decompressed stream against the source.
        digest = snapshot_archive.compress(src,temporary)
        if temporary.stat().st_size >= before[2]:
            raise ValueError('Compression would not save space')
        with temporary.open('r+b') as out:
            os.fsync(out.fileno())
        if stamp(src)!=before:
            raise ValueError('Snapshot changed during compression')
        published = stamp(temporary)
        os.link(temporary,dest)
        temporary.unlink()
        with src.open('rb') as original:
            if hashlib.file_digest(original,'sha256').hexdigest()!=digest or stamp(src)!=before:
                raise ValueError('Snapshot changed before cleanup')
        if stamp(dest)!=published:
            raise ValueError('Archive changed before cleanup')
        size = dest.stat().st_size
        src.unlink()
        return {'archive':str(dest),'bytes':size,'saved_bytes':before[2]-size,'sha256':digest}
    finally:
        temporary.unlink(missing_ok=True)


def cleanup(home, apply=False, progress=None):
    home = Path(home).resolve(strict=True)
    records = []
    with worker_lock(home, 'daily-backup.lock') as acquired:
        if not acquired:
            raise RuntimeError('Another backup operation is running.')
        for src,dest in candidates(home):
            record = {'source':str(src)}
            try:
                record['original_bytes'] = stamp(src)[2]
                if os.path.lexists(dest):
                    raise FileExistsError('Archive already exists')
                if apply:
                    record.update(pack(src,dest))
            except (OSError,ValueError,sqlite3.Error) as error:
                record['skipped']=str(error)
            records.append(record)
            if progress:
                progress(record)
    return {'applied':apply,'files':records,'saved_bytes':sum(r.get('saved_bytes',0) for r in records)}
