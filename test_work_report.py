"""Synthetic tests for the three work reports and their shared MCP interface."""
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import memory
import work_report


class WorkReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)/'sample'
        self.root.mkdir()
        self.home = Path(tmp.name)/'memory'
        self.mem = memory.Memory(self.home)
        self.addCleanup(self.mem.close)
        self.mem.register(str(self.root))
        self.ref = memory.scope_args(str(self.root),'synthetic','codex')
        self.today = dt.date.today()

    def save(self,text,number=4567,work=None,ref=None,**extra):
        args = dict(ref or self.ref,title='Zpráva',text=text,kind='handoff')
        if number:
            args['task_id']=number
        if work:
            args['work']=work
        return memory.dispatch(self.mem,'project_memory_remember',dict(args,**extra))

    def report(self,mode='open',ref=None,**options):
        return memory.dispatch(self.mem,'project_memory_report',dict(ref or self.ref,mode=mode,**options))

    def stamp(self,row,days):
        when = dt.datetime.combine(self.today-dt.timedelta(days=days),dt.time(12)).astimezone()
        self.mem.db.execute('UPDATE entries SET created_at=? WHERE id=?',(when.isoformat(),row['id']))

    def log(self,lines):
        docs = self.root/'docs'
        docs.mkdir(exist_ok=True)
        (docs/'00-stav-projektu.md').write_text('\n'.join(lines),encoding='utf8')

    def test_latest_state_closed_and_reopened(self):
        self.save('Old text',work={'status':'open'})
        self.save('Finished',work={'status':'done'})
        self.assertEqual(self.report()['total'],0)
        new=self.save('More work',work={'status':'waiting','waiting_for':'Potvrzení od účetní'})
        result=self.report()
        self.assertEqual(result['total'],1)
        self.assertEqual(result['items'][0]['note_id'],new['id'])
        self.assertIn('Potvrzení od účetní',result['text'])
        self.assertNotIn('Old text',result['text'])

    def test_multi_project_opt_in_and_session_privacy(self):
        self.save('Same number here')
        other=self.root.parent/'other'
        other.mkdir()
        self.mem.register(str(other))
        self.save('Same number elsewhere',ref=memory.scope_args(str(other),'other','claude'))
        private=memory.scope_args(str(self.root),'synthetic','codex','session')
        self.save('private data',ref=private)
        self.assertEqual(self.report()['total'],1)
        self.assertIn('private data',self.report(ref=private)['text'])
        result=self.report(all_registered=True)
        self.assertEqual(len({i['project_id'] for i in result['items']}),2)
        self.assertNotIn('private data',result['text'])
        self.assertNotIn('elsewhere',self.report()['text'])

    def test_meeting_local_day_period_progress_and_sections(self):
        self.stamp(self.save('Před týdnem'),7)
        self.stamp(self.save('První pokus'),6)
        self.save('Ověřeno',work={'status':'ready','summary':'Převod dokončen',
                  'decision_needed':'Vybrat termín','waiting_for':'Potvrzení kolegy'})
        self.save('Dokončený úkol',4568,{'status':'done'})
        result=self.report('meeting')
        self.assertEqual(result['total'],2)
        for word in ('Hotovo','K předání','K rozhodnutí','Čeká na podklady','První pokus','Převod dokončen'):
            self.assertIn(word,result['text'])
        self.assertNotIn('Před týdnem',result['text'])
        self.assertNotIn('První pokus',self.report('meeting',days=1)['text'])
        historic=self.report('meeting',days=1,end_date=(self.today-dt.timedelta(days=6)).isoformat())
        self.assertIn('První pokus',historic['text'])
        self.assertIn('newer_note_id',historic['items'][0])

    def test_named_work_without_ticket_and_false_year(self):
        self.save('Zbývá kontrola',None,{'key':'build','status':'open'})
        self.save('Uzavřeno',None,{'key':'build','status':'done'})
        self.save('bez-mantis/2026-03-20-preklad. Čekáme na odpověď.',None)
        rows=self.report()['items']
        self.assertEqual([r['key'] for r in rows],['bez-mantis/2026-03-20-preklad'])
        self.assertEqual(rows[0]['status'],'waiting')

    def test_project_log_wins_and_older_period_remains_available(self):
        self.stamp(self.save('Zastaralý stav',work={'status':'done'}),4)
        dated=lambda days:(self.today-dt.timedelta(days=days)).strftime('%d. %m. %Y')
        self.log([dated(0)+', [4567](ukoly/4567.md#check). Zbývá předat soubor.',
                  dated(0)+', [4567](ukoly/4567.md). Neplatný starší stav.',
                  dated(3)+', [4567](ukoly/4567.md). Starší zkouška.',
                  dated(1)+', [Překlad](ukoly/bez-mantis/2025-01-03-demo.md). Čeká na kontrolu.'])
        item=self.report(task_id=4567)['items'][0]
        self.assertEqual((item['source'],item['line'],item['status']),('log',1,'open'))
        self.assertIn('Novější zápis',item['freshness']['warnings'][0])
        self.assertIn('Starší zkouška',self.report('meeting',days=1,end_date=(self.today-dt.timedelta(days=3)).isoformat())['text'])
        self.assertIn('Check handoff',self.mem.context(self.ref,'Mantis 4567'))

    def test_same_day_log_adds_next_step_but_cannot_silently_close_conflict(self):
        day=self.today.strftime('%d. %m. %Y')
        self.save('Hotovo.')
        self.log([day+', [4567](ukoly/4567.md). Zbývá kontrola zákazníka.'])
        row=self.report()['items'][0]
        self.assertIn('kontrola zákazníka',row['next_step'])
        self.assertEqual(row['status'],'unknown')
        self.assertEqual(row['freshness']['state'],'review')
        self.assertEqual(row['line'],1)

    def test_file_changes_and_path_escape(self):
        (self.root/'note.txt').write_text('test')
        (self.root.parent/'protected').write_text('outside')
        row=self.save('Test',work={'files':['note.txt','missing.txt','../protected','L:/outside']})
        self.stamp(row,31)
        check=self.report('freshness',note_id=row['id'])['items'][0]['freshness']
        self.assertEqual([e['state'] for e in check['evidence']],['present','missing','unchecked','unchecked'])
        self.assertEqual(check['state'],'review')
        self.assertIn('Novější soubor: note.txt',check['warnings'])
        self.assertTrue(any('30 dní' in w for w in check['warnings']))

    def test_superseded_note_and_foreign_id(self):
        old=self.save('Old')
        new=self.save('Replacement',supersedes=old['id'])
        check=self.report('freshness',note_id=old['id'])['items'][0]
        self.assertEqual(check['newer_note_id'],new['id'])
        self.assertIn('Poznámka byla nahrazena',check['freshness']['warnings'])
        with self.assertRaises(ValueError):
            self.report('freshness',ref=memory.scope_args(None,'other','claude','session'),note_id=old['id'])

    def test_later_decision_and_unknown_evidence(self):
        self.save('Rozpracováno')
        self.assertEqual(self.report()['items'][0]['freshness']['state'],'unknown')
        decision=self.save('Změna rozhodnutí',kind='decision')
        self.assertEqual(self.report()['items'][0]['newer_note_id'],decision['id'])

    def test_git_new_commit_for_referenced_file(self):
        def git(*args):
            return subprocess.check_output(['git','-C',str(self.root),'-c','user.name=Tester',
                   '-c','user.email=test@example.invalid',*args],stderr=subprocess.DEVNULL).decode().strip()
        git('init')
        path=self.root/'file.py'
        path.write_text('v1')
        git('add','file.py')
        git('commit','-m','Initial')
        self.save('Test',work={'files':['file.py']})
        path.write_text('v2')
        git('commit','-am','Next')
        check=self.report('freshness')['items'][0]['freshness']
        self.assertEqual(check['state'],'review')
        self.assertEqual(check['evidence'][1]['later_commit'],git('rev-parse','HEAD'))

    def test_svn_revision_is_read_per_file(self):
        folder=self.root/'source'
        (folder/'.svn').mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(folder/'.svn/wc.db')) as db:
            db.execute('create table nodes (local_relpath text,revision integer,op_depth integer)')
            db.executemany('insert into nodes values(?,?,0)',[('one.apt',22),('other.apt',40)])
            db.commit()
        (folder/'one.apt').write_text('test')
        self.save('SVN r20',work={'files':['source/one.apt']})
        check=self.report('freshness')['items'][0]['freshness']
        self.assertEqual(check['evidence'][0]['svn_base_revision'],22)
        self.assertIn('revize SVN',' '.join(check['warnings']))

    def test_no_false_completion_or_credentials(self):
        self.save('Není hotovo. Heslo: TEST_VALUE.')
        report=self.report()
        self.assertEqual(report['items'][0]['status'],'unknown')
        self.assertNotIn('TEST_VALUE',str(report))

    def test_pagination_and_input_validation(self):
        for number in range(5000,5003):
            self.save('Zbývá test',number)
        first=self.report(limit=2)
        last=self.report(offset=first['next_offset'],limit=2)
        self.assertEqual(len({r['key'] for r in first['items']+last['items']}),3)
        self.assertIsNone(last['next_offset'])
        for bad in (dict(days=0),dict(limit=True),dict(offset=-1),dict(all_registered='false')):
            with self.assertRaises(ValueError):
                self.report('meeting',**bad)
        with self.assertRaises(ValueError):
            self.save('Wrong',work={'status':'finished later'})

    def test_cli_and_hook_discovery(self):
        self.save('Čekáme na výsledek')
        text=subprocess.check_output([sys.executable,str(Path(memory.__file__)),'--home',str(self.home),
             'report',str(self.root),'open','--text'],encoding='utf8')
        self.assertIn('4567',text)
        for query,mode in [('Připrav poradu','meeting'),('Co je rozdělané?','open'),('Ověř aktuálnost','freshness')]:
            self.assertIn('mode='+mode,self.mem.context(self.ref,query))
