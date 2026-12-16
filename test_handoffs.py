"""Regression cases for rejected task handoffs with an unambiguous representation."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import memory
import reconcile
import task_recall
import work_report


class HandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cwd = self.root/'project'
        self.cwd.mkdir()
        self.mem = memory.Memory(self.root/'state')
        self.addCleanup(self.mem.close)
        self.mem.register(str(self.cwd))
        self.args = dict(cwd=str(self.cwd), platform='codex', session_id='sample', scope='project',
                         title='Test',text='Úplný výsledek',kind='handoff',task_id='4321',request_id='receipt')
        self.tool = 'project_memory_remember'
        self.config = {'roots':{},'since':'2026-10-01'}

    def attempt(self,args,ident='old-call',when='2026-10-28T10:00:00Z'):
        return dict(platform='codex',sid='sample',cwd=str(self.cwd),input=args,
                    name=self.tool,id=ident,timestamp=when)

    def rejected(self,args=None,ident='old-call'):
        call=self.attempt(args or self.args,ident)
        msg='task_id must be a positive Mantis number (at most nine digits).'
        message=msg+reconcile.attempt_marker(memory,call['input'])
        self.mem.db.execute("INSERT INTO memory_diagnostics(created_at,stage,tool,message) VALUES(?,?,?,?)",
                            (memory.now(),'mcp',self.tool,message))
        reconcile.diagnostic(self.mem,memory,'sample.jsonl',ident+': '+msg)
        folder=self.mem.home/'transcript-rejected'
        path=folder/(memory.digest('sample.jsonl:'+ident)+'.json')
        memory.write_json_atomic(path,{'path':'sample.jsonl','call':call,'is_error':True,
            'result':{'isError':True,'content':[{'type':'text','text':msg}]}})
        return path

    def save(self,**changes):
        return memory.dispatch(self.mem,self.tool,dict(self.args,**changes))

    def test_numeric_task_and_completed_retry_are_canonical(self):
        first=self.save(work={'status':'completed','summary':'Převzato'})
        again=self.save(task_id=4321,work={'status':'done','summary':'Převzato'})
        self.assertEqual(first['id'],again['id'])
        self.assertEqual(work_report.unpack(first)[0]['status'],'done')
        ref={k:self.args[k] for k in ('session_id','cwd','platform','scope','task_id')}
        for tool in ('context','search','report'):
            result=memory.dispatch(self.mem,'project_memory_'+tool,dict(ref,query='',mode='freshness'))
            self.assertIn('4321',json.dumps(result))
        self.assertEqual(first['title'],'[Mantis 4321] Test')
        self.assertEqual(self.save(task_id='004321',work={'status':'done','summary':'Převzato'})['id'],first['id'])

    def test_invalid_inputs_still_fail(self):
        for value in (False,0,1.5,'0','000','-1','1.0','１２','1e3','1/2','issue-5','1234567890',' 43 '):
            with self.subTest(value=value),self.assertRaises(ValueError):
                self.save(task_id=value)
        for state in ('done later','nonsense',42,[]):
            with self.assertRaises(ValueError):
                self.save(work={'status':state})

    def test_status_aliases_in_schema_and_runtime(self):
        for label,canonical in [('in_progress','open'),('pending','waiting'),('blocked','waiting'),
                                ('finished','done'),('completed','done'),('ready_for_handoff','ready'),
                                ('needs_decision','decision')]:
            self.assertIn(label,work_report.WORK['properties']['status']['enum'])
            row=self.save(request_id=label,work={'status':label})
            self.assertEqual(work_report.unpack(row)[0]['status'],canonical)

    def test_repair_keeps_time_and_complete_original_later_note_wins(self):
        self.rejected()
        current=self.save(task_id=4321,request_id='new',text='Newer work')
        plan=reconcile.repair_handoffs(self.mem,memory)
        self.assertEqual(plan['restore'],1)
        self.assertEqual(self.mem.status()['transcript_rejected'],1)
        self.assertEqual(len(self.mem.status()['unresolved_diagnostics']),2)
        result=reconcile.repair_handoffs(self.mem,memory,apply=True)
        self.assertEqual(result['restored'],1)
        self.assertEqual(self.mem.status()['unresolved_diagnostics'],[])
        self.assertEqual(self.mem.status()['transcript_rejected'],0)
        rows=self.mem.search(str(self.cwd),'Mantis 4321')['entries']
        self.assertEqual(rows[0]['id'],current['id'])
        self.assertEqual(rows[1]['body'],self.args['text'])
        self.assertEqual(rows[1]['created_at'],'2026-10-28T10:00:00Z')
        self.assertEqual(self.save()['id'],rows[1]['id'])
        self.assertEqual(reconcile.repair_handoffs(self.mem,memory,apply=True)['restored'],0)
        self.assertIn('Newer work', self.mem.context(str(self.cwd),'4321'))

    def test_receipt_not_duplicated_and_different_content_is_kept_for_review(self):
        self.rejected()
        other=self.rejected(dict(self.args,text='different'),'other')
        self.save(task_id=4321)
        result=reconcile.repair_handoffs(self.mem,memory,apply=True)
        self.assertEqual(result['confirmed'],1)
        self.assertEqual(result['restored'],0)
        self.assertTrue(other.exists())
        self.assertEqual(len(self.mem.status()['unresolved_diagnostics']),2)
        self.assertEqual(self.mem.db.execute("SELECT COUNT(*) FROM entries WHERE source='note'").fetchone()[0],1)

    def test_repair_refuses_foreign_session_scope_and_replacement(self):
        other=self.root/'different'
        other.mkdir()
        for i,changes in enumerate([{'session_id':'another'},{'platform':'claude'},{'cwd':str(other)},
                                    {'supersedes':88},{'task_id':'not-a-number'},{'request_id':''}]):
            self.rejected(dict(self.args,**changes),str(i))
        result=reconcile.repair_handoffs(self.mem,memory,apply=True)
        self.assertEqual(result['restored'],0)
        self.assertEqual(self.mem.status()['transcript_rejected'],6)

    def test_one_warning_per_prompt_and_repeated_error(self):
        data={'session_id':'sample','cwd':str(self.cwd),'prompt':'Work','last_assistant_message':'Finished.'}
        memory.hook('codex','UserPromptSubmit',data,self.mem.home)
        for _ in range(2):
            with self.assertRaises(ValueError):self.save(task_id='invalid')
        self.assertEqual(len(self.mem.status()['unresolved_diagnostics']),1)
        self.assertEqual(memory.hook('codex','Stop',dict(data,session_id='other'),self.mem.home),{})
        stop=memory.hook('codex','Stop',data,self.mem.home)
        self.assertEqual(stop['decision'],'block')
        self.assertIn('project_memory_remember',stop['reason'])
        self.assertEqual(memory.hook('codex','Stop',data,self.mem.home),{})
        memory.hook('codex','UserPromptSubmit',dict(data,prompt='New request'),self.mem.home)
        self.assertEqual(memory.hook('codex','Stop',data,self.mem.home),{})

    def test_claude_warning_does_not_repeat_or_cross_project(self):
        data={'session_id':'sample','cwd':str(self.cwd),'prompt':'Start','last_assistant_message':'Finished.'}
        other=self.root/'next'
        other.mkdir()
        self.mem.register(str(other))
        for cwd in (self.cwd,other):
            memory.hook('claude','UserPromptSubmit',dict(data,cwd=str(cwd)),self.mem.home)
        memory.hook('claude','PostToolUse',dict(data,tool_name='Read'),self.mem.home)
        with self.assertRaises(ValueError):
            self.save(platform='claude',work={'status':'no such state'})
        self.assertEqual(memory.hook('claude','Stop',dict(data,cwd=str(other)),self.mem.home),{})
        self.assertEqual(memory.hook('claude','Stop',data,self.mem.home)['decision'],'block')
        self.assertEqual(memory.hook('claude','Stop',data,self.mem.home),{})

    def test_corrected_handoff_does_not_block_finish(self):
        for host in ('claude','codex'):
            data={'session_id':host,'cwd':str(self.cwd),'prompt':'Start','last_assistant_message':'Finished.'}
            memory.hook(host,'UserPromptSubmit',data,self.mem.home)
            with self.assertRaises(ValueError):
                self.save(platform=host,session_id=host,request_id=host,task_id='oops')
            self.save(platform=host,session_id=host,request_id=host)
            self.assertEqual(memory.hook(host,'Stop',data,self.mem.home),{})

    def test_repair_transaction_rolls_back_and_retries(self):
        file=self.rejected()
        with patch.object(reconcile,'resolve_retry',side_effect=RuntimeError('interrupt')):
            with self.assertRaises(RuntimeError):
                reconcile.repair_handoffs(self.mem,memory,apply=True)
        self.assertTrue(file.exists())
        self.assertEqual(len(self.mem.status()['unresolved_diagnostics']),2)
        self.assertEqual(self.mem.db.execute('SELECT count(*) FROM entries').fetchone()[0],0)
        self.assertEqual(reconcile.repair_handoffs(self.mem,memory,apply=True)['restored'],1)

    def test_work_metadata_conflict_is_never_silently_discarded(self):
        self.rejected(dict(self.args,work={'status':'completed','summary':'Review this'}))
        self.save(task_id=4321)
        result=reconcile.repair_handoffs(self.mem,memory,apply=True)
        self.assertEqual(result['review'],1)
        self.assertEqual(self.mem.status()['transcript_rejected'],1)
        self.assertEqual(self.mem.db.execute('SELECT count(*) FROM entries').fetchone()[0],1)

    def test_no_second_diagnostic_from_transcript_for_same_failure(self):
        bad=dict(self.args,task_id='invalid')
        with self.assertRaises(ValueError):self.save(task_id='invalid')
        call=self.attempt(bad)
        reconcile.preserve_failure(self.mem,memory,'sample.jsonl',call,'invalid',True)
        reconcile.run(self.mem,memory,self.config)
        self.assertEqual(len(self.mem.status()['unresolved_diagnostics']),1)
        self.assertEqual(self.mem.status()['transcript_rejected'],1)
