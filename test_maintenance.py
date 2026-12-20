"""Synthetic maintenance, alert, reconciliation and work-report regressions."""
import contextlib
import datetime as dt
import gzip
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import backup_space
import daily_backup
import memory
import reconcile
import snapshot_archive
import transfer
import work_report


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.home=self.root/'profile'
        self.mem=memory.Memory(self.home)
        self.addCleanup(self.mem.close)
        self.db=self.mem.db
        self.cwd=self.root/'sample'
        self.cwd.mkdir()
        self.mem.register(str(self.cwd))
        self.ref=memory.scope_args(str(self.cwd),'synthetic','codex','project')
        self.tool='project_memory_remember'
        self.note=dict(self.ref,kind='handoff',title='Export',text='Zkouška českého textu.',request_id='same')
        memory.write_json_atomic(self.home/'daily-backup.json',{'enabled':True})

    def save(self,**kw):
        return memory.dispatch(self.mem,self.tool,dict(self.note,**kw))

    def report(self,mode='meeting'):
        return memory.dispatch(self.mem,'project_memory_report',dict(self.ref,mode=mode))

    def failed(self,args,ident='old',ago=15):
        stamp=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=ago)).isoformat()
        call=dict(input=args,name=self.tool,platform='codex',sid='synthetic',cwd=str(self.cwd),timestamp=stamp,id=ident)
        msg='legacy error'+reconcile.attempt_marker(memory,args)
        self.db.execute("INSERT INTO memory_diagnostics(created_at,stage,tool,message) VALUES(?,?,?,?)",
                        (stamp,'mcp',self.tool,msg))
        name=memory.digest('test.jsonl:'+ident)+'.json'
        path=self.home/'transcript-rejected'/name
        memory.write_json_atomic(path,{'call':call,'path':'test.jsonl','is_error':True,'result':{'isError':True}})
        return path

    def recover(self):
        reconcile.run(self.mem,memory,{'roots':{},'since':'2026-01-01'})

    def test_cleanup_roundtrip_and_same_day_two_different_backups(self):
        self.save()
        manual=Path(self.mem.backup())
        folder=manual.parent/'daily'
        folder.mkdir()
        old=folder/'2020-05-01.sqlite3'
        shutil.copyfile(manual,old)
        newer=folder/'2020-05-01.sqlite3.gz'
        newer.write_bytes(b'other contents')
        original=manual.read_bytes()
        self.assertEqual(len(backup_space.cleanup(self.home)['files']),2)
        self.assertTrue(old.exists())
        result=backup_space.cleanup(self.home,True)
        self.assertTrue(result['saved_bytes']>0)
        for entry in result['files']:
            self.assertEqual(gzip.decompress(Path(entry['archive']).read_bytes()),original)
            self.assertFalse(Path(entry['source']).exists())
        self.assertEqual(newer.read_bytes(),b'other contents')
        self.assertTrue(transfer.inventory(result['files'][0]['archive']))
        self.assertEqual(backup_space.cleanup(self.home,True)['files'],[])

    def test_cleanup_preserves_active_unrelated_and_existing_files(self):
        src=Path(self.mem.backup())
        extra=src.with_name('customer.sqlite3')
        extra.write_bytes(b'unrelated')
        journal=Path(str(src)+'-wal')
        journal.write_bytes(b'active')
        self.assertEqual(backup_space.cleanup(self.home,True)['saved_bytes'],0)
        journal.unlink()
        archive=Path(str(src)+'.gz')
        archive.write_bytes(b'keep')
        self.assertEqual(backup_space.cleanup(self.home,True)['saved_bytes'],0)
        self.assertTrue(src.exists())
        self.assertEqual(archive.read_bytes(),b'keep')
        self.assertEqual(extra.read_bytes(),b'unrelated')

    def test_cleanup_on_low_space_lock_failure_and_mutation(self):
        src=Path(self.mem.backup())
        with patch.object(backup_space.shutil,'disk_usage',return_value=shutil.disk_usage(self.home)._replace(free=0)):
            self.assertIn('skipped',backup_space.cleanup(self.home,True)['files'][0])
        with reconcile.worker_lock(self.home,'daily-backup.lock'):
            with self.assertRaises(RuntimeError):
                backup_space.cleanup(self.home,True)
        with patch.object(snapshot_archive,'compress',side_effect=OSError('full')):
            self.assertEqual(backup_space.cleanup(self.home,True)['saved_bytes'],0)
        compress=snapshot_archive.compress
        def changed(path,target):
            digest=compress(path,target)
            with path.open('ab') as stream:
                stream.write(b'changed')
            return digest
        with patch.object(snapshot_archive,'compress',side_effect=changed):
            self.assertEqual(backup_space.cleanup(self.home,True)['saved_bytes'],0)
        self.assertTrue(src.exists())
        self.assertFalse(list(src.parent.glob('*.partial')))

    def test_exact_capacity_and_failed_backup_alert_and_recovery(self):
        usage=shutil.disk_usage(self.home)
        need=backup_space.capacity(self.home,self.db)['required_bytes']
        with patch.object(backup_space.shutil,'disk_usage',return_value=usage._replace(free=need-1)):
            state=self.mem.status()['daily_backup']
            self.assertEqual((state['missing_bytes'],state['space']),(1,'insufficient'))
            self.assertIn('Nedostatek místa',self.mem.context(self.ref))
            with self.assertRaises(OSError):
                daily_backup.run(self.mem,memory.write_json_atomic)
        self.assertIn('záloha paměti selhala',self.mem.context(self.ref))
        with patch.object(backup_space.shutil,'disk_usage',return_value=usage._replace(free=need)):
            self.assertEqual(backup_space.capacity(self.home,self.db)['space'],'low')
        with patch.object(backup_space.shutil,'disk_usage',return_value=usage._replace(free=need+2**31)):
            daily_backup.run(self.mem,memory.write_json_atomic)
            self.assertFalse(self.mem.status()['daily_backup']['warning'])

    def test_damaged_daily_copy_replaced_only_after_success(self):
        state=daily_backup.run(self.mem,memory.write_json_atomic)
        file=Path(state['path'])
        file.write_bytes(b'bad')
        self.assertIn('velikost',self.mem.context(self.ref))
        with patch.object(daily_backup,'snapshot',side_effect=OSError('failed')):
            with self.assertRaises(OSError):daily_backup.run(self.mem,memory.write_json_atomic)
        self.assertEqual(file.read_bytes(),b'bad')
        daily_backup.run(self.mem,memory.write_json_atomic)
        self.assertTrue(self.mem.status()['daily_backup']['available'])

    def test_uuid_empty_fields_and_aliases_are_idempotent(self):
        key='12345678-9abc-4def-8012-3456789abcde'
        first=self.save(task_id=key,work={'status':'completed','next_step':'  ','waiting_for':None,'decision_needed':'Žádné'})
        second=self.save(work={'status':'done','key':key})
        self.assertEqual(first['id'],second['id'])
        self.assertEqual(first['work_check']['missing'],[])
        self.assertEqual(self.report()['items'][0]['key'],'work/'+key)
        self.assertEqual(self.report('open')['total'],0)
        with self.assertRaises(ValueError):
            self.save(task_id=key,work={'key':'different'})
        with self.assertRaises(ValueError):
            self.save(task_id='wrong')
        self.assertNotIn('[Mantis',first['title'])

    def test_non_mantis_work_joins_the_correct_document(self):
        day=dt.date.today().strftime('%d. %m. %Y')
        docs=self.cwd/'docs'
        docs.mkdir()
        (docs/'00-stav-projektu.md').write_text(day+' [Test](ukoly/bez-mantis/demo.md). Čeká na výsledek.',encoding='utf8')
        self.save(task_id='bez-mantis/demo',work={'status':'partial'})
        rows=self.report()['items']
        self.assertEqual(len(rows),1)
        self.assertEqual((rows[0]['key'],rows[0]['line']),('bez-mantis/demo',1))
        with self.assertRaises(ValueError):
            self.save(task_id='bez-mantis/../foreign')

    def test_handoff_quality_and_real_partial_follow_up(self):
        saved=self.save(work={'status':'partial','next_step':'Nic.'})
        self.assertEqual(saved['work_check']['status'],'open')
        self.assertIn('next_step',saved['work_check']['missing'])
        self.assertIn('supersedes',saved['work_check']['notice'])
        step='Převzít testovací fakturu'
        fixed=self.save(request_id='fixed',supersedes=saved['id'],work={'status':'partial','waiting_for':'Petr','next_step':step})
        self.assertEqual(fixed['work_check']['missing'],[])
        self.assertEqual(self.report()['items'][0]['status'],'waiting')
        self.assertIn(step,self.report()['text'])
        self.assertEqual(self.save(request_id='ambiguous',work={})['work_check']['missing'],['status','next_step'])

    def test_legacy_meeting_suppresses_placeholder_and_preserves_real_work(self):
        body='WORK/1 '+json.dumps({'status':'done','waiting_for':'Nic','decision_needed':'ŽÁDNÉ.','next_step':'N/A'})+'\nZkouška.'
        self.mem.remember(self.ref,'Result',body,'handoff','old')
        report=self.report()
        self.assertIn('Hotovo',report['text'])
        for label in ('Čeká na podklady','K rozhodnutí','Nic','ŽÁDNÉ','N/A'):
            self.assertNotIn(label,report['text'])
        self.save(work={'status':'ready','decision_needed':'Žádné další kroky bez souhlasu vedení','waiting_for':'Podpis zákazníka'})
        self.assertIn('Podpis zákazníka',self.report()['text'])
        self.assertIn('souhlasu vedení',self.report()['text'])

    def test_old_log_inference_and_explicit_status(self):
        cases=[('Vlastník žádá vyčkat.','waiting'),('Zůstávají otevřené dvě chyby.','open'),
               ('Předání je připravené k převzetí.','ready'),('Je potřeba rozhodnout o termínu.','decision'),
               ('Stav: hotovo.','done'),('Předání není připravené k převzetí.','unknown'),
               ('Žádné rozpracované běhy.','unknown'),('Test prošel.','unknown')]
        for text,expected in cases:
            with self.subTest(text=text):
                self.assertEqual(work_report.classify(text,{}),expected)
        self.assertEqual(work_report.classify('Zbývá měření.',{'status':'done'}),'done')

    def test_receipt_without_ticket_preserves_history_and_resolves_placeholders(self):
        raw=dict(self.note,task_id='12345678-9abc-4def-8012-3456789abcde',
                 work={'status':'completed','waiting_for':None,'decision_needed':''})
        path=self.failed(raw)
        body='WORK/1 '+json.dumps({'status':'done','waiting_for':'Nic','decision_needed':'Žádné'},ensure_ascii=False,sort_keys=True)+'\n'+self.note['text']
        saved=self.mem.remember(self.ref,'Export',body,'handoff','same')
        self.recover()
        self.recover()
        self.assertFalse(path.exists())
        self.assertEqual(self.mem.status()['unresolved_diagnostics'],[])
        self.assertEqual(self.mem.read(self.ref,[saved['id']])['entries'][0]['body'],body)
        self.assertEqual(self.save(work={'status':'done'})['id'],saved['id'])

    def test_unique_later_receipt_across_request_ids(self):
        work={'status':'partial','waiting_for':'kolega','next_step':'Předat potvrzení'}
        path=self.failed(dict(self.note,task_id=4567,work=work))
        self.save(task_id=4567,request_id='new-id',work=dict(work,status='waiting'))
        self.recover()
        self.assertFalse(path.exists())
        self.assertFalse(self.mem.status()['unresolved_diagnostics'])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM entries WHERE source='note'").fetchone()[0],1)

    def test_multiple_candidates_never_create_an_extra_historical_copy(self):
        args=dict(self.note,task_id=4321,work={'status':'partial'})
        path=self.failed(args)
        item=json.loads(path.read_bytes())
        for request in ('one','two'):
            self.save(task_id=4321,request_id=request,work={'status':'open'})
        with self.assertRaises(reconcile.InvalidNote):
            reconcile.recover_tool(self.mem,memory,item['call'],item['result'],True)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM entries WHERE source='note'").fetchone()[0],2)

    def test_ambiguous_stale_or_changed_receipt_is_not_confirmed(self):
        for number,ago in [(4567,15),(4568,300),(4569,15),(4570,15)]:
            self.failed(dict(self.note,task_id=number,work={'status':'partial'}),str(number),ago)
            self.save(task_id=number,request_id='new-'+str(number),work={'status':'done' if number==4569 else 'open'},
                      session_id='other' if number==4570 else 'synthetic')
        self.save(task_id=4567,request_id='second',work={'status':'open'})
        self.recover()
        self.assertEqual(self.mem.status()['transcript_rejected'],4)
        self.assertEqual(len(self.mem.status()['unresolved_diagnostics']),4)
