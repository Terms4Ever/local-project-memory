"""Version 4: lossless, content-addressed storage of large tool output.

Only event bodies can be references. A TEXT value is always literal and a BLOB
is the binary SHA-256 digest of the complete UTF-8 body. FTS indexes plain text.
"""
import contextlib
import hashlib
import shutil
import sqlite3
import zlib

import search_index
from reconcile import worker_lock

THRESHOLD = 4096
BATCH_BYTES = 8 * 1024**2


def version(db):
    return db.execute('PRAGMA user_version').fetchone()[0]


def decode(db, key):
    row = db.execute('SELECT payload,raw_size FROM output_store WHERE digest=?', (key,)).fetchone()
    if row is None:
        raise ValueError('Missing compressed output.')
    try:
        raw = zlib.decompress(row[0])
    except zlib.error as exc:
        raise ValueError('Invalid compressed output.') from exc
    if len(raw) != row[1] or hashlib.sha256(raw).digest() != key:
        raise ValueError('Output length or SHA-256 mismatch.')
    return raw.decode('utf8')


def entry_row(cursor, values):
    # Old and new clients can insert literal TEXT while migration is running.
    # Hydrate only actual body columns, never arbitrary binary values.
    for index,value in enumerate(values):
        if isinstance(value,bytes) and cursor.description[index][0]=='body':
            values = values[:index] + (decode(cursor.connection,value),) + values[index+1:]
    return sqlite3.Row(cursor,values)


def enable(db):
    with search_index.transaction(db):
        if version(db)==4:
            return
        if version(db)!=3 or (search_index.state(db) or {}).get('stage')!='ready':
            raise ValueError('Run optimize before enabling compressed storage.')
        db.execute("""CREATE TABLE output_store(
            digest BLOB PRIMARY KEY CHECK(length(digest)=32),
            raw_size INTEGER NOT NULL, payload BLOB NOT NULL) WITHOUT ROWID""")
        db.execute('PRAGMA user_version=4')


def encode(text):
    raw = text.encode('utf8')
    if len(raw)<THRESHOLD:
        return None
    data = zlib.compress(raw, 3)
    if len(data)+128 >= len(raw):
        return None
    return hashlib.sha256(raw).digest(),len(raw),data


def store(db, encoded):
    key,size,data = encoded
    db.execute('INSERT OR IGNORE INTO output_store VALUES(?,?,?)',(key,size,data))
    return key


def save_body(db, kind, text):
    if kind=='event' and len(text)>=THRESHOLD//4 and version(db)==4:
        encoded = encode(text)
        if encoded:
            return store(db,encoded)
    return text


def info(db):
    if version(db)!=4:
        return {'enabled':False}
    count,original,packed = db.execute(
        'SELECT count(*),coalesce(sum(raw_size),0),coalesce(sum(length(payload)),0) FROM output_store'
    ).fetchone()
    return {'enabled':True, 'threshold_bytes':THRESHOLD, 'unique_outputs':count,
            'unique_plain_bytes':original, 'packed_bytes':packed}


def validate(db):
    if version(db)!=4:
        return 0
    count = 0
    for key, in db.execute('SELECT digest FROM output_store'):
        decode(db,key)
        count += 1
    # Compare against the independent UTF-8 digest recorded by the search index.
    bad = db.execute("""SELECT e.id FROM entries e
        LEFT JOIN output_store o ON e.body=o.digest
        LEFT JOIN search_documents s ON s.entry_id=e.id
        WHERE typeof(e.body)='blob' AND (e.kind!='event' OR o.digest IS NULL
          OR s.body_sha256 IS NULL OR lower(hex(e.body))<>s.body_sha256) LIMIT 1""").fetchone()
    if bad:
        raise ValueError('Invalid compressed reference for entry '+str(bad[0]))
    return count


def batches(db, expanding):
    last = 0
    target = db.execute('SELECT coalesce(max(id),0) FROM entries').fetchone()[0]
    condition = "typeof(body)='blob'" if expanding else "typeof(body)='text' AND length(cast(body AS BLOB))>=4096"
    while last<target:
        batch = []
        size = 0
        with contextlib.closing(db.execute(
            "SELECT id,body AS stored FROM entries WHERE id>? AND id<=? AND kind='event' AND "+
            condition+" ORDER BY id LIMIT 256",(last,target))) as cursor:
            for eid,value in cursor:
                batch.append((eid,value))
                size += len(value)
                if size>=BATCH_BYTES:
                    break
        if not batch:
            break
        last = batch[-1][0]
        yield batch


def convert_batch(db,batch,expanding):
    # Expensive work happens before acquiring the writer lock. Recheck the
    # old value and the indexed digest inside the transaction before replacing.
    prepared = []
    for eid,old in batch:
        if expanding:
            value = decode(db,old)
        else:
            value = encode(old)
            if value is None:
                continue
        prepared.append((eid,old,value))
    changed = 0
    with search_index.transaction(db):
        for eid,old,value in prepared:
            key = old if expanding else value[0]
            match = db.execute("""SELECT 1 FROM entries e
                JOIN search_documents s ON s.entry_id=e.id
                WHERE e.id=? AND e.kind='event' AND e.body=? AND s.body_sha256=?
                AND NOT EXISTS(SELECT 1 FROM search_dirty WHERE entry_id=e.id)""",
                (eid,old,key.hex())).fetchone()
            if not match:
                continue
            if not expanding:
                value = store(db,value)
                if decode(db,value)!=old:
                    raise ValueError('Failed lossless compression check.')
            db.execute('UPDATE entries SET body=? WHERE id=?',(value,eid))
            # The full text, scope and category were verified to be unchanged.
            db.execute('DELETE FROM search_dirty WHERE entry_id=?',(eid,))
            changed += 1
    return changed


def convert(mem, expanding=False, progress=None):
    db = mem.db
    with worker_lock(mem.home,'storage.lock') as acquired:
        if not acquired:
            raise RuntimeError('A storage conversion is already running.')
        if expanding and version(db)==3:
            return {'changed':0,'schema':3}
        if shutil.disk_usage(mem.home).free < mem.db_path.stat().st_size*3 + 64*1024**2:
            raise OSError('Insufficient free space for conversion and VACUUM.')
        if not expanding:
            search_index.optimize(db)
            enable(db)
        while search_index.sync(db,256):
            pass
        changed = 0
        for batch in batches(db,expanding):
            changed += convert_batch(db,batch,expanding)
            if progress:
                progress(changed)
        while search_index.sync(db,256):
            pass
        validate(db)
        if expanding:
            with search_index.transaction(db):
                if db.execute("SELECT 1 FROM entries WHERE typeof(body)='blob' LIMIT 1").fetchone():
                    raise RuntimeError('New compressed writes detected. Pause writers and rerun expand.')
                db.execute('DROP TABLE output_store')
                db.execute('PRAGMA user_version=3')
        # SQLite publishes the rebuilt file transactionally. A busy database
        # can retry this step without repeating any committed conversions.
        db.execute('VACUUM')
        db.execute('PRAGMA wal_checkpoint(PASSIVE)')
        if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or db.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('Database validation failed after storage conversion.')
        return {'schema':version(db),'changed':changed,'storage':info(db),
                'database_bytes':db.execute('PRAGMA page_size').fetchone()[0]*db.execute('PRAGMA page_count').fetchone()[0]}
