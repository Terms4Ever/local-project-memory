"""Storage format, interrupted upgrade, exact retrieval and safe backup rotation."""
import contextlib
import gzip
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import daily_backup
import memory
import output_storage as storage
import search_index
import snapshot_archive
import transfer


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root/'state'
        self.mem = memory.Memory(self.home)
        self.addCleanup(self.mem.close)
        self.db = self.mem.db
        self.ref = memory.scope_args(None,'fixture','codex','session')
        self.content = ('Příliš žluťoučký kůň. ' * 850)+' FINALMARKER'

    def event(self,key,ref=None,text=None):
        ref = ref or self.ref
        data = {'session_id':ref['session_id'],'tool_use_id':key,'tool_name':'Synthetic',
                'tool_response':text or self.content}
        return memory.record_event(self.mem,memory.prepare_event(ref['platform'],'PostToolUse',data))

    def test_exact_unicode_search_paging_and_cross_scope_dedup(self):
        old = self.event('one')
        self.assertEqual(storage.version(self.db),3)
        info = storage.convert(self.mem)
        self.assertEqual(info['schema'],4)
        other = memory.scope_args(None,'other','claude','session')
        new = self.event('two',other)
        self.assertNotEqual(old['id'],new['id'])
        self.assertEqual(self.event('one')['id'],old['id'])
        self.assertEqual(storage.info(self.db)['unique_outputs'],1)
        self.assertEqual(storage.validate(self.db),1)
        self.assertEqual(self.mem.search(self.ref,'finalmarker')['entries'][0]['id'],old['id'])
        self.assertEqual(len(self.mem.search(other,'žluťoučký')['entries']),1)
        with self.assertRaises(ValueError):
            self.mem.read(other,[old['id']])
        offset=0
        parts=[]
        while offset is not None:
            result=self.mem.read(self.ref,[old['id']],offset=offset,limit=754)['entries'][0]
            parts.append(result['body'])
            offset=result['next_offset']
        self.assertEqual(''.join(parts),old['body'])
        self.db.execute("INSERT INTO entries_fts(entries_fts,rank) VALUES('integrity-check',1)")

    def test_recursive_row_factory_does_not_change_literals_and_notes(self):
        storage.enable(self.db)
        note = self.mem.remember(self.ref,'Large',self.content)
        small = self.event('small',text='packed:literal')
        self.assertEqual(self.mem.read(self.ref,[note['id']],limit=24000)['entries'][0]['body'],self.content)
        self.assertIn('packed:literal',small['body'])
        self.assertEqual(storage.info(self.db)['unique_outputs'],0)

    def test_interruption_then_resume_and_expand_with_new_writes(self):
        original=[self.event(str(n),text=self.content+str(n)) for n in range(4)]
        def interrupt(count):
            raise RuntimeError('interrupted')
        with patch.object(storage,'BATCH_BYTES',1):
            with self.assertRaisesRegex(RuntimeError,'interrupted'):
                storage.convert(self.mem,progress=interrupt)
        with contextlib.closing(memory.Memory(self.home)) as reopened:
            self.assertEqual(len(reopened.search(self.ref,'žluťoučký')['entries']),4)
        original.append(self.event('late'))
        storage.convert(self.mem)
        self.assertEqual(storage.convert(self.mem)['changed'],0)
        with self.assertRaisesRegex(ValueError,'expand'):
            search_index.rollback(self.db)
        self.assertEqual(storage.convert(self.mem,expanding=True)['schema'],3)
        for saved in original:
            self.assertEqual(self.mem.read(self.ref,[saved['id']],limit=24000)['entries'][0]['body'],saved['body'])
        self.assertEqual(self.db.execute("SELECT count(*) FROM entries WHERE typeof(body)='blob'").fetchone()[0],0)
        self.assertEqual(storage.convert(self.mem)['changed'],5)

    def test_batch_never_overwrites_a_concurrent_change(self):
        row=self.event('change')
        storage.enable(self.db)
        pending=next(storage.batches(self.db,False))
        with contextlib.closing(sqlite3.connect(self.mem.db_path,isolation_level=None)) as other:
            other.execute("UPDATE entries SET body='replacementmarker' WHERE id=?",(row['id'],))
        self.assertEqual(storage.convert_batch(self.db,pending,False),0)
        self.assertEqual(self.mem.search(self.ref,'replacementmarker')['entries'][0]['id'],row['id'])

    def test_rollback_prevents_orphan_and_corruption_is_detected(self):
        storage.enable(self.db)
        self.event('first')
        with self.assertRaisesRegex(ValueError,'conflict'):
            self.event('first',text=self.content+'different')
        self.assertEqual(storage.info(self.db)['unique_outputs'],1)
        self.db.execute("UPDATE output_store SET payload=x'abc0'")
        with self.assertRaisesRegex(ValueError,'compressed output'):
            storage.validate(self.db)
        with self.assertRaisesRegex(ValueError,'compressed output'):
            self.mem.search(self.ref,'FINALMARKER')
        with self.assertRaises(ValueError):
            daily_backup.run(self.mem,memory.write_json_atomic)
        self.assertFalse(list((self.home/'backups/daily').glob('*.gz')))

    def test_daily_archive_restore_and_manual_compatibility(self):
        row=self.event('save')
        old=self.mem.backup()
        storage.convert(self.mem)
        manual=self.mem.backup()
        result=daily_backup.run(self.mem,memory.write_json_atomic)
        self.assertEqual(result['format'],'gzip')
        self.assertLess(result['bytes'],Path(manual).stat().st_size)
        self.assertEqual(transfer.inventory(result['path'])[0]['id'],row['project_id'])
        for i,path in enumerate((old,manual,result['path'])):
            target=self.root/str(i)
            transfer.restore(path,target)
            with contextlib.closing(memory.Memory(target)) as restored:
                self.assertEqual(restored.read(self.ref,[row['id']],limit=24000)['entries'][0]['body'],row['body'])
                self.assertEqual(restored.search(self.ref,'finalmarker')['entries'][0]['id'],row['id'])
            with self.assertRaises(ValueError):
                transfer.restore(path,target)

    def test_pinned_daily_copy_allows_writer_without_mixing_snapshots(self):
        storage.enable(self.db)
        self.event('before')
        conn = self.db
        home = self.home
        class ConcurrentSource:
            execute = conn.execute
            def backup(self,dest,pages):
                with contextlib.closing(memory.Memory(home)) as other:
                    other.remember(str(home),'Another writer','after')
                conn.backup(dest,pages=pages)
        target=self.root/'copy.sqlite3.gz'
        with patch.object(self.mem,'db',ConcurrentSource()):
            daily_backup.snapshot(self.mem,target)
        with snapshot_archive.unpack(target) as path, contextlib.closing(sqlite3.connect(path)) as dest:
            self.assertEqual(dest.execute('SELECT count(*) FROM entries').fetchone()[0],1)
        self.assertEqual(conn.execute('SELECT count(*) FROM entries').fetchone()[0],2)

    def test_truncated_archive_never_publishes(self):
        storage.enable(self.db)
        self.event('archive')
        result=daily_backup.run(self.mem,memory.write_json_atomic)
        damaged=self.root/'damaged.sqlite3.gz'
        damaged.write_bytes(Path(result['path']).read_bytes()[:-10])
        with self.assertRaises((EOFError,ValueError,gzip.BadGzipFile)):
            transfer.restore(damaged,self.root/'dest')
        self.assertFalse((self.root/'dest/memory.sqlite3').exists())

    def test_mixed_daily_rotation_and_failed_compression(self):
        storage.enable(self.db)
        folder=self.home/'backups/daily'
        folder.mkdir(parents=True)
        for day in range(1,8):
            (folder/(f'2000-01-0{day}.sqlite3'+('.gz' if day%2 else ''))).touch()
        with patch.object(snapshot_archive,'compress',side_effect=OSError('full')):
            with self.assertRaises(OSError):
                daily_backup.run(self.mem,memory.write_json_atomic)
        self.assertEqual(len(list(folder.iterdir())),7)
        daily_backup.run(self.mem,memory.write_json_atomic)
        self.assertEqual(len(list(folder.iterdir())),7)
        self.assertFalse((folder/'2000-01-01.sqlite3.gz').exists())
        self.assertTrue((folder/'2000-01-02.sqlite3').exists())
