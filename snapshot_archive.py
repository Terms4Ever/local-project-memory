"""Portable daily snapshots. Verify the decompressed bytes before publishing."""
import contextlib
import gzip
import hashlib
from pathlib import Path
import shutil
import sqlite3
import tempfile

import output_storage


def compress(source, target):
    expected = hashlib.sha256()
    with source.open('rb') as src, gzip.open(target,'xb',compresslevel=1) as archive:
        for chunk in iter(lambda:src.read(1024**2), b''):
            expected.update(chunk)
            archive.write(chunk)
    with gzip.open(target,'rb') as archive:
        actual = hashlib.file_digest(archive,'sha256')
    if actual.digest()!=expected.digest():
        raise ValueError('Snapshot does not round-trip.')
    return expected.hexdigest()


@contextlib.contextmanager
def unpack(snapshot):
    source = Path(snapshot).resolve(strict=True)
    if source.suffix.lower()!='.gz':
        yield source
        return
    with tempfile.TemporaryDirectory(prefix='memory-restore-') as folder:
        raw = Path(folder)/'snapshot.sqlite3'
        with gzip.open(source,'rb') as archive, raw.open('xb') as dest:
            for chunk in iter(lambda:archive.read(1024**2), b''):
                if dest.tell()%(128*1024**2)==0 and shutil.disk_usage(folder).free < 192*1024**2:
                    raise OSError('Insufficient free space to unpack the snapshot.')
                dest.write(chunk)
        with contextlib.closing(sqlite3.connect(raw.as_uri()+'?mode=ro',uri=True)) as db:
            if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
                raise ValueError('Invalid SQLite snapshot.')
            output_storage.validate(db)
        yield raw
