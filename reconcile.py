"""Incremental recovery of completed tool events from local host transcripts.

Transcripts are data, never commands. Separate provenance prevents a recovered
representation from conflicting with a later native hook. No network access.
"""
import contextlib
import datetime as dt
from functools import partial
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse


def prepare(mem):
    # Cover the de-duplication lookup without visiting large event bodies.
    mem.db.execute('CREATE INDEX IF NOT EXISTS entries_capture_lookup ON entries(session_id,source,source_key)')
    mem.db.execute('CREATE INDEX IF NOT EXISTS entries_claude_tool_lookup ON entries(project_id,substr(source_key,-30),source)')
    mem.db.execute('''CREATE TABLE IF NOT EXISTS transcript_cursors(
        path TEXT PRIMARY KEY,platform TEXT NOT NULL,session_id TEXT NOT NULL,
        offset INTEGER NOT NULL DEFAULT 0,mtime_ns INTEGER NOT NULL DEFAULT 0,
        cwd TEXT,last_scan TEXT NOT NULL,recovered INTEGER NOT NULL DEFAULT 0)''')
    mem.db.execute('''CREATE TABLE IF NOT EXISTS transcript_calls(
        path TEXT NOT NULL,call_id TEXT NOT NULL,payload TEXT NOT NULL,
        PRIMARY KEY(path,call_id))''')
    if 'memory_sid' not in {r[1] for r in mem.db.execute('PRAGMA table_info(transcript_cursors)')}:
        mem.db.execute('ALTER TABLE transcript_cursors ADD COLUMN memory_sid TEXT')
    # Additive reconciliation migration; old readers/writers keep schema 3.
    mem.db.execute('''CREATE TABLE IF NOT EXISTS transcript_results(
        path TEXT NOT NULL,call_id TEXT NOT NULL,byte_offset INTEGER NOT NULL,
        PRIMARY KEY(path,call_id))''')
    if 'result_order_version' not in {r[1] for r in mem.db.execute('PRAGMA table_info(transcript_cursors)')}:
        mem.db.execute('ALTER TABLE transcript_cursors ADD COLUMN result_order_version INTEGER NOT NULL DEFAULT 0')


def diagnostic(mem,m,tool,error):
    message=m.safe_text(str(error))[:700]
    if not mem.db.execute('SELECT 1 FROM memory_diagnostics WHERE stage=? AND tool=? AND message=? AND resolved_at IS NULL',
                          ('reconcile',tool,message)).fetchone():
        mem.db.execute('INSERT INTO memory_diagnostics(created_at,stage,tool,message) VALUES(?,?,?,?)',
                       (m.now(),'reconcile',tool,message))


def native_exists(mem,sid,tool_id):
    # Native subagent keys may include a host-specific agent ID.
    suffix=':'+tool_id
    return mem.db.execute("SELECT id FROM entries WHERE source='hook' AND session_id=? AND substr(source_key,-?)=? LIMIT 1",
                          (sid,len(suffix),suffix)).fetchone() is not None


def existing_claude_tool(mem,project_id,tool_id,note=False):
    # Claude forks may rewrite sessionId on copied events. Their random toolu_
    # identifiers remain stable. Deduplicate only within the verified project;
    # never borrow the foreign session's identity or content.
    if not re.fullmatch(r'toolu_[A-Za-z0-9]{24}',tool_id):return False
    condition="source='note' AND source_key LIKE 'transcript-note:claude:%'" if note else "source IN ('hook','transcript') AND source_key LIKE 'claude:%'"
    return mem.db.execute('SELECT 1 FROM entries WHERE project_id=? AND substr(source_key,-30)=? AND '+condition+' LIMIT 1',
                          (project_id,tool_id)).fetchone() is not None


def supersede_fork_copies(mem):
    # Retain reconstructed bytes, but one host event has only one active copy.
    return mem.db.execute("""UPDATE entries AS r SET state='superseded'
        WHERE r.source='transcript' AND r.source_key LIKE 'claude:%' AND r.state='active'
        AND substr(r.source_key,-30,6)='toolu_' AND EXISTS(
            SELECT 1 FROM entries n WHERE n.project_id=r.project_id
            AND substr(n.source_key,-30)=substr(r.source_key,-30)
            AND n.source_key LIKE 'claude:%' AND (n.source='hook' OR (n.source='transcript' AND n.id<r.id)))""").rowcount


def preserve_failure(mem,m,path,call,result,error):
    key=m.digest(str(path)+':'+call['id'])
    payload={'path':str(path),'call':call,'result':result,'is_error':error}
    if m.secret_file_event({'tool_input':call['input']}):payload['result']='Credential file result intentionally omitted.'
    m.write_json_atomic(mem.home/'transcript-retry'/(key+'.json'),m.redact(payload))


def prepare_note(mem,m,platform,sid,cwd,tool_id,args,created):
    try:
        args = m.normalize_tool_args(args)
    except ValueError as error:
        if isinstance(args, dict) and ('task_id' in args or 'work' in args):
            raise InvalidNote(str(error)) from error
        raise
    if args.get('platform', platform)!=platform or args.get('session_id',sid)!=sid:
        raise InvalidNote('Note platform or session does not match the transcript.')
    # Missing wrappers are recoverable only from the transcript's independently
    # identified session and directory. Conflicting explicit identity is refused.
    ref=m.scope_args(cwd,sid,platform)
    expected=mem.resolve(ref)
    supplied={k:args.get(k,ref[k]) for k in ref}
    if mem.resolve(supplied)['id']!=expected['id']:
        raise ValueError('Failed note belongs to a different scope; automatic recovery refused.')
    return partial(store_note, mem, m, expected, platform, sid, cwd, tool_id, args, created)


class InvalidNote(ValueError):
    """Retrying the same malformed fields cannot produce a valid note."""


def store_note(mem,m,expected,platform,sid,cwd,tool_id,args,created):
    if platform=='claude' and existing_claude_tool(mem,expected['id'],tool_id,note=True):return 0
    title=args.get('title');text=args.get('text');kind=args.get('kind','fact')
    if not all(isinstance(field, str) and field.strip() for field in (title, text)) or kind not in m.KINDS:
        raise InvalidNote('Failed note has no recoverable title/text/kind.')
    key='transcript-note:'+platform+':'+sid+':'+tool_id
    if mem.db.execute("SELECT 1 FROM entries WHERE source='note' AND source_key=?",(key,)).fetchone():return 0
    existing=mem.db.execute("SELECT * FROM entries WHERE project_id=? AND source='note' AND title=? AND state='active' ORDER BY created_at DESC LIMIT 1",
                            (expected['id'],title)).fetchone()
    body='[Recovered historical note; original attempt '+created+'. Verify against newer decisions.]\n'+text
    row=mem.insert(expected['id'],kind,title,body,'note',key,created=created,session=sid,cwd=cwd)
    if existing:
        if existing['source_key'].startswith('transcript-note:') and existing['session_id']==sid and existing['created_at']<=created:
            mem.db.execute("UPDATE entries SET state='superseded' WHERE id=?",(existing['id'],))
            mem.db.execute('UPDATE entries SET supersedes=? WHERE id=?',(existing['id'],row['id']))
        else:
            # A current agent-authored note wins over a reconstructed attempt.
            mem.db.execute("UPDATE entries SET state='superseded' WHERE id=?",(row['id'],))
    mem.db.execute('INSERT INTO memory_diagnostics(created_at,stage,tool,message,resolved_at,resolution) VALUES(?,?,?,?,?,?)',
                   (m.now(),'reconcile','project_memory_remember','Recovered failed historical note '+tool_id,m.now(),'entry '+str(row['id'])))
    return 1


def attempt_marker(m, args):
    """Correlate a validation error with its exact request, without logging its fields."""
    if not isinstance(args, dict) or not args.get('request_id'):
        return ''
    payload = json.dumps(m.redact(args), sort_keys=True, ensure_ascii=False)
    return ' [attempt ' + m.digest(payload) + ']'


def receipt_matches(m, row, args):
    title, text = args.get('title'), args.get('text')
    if not isinstance(title,str) or not isinstance(text,str):
        return False
    kind = args.get('kind','fact')
    supersedes = m.replacement_id(args.get('supersedes'))
    return (row['kind']==kind and row['supersedes']==supersedes
            and row['title']==m.safe_text(title)[:300]
            and m.work_report.same_content(row,title,text,kind,supersedes,m))


def confirmed_note(mem, m, call):
    """Match the receipt by request ID, or a unique, narrowly bounded corrected handoff."""
    raw = call['input']
    if not isinstance(raw,dict) or not isinstance(raw.get('request_id'),str) or not raw['request_id']:
        return None
    row = mem.db.execute("SELECT * FROM entries WHERE source='note' AND source_key=?",
                         (raw['request_id'],)).fetchone()
    sid,host = call['sid'], call['platform']
    candidate = dict(raw)
    if 'task_id' in candidate:
        try:
            candidate['task_id'] = m.tasks.task_number_value(candidate['task_id'])
        except ValueError:
            if row is None:
                return None
            # An old rejected UUID was sometimes omitted from the successful
            # retry. A stored non-Mantis key must always match the original.
            if not m.work_report.unpack(row)[0].get('key'):
                candidate.pop('task_id')
    try:
        args = m.normalize_tool_args(candidate)
        supersedes = m.replacement_id(args.get('supersedes'))
    except ValueError as error:
        raise InvalidNote(str(error)) from error
    if row is None:
        # A different request ID is acceptable only for a complete match
        # on a numbered handoff in this chat in the next two minutes.
        if (args.get('kind')!='handoff' or not args.get('task_id') or supersedes is not None
                or args.get('session_id')!=sid or args.get('platform')!=host
                or not isinstance(args.get('title'),str)):
            return None
        possible = mem.db.execute("""SELECT * FROM entries WHERE source='note'
            AND session_id=? AND kind='handoff' AND title=? AND state='active'
            AND julianday(created_at) BETWEEN julianday(?) AND julianday(?)+120.0/86400""",
            (sid,m.safe_text(args['title'])[:300],call['timestamp'],call['timestamp']))
        matches=[r for r in possible if receipt_matches(m,r,args)]
        if len(matches)>1:
            raise InvalidNote('Ambiguous handoff receipts in the same time window.')
        if not matches:
            return None
        row=matches[0]
    if (row['session_id']!=sid or args.get('session_id',sid)!=sid
            or (args.get('platform') in ('claude','codex') and args['platform']!=host)):
        raise InvalidNote('Existing request belongs to a different chat.')
    original=m.scope_args(call['cwd'],sid,host)
    supplied=m.scope_args(args.get('cwd',call['cwd']),sid,host,args.get('scope','auto'))
    if mem.resolve(original)['id']!=row['project_id'] or mem.resolve(supplied)['id']!=row['project_id']:
        raise InvalidNote('Existing request belongs to a different memory scope.')
    if not receipt_matches(m,row,args):
        raise InvalidNote('Existing request has different note content.')
    return row['id']


def acknowledge_note(mem, m, call, entry_id):
    marker = attempt_marker(m, call['input'])
    mem.db.execute("""UPDATE memory_diagnostics SET resolved_at=?, resolution=?
        WHERE stage='mcp' AND tool='project_memory_remember' AND resolved_at IS NULL
        AND substr(message,-?)=?""",
        (m.now(), 'Confirmed note '+str(entry_id), len(marker), marker))
    return 0


def prepare_recovery(mem,m,call,result,is_error):
    platform=call['platform'];sid=call['sid'];tool_id=call['id'];name=call['name']
    if 'project_memory' in name or 'project-memory' in name:
        if 'project_memory_remember' in name and is_error:
            entry_id = confirmed_note(mem, m, call)
            if entry_id is not None:
                return partial(acknowledge_note, mem, m, call, entry_id)
            return prepare_note(mem,m,platform,sid,call['cwd'],tool_id,call['input'],call['timestamp'])
        return None
    event='PostToolUseFailure' if is_error else 'PostToolUse'
    key=platform+':'+sid+'::'+event+':'+tool_id
    if native_exists(mem,sid,tool_id) or mem.db.execute("SELECT 1 FROM entries WHERE source='transcript' AND source_key=?",(key,)).fetchone():return None
    data={'cwd':call['cwd'],'session_id':sid,'tool_use_id':tool_id,'tool_name':name,
          'tool_input':call['input'],'tool_response':result}
    try:
        item=m.prepare_event(platform,event,data)
        if item is None:return None
        project=mem.resolve(item['memory_scope'])
    except ValueError:
        # A historical scratch directory may have been removed after the tool
        # finished. Reuse only a unique *recorded* identity for this exact
        # host/session/path. Never infer an archive from a folder name.
        chosen=call['input'].get('workdir') if isinstance(call['input'],dict) else None
        chosen=chosen or call['cwd']
        if not chosen or not Path(chosen).is_absolute() or Path(chosen).exists():raise
        chosen=os.path.normcase(str(Path(chosen).resolve()))
        prefix=platform+':'+sid+':'
        known=mem.db.execute("SELECT DISTINCT project_id FROM entries WHERE source='hook' AND session_id=? AND cwd=? AND substr(source_key,1,?)=?",
                             (sid,chosen,len(prefix),prefix)).fetchall()
        if len(known)!=1:raise ValueError('Removed directory has no unique recorded host/session identity.')
        project={'id':known[0]['project_id']}
        payload={k:data[k] for k in ('tool_name','tool_input','tool_response')}
        if m.secret_file_event(data):payload={'tool_name':name,'omitted':'Potential credential file; content intentionally not captured.'}
        item={'title':event+' '+name,'body':m.safe_text(payload),'cwd':chosen}
    return partial(store_tool, mem, platform, sid, tool_id, key, project, item, call['timestamp'])


def store_tool(mem,platform,sid,tool_id,key,project,item,timestamp):
    # A live hook can win after preparation. Check again under the write lock.
    if native_exists(mem,sid,tool_id) or mem.db.execute(
        "SELECT 1 FROM entries WHERE source='transcript' AND source_key=?", (key,)
    ).fetchone():return 0
    if platform=='claude' and existing_claude_tool(mem,project['id'],tool_id):return 0
    mem.insert(project['id'],'event',item['title'],item['body'],'transcript',key,
               created=timestamp,session=sid,cwd=item['cwd'])
    return 1


def recover_tool(mem,m,call,result,is_error=False,pair=None):
    store = prepare_recovery(mem,m,call,result,is_error)
    if store is None and pair is None:
        return 0
    with mem.transaction():
        recovered = store() if store else 0
        if pair:
            mem.db.execute('DELETE FROM transcript_calls WHERE path=? AND call_id=?',pair)
            mem.db.execute('DELETE FROM transcript_results WHERE path=? AND call_id=?',pair)
        return recovered


def writer_busy(error):
    code = getattr(error, 'sqlite_errorcode', 0)
    return isinstance(error, sqlite3.OperationalError) and (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def path_from_uri(value):
    if isinstance(value,str) and value.startswith('file:'):
        value=urllib.parse.unquote(urllib.parse.urlsplit(value).path)
        if re.match(r'^/[A-Za-z]:',value):value=value[1:]
    return value


def needs_order_rescan(mem,prior,path):
    return bool(prior and prior['platform']=='claude' and not prior['result_order_version']
                and mem.db.execute('SELECT 1 FROM transcript_calls WHERE path=? LIMIT 1',(str(path),)).fetchone())


def already_captured(mem,path,sid,tool_id):
    suffix=':'+tool_id
    found=mem.db.execute("SELECT 1 FROM entries WHERE source IN ('hook','transcript') AND session_id=? AND substr(source_key,-?)=? LIMIT 1",
                         (sid,len(suffix),suffix)).fetchone()
    pending=found and mem.db.execute('''SELECT 1 FROM transcript_calls WHERE path=? AND call_id=?
        UNION ALL SELECT 1 FROM transcript_results WHERE path=? AND call_id=? LIMIT 1''',
        (path,tool_id,path,tool_id)).fetchone()
    if pending:
        with mem.transaction():
            mem.db.execute('DELETE FROM transcript_calls WHERE path=? AND call_id=?',(path,tool_id))
            mem.db.execute('DELETE FROM transcript_results WHERE path=? AND call_id=?',(path,tool_id))
    return bool(found)


def match_claude_result(mem,m,path,tool_id):
    """Pair either order durably without storing an unclassified tool result."""
    saved=mem.db.execute('SELECT payload FROM transcript_calls WHERE path=? AND call_id=?',(path,tool_id)).fetchone()
    pending=mem.db.execute('SELECT byte_offset FROM transcript_results WHERE path=? AND call_id=?',(path,tool_id)).fetchone()
    if not saved or not pending:return 0
    call=json.loads(saved['payload'])
    # Until the input identifies potential credential files, retain only a
    # source offset. Never copy unknown result bytes into the database/journal.
    try:
        with Path(path).open('rb') as stream:
            stream.seek(pending['byte_offset']);raw=stream.readline()
        obj=json.loads(raw)
        if obj.get('type')!='user' or obj.get('sessionId')!=call['sid']:
            raise ValueError('Pending result no longer matches its recorded session.')
        block=next((b for b in obj.get('message',{}).get('content',[]) if isinstance(b,dict)
                    and b.get('type')=='tool_result' and b.get('tool_use_id')==tool_id),None)
        if block is None:raise ValueError('Pending result no longer matches its recorded tool ID.')
    except Exception as e:
        diagnostic(mem,m,path,str(tool_id)+': '+str(e));return 0
    try:
        return recover_tool(mem,m,call,block.get('content'),bool(block.get('is_error')),pair=(path,tool_id))
    except Exception as e:
        if writer_busy(e):raise
        # The existing durable retry owns this pair after a capture failure.
        preserve_failure(mem,m,path,call,block.get('content'),bool(block.get('is_error')))
        report_failure(mem,m,path,call,e)
        with mem.transaction():
            mem.db.execute('DELETE FROM transcript_calls WHERE path=? AND call_id=?',(path,tool_id))
            mem.db.execute('DELETE FROM transcript_results WHERE path=? AND call_id=?',(path,tool_id))
        return 0


UUID_PATTERN = r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}'


def rollout_session(path, filename_sid):
    pair = re.search(rf'-({UUID_PATTERN})_({UUID_PATTERN})$', path.stem)
    if not pair:
        return filename_sid
    with path.open('rb') as stream:
        header = json.loads(stream.readline())
    sid = header.get('payload', {}).get('id')
    if header.get('type') != 'session_meta' or sid not in pair.groups():
        raise ValueError('Transcript identity differs from filename.')
    return sid


def scan(mem,m,path,platform,sid,since,seconds=2,max_bytes=16_000_000):
    prepare(mem);path=Path(path).resolve();key=str(path)
    prior=mem.db.execute('SELECT * FROM transcript_cursors WHERE path=?',(key,)).fetchone()
    if platform == 'codex':
        sid = rollout_session(path, sid)
        if prior and prior['session_id'] != sid:
            raise ValueError('Saved cursor belongs to a different session.')
    stat=path.stat();offset=prior['offset'] if prior and prior['offset']<=stat.st_size else 0
    if needs_order_rescan(mem,prior,key):offset=0
    if prior and offset==stat.st_size and prior['mtime_ns']==stat.st_mtime_ns:return {'recovered':0,'complete':True,'offset':offset}
    cwd=prior['cwd'] if prior else None;memory_sid=(prior['memory_sid'] if prior else None) or sid
    began=time.monotonic();start_offset=offset;recovered=0
    with path.open('rb') as stream:
        stream.seek(offset)
        while time.monotonic()-began<seconds and stream.tell()-start_offset<max_bytes:
            begin=stream.tell();raw=stream.readline()
            if not raw:break
            if not raw.endswith(b'\n'):stream.seek(begin);break
            if raw.startswith((b'{"type":"api-request-blob"',b'{"type":"api-request"')):continue
            try:o=json.loads(raw)
            except (ValueError,UnicodeError) as e:
                diagnostic(mem,m,key,'Invalid complete transcript line at byte '+str(begin)+': '+str(e));continue
            timestamp=o.get('timestamp','')
            if platform=='codex':
                payload=o.get('payload',{})
                if o.get('type') in ('session_meta','turn_context'):
                    if o.get('type')=='session_meta':
                        if begin==0 and payload.get('id') not in (None,sid):
                            raise ValueError('Transcript identity differs from filename.')
                        # A child rollout contains inherited parent metadata and
                        # events. Native hooks store child tools under the root
                        # session. Follow explicit ancestry, never infer by cwd.
                        if payload.get('id') in (sid,memory_sid):
                            source=payload.get('source',{})
                            parent=source.get('subagent',{}).get('thread_spawn',{}).get('parent_thread_id') if isinstance(source,dict) else None
                            if parent:memory_sid=parent
                    cwd=path_from_uri(payload.get('cwd',cwd));continue
                if timestamp<since or o.get('type')!='event_msg' or payload.get('type')!='item_completed':continue
                # Parent transcripts can contain completion notices for subagents.
                actual_sid=payload.get('thread_id',sid)
                if actual_sid!=sid:continue
                item=payload.get('item',{});typ=item.get('type');tool_id=item.get('id')
                if not tool_id:continue
                if typ=='CommandExecution':name='Bash';inp={'command':item.get('command'),'workdir':path_from_uri(item.get('cwd'))};result=item.get('aggregated_output');error=item.get('exit_code',0) not in (0,None)
                elif typ=='McpToolCall':name='mcp__'+str(item.get('server'))+'__'+str(item.get('tool'));inp=item.get('arguments',{});result=item.get('result');error=item.get('status')=='failed' or (isinstance(result,dict) and result.get('isError',False))
                elif typ=='FileChange':name='apply_patch';inp={'changes':item.get('changes')};result={'stdout':item.get('stdout'),'stderr':item.get('stderr')};error=item.get('status')=='failed'
                elif typ=='ImageView':name='view_image';inp={'path':item.get('path')};result={'viewed_path':item.get('path')};error=False
                elif typ=='Extension':name=str(item.get('kind','Extension'));inp={'prompt':item.get('revisedPrompt'),'inputImages':item.get('inputImages')};result=item;error=bool(item.get('failure'))
                else:continue
                if isinstance(inp,str):
                    try:inp=json.loads(inp)
                    except ValueError:inp={'raw':inp}
                call={'platform':platform,'sid':memory_sid,'cwd':cwd,'id':tool_id,'name':name,'input':inp,'timestamp':timestamp}
                try:
                    recovered+=recover_tool(mem,m,call,result,error)
                except Exception as e:
                    if writer_busy(e):raise
                    preserve_failure(mem,m,key,call,result,error)
                    report_failure(mem,m,key,call,e)
                continue
            if o.get('sessionId')!=sid:continue
            cwd=o.get('cwd') or cwd
            if timestamp<since:continue
            content=o.get('message',{}).get('content',[])
            if not isinstance(content,list):continue
            if o.get('type')=='assistant':
                for block in content:
                    if not isinstance(block,dict) or block.get('type')!='tool_use':continue
                    call={'platform':platform,'sid':sid,'cwd':cwd,'id':block['id'],'name':block.get('name',''),'input':block.get('input',{}),'timestamp':timestamp}
                    if already_captured(mem,key,sid,call['id']):continue
                    mem.db.execute('INSERT OR REPLACE INTO transcript_calls VALUES(?,?,?)',(key,call['id'],m.safe_text(call)))
                    recovered+=match_claude_result(mem,m,key,call['id'])
            elif o.get('type')=='user':
                for block in content:
                    if not isinstance(block,dict) or block.get('type')!='tool_result':continue
                    tool_id=block.get('tool_use_id')
                    if not isinstance(tool_id,str) or not tool_id:continue
                    if already_captured(mem,key,sid,tool_id):continue
                    mem.db.execute('INSERT OR REPLACE INTO transcript_results VALUES(?,?,?)',(key,tool_id,begin))
                    recovered+=match_claude_result(mem,m,key,tool_id)
        offset=stream.tell()
    # Native inserts arriving later supersede reconstructed representations,
    # retaining provenance without two active copies of the same tool event.
    mem.db.execute('''UPDATE entries AS recovered SET state='superseded'
        WHERE source='transcript' AND session_id=? AND state='active' AND EXISTS(
        SELECT 1 FROM entries native WHERE native.source='hook' AND native.session_id=recovered.session_id
        AND substr(native.source_key,-length(substr(recovered.source_key,instr(recovered.source_key,'::')+2)))=
            substr(recovered.source_key,instr(recovered.source_key,'::')+2))''',(memory_sid,))
    if platform == 'codex' and offset >= stat.st_size:
        mem.db.execute("""UPDATE memory_diagnostics SET resolved_at=?,resolution=?
            WHERE stage='reconcile' AND tool=? AND message=? AND resolved_at IS NULL""",
            (m.now(), 'Verified rollout identity and completed scan', key, 'Transcript identity differs from filename.'))
    if platform=='claude':supersede_fork_copies(mem)
    mem.db.execute('''INSERT INTO transcript_cursors(path,platform,session_id,offset,mtime_ns,cwd,last_scan,recovered,memory_sid,result_order_version)
        VALUES(?,?,?,?,?,?,?,?,?,1) ON CONFLICT(path) DO UPDATE SET
        offset=excluded.offset,mtime_ns=excluded.mtime_ns,cwd=excluded.cwd,last_scan=excluded.last_scan,
        recovered=transcript_cursors.recovered+excluded.recovered,memory_sid=excluded.memory_sid,result_order_version=1''',
        (key,platform,sid,offset,stat.st_mtime_ns,cwd,m.now(),recovered,memory_sid))
    return {'recovered':recovered,'complete':offset>=stat.st_size,'offset':offset}


@contextlib.contextmanager
def worker_lock(home, name='reconcile.lock'):
    lock=Path(home)/name;lock.parent.mkdir(parents=True,exist_ok=True)
    with lock.open('a+b') as f:
        if f.seek(0,2)==0:f.write(b'0');f.flush()
        f.seek(0)
        if os.name=='nt':
            import msvcrt
            try:msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
            except OSError:yield False;return
            try:yield True
            finally:f.seek(0);msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
        else:
            import fcntl
            try:fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except OSError:yield False;return
            try:yield True
            finally:fcntl.flock(f,fcntl.LOCK_UN)


def run(mem,m,config,seconds=8):
    with worker_lock(mem.home) as acquired:
        if not acquired:return {'busy':True,'recovered':0}
        try:
            return run_locked(mem,m,config,seconds)
        except sqlite3.OperationalError as error:
            if not writer_busy(error):raise
            # The SQLite busy timeout elapsed. The source and last committed
            # cursor remain available for the next worker, even after restart.
            state={'checked_at':m.now(),'deferred':'database busy','retry_pending':True}
            m.write_json_atomic(mem.home/'reconcile-status.json',state)
            return state


def resolve_retry(mem, m, item, retry):
    prefix = item['call']['id'] + ':'
    mem.db.execute("""UPDATE memory_diagnostics SET resolved_at=?,resolution=?
        WHERE stage='reconcile' AND resolved_at IS NULL
        AND ((tool=? AND substr(message,1,?)=?) OR tool=?)""",
        (m.now(), 'transcript retry completed', item['path'], len(prefix), prefix, str(retry)))


def handoff_candidate(mem, m, item, path):
    """Plan a narrow repair for a known validation failure, never replay a tool."""
    call = item['call']
    raw = call['input']
    key = raw.get('request_id')
    if (item['is_error'] is not True or not call['name'].endswith('project_memory_remember')
            or raw.get('kind')!='handoff' or not isinstance(key,str) or not key.strip()
            or raw.get('supersedes') is not None or raw.get('platform')!=call['platform']
            or raw.get('session_id')!=call['sid']):
        raise InvalidNote('Missing identity or conflicting request.')
    if path.stem != m.digest(item['path']+':'+call['id']):
        raise InvalidNote('Unexpected journal filename.')
    stamp = dt.datetime.fromisoformat(call['timestamp'].replace('Z','+00:00'))
    if stamp.tzinfo is None or stamp>dt.datetime.now(dt.timezone.utc):
        raise InvalidNote('Invalid event date.')
    marker = attempt_marker(m,raw)
    recorded = mem.db.execute("""SELECT 1 FROM memory_diagnostics WHERE stage='mcp'
        AND tool='project_memory_remember' AND substr(message,-?)=?
        AND (message LIKE 'task_id must be %' OR message LIKE 'Unknown work status.%')""",
        (len(marker),marker)).fetchone()
    if not recorded:
        raise InvalidNote('No matching validation diagnostic.')
    args = m.normalize_tool_args(raw)
    if not all(isinstance(args.get(f),str) and args[f].strip() for f in ('text','title')):
        raise InvalidNote('Empty note.')
    ref = m.scope_args(call['cwd'],call['sid'],call['platform'])
    supplied = m.scope_args(args.get('cwd',call['cwd']),call['sid'],call['platform'],args.get('scope','auto'))
    project = mem.resolve(ref)
    if mem.resolve(supplied)['id']!=project['id']:
        raise InvalidNote('Conflicting project.')
    entry = confirmed_note(mem,m,call)
    return project,args,entry


def repair_handoffs(mem, m, apply=False):
    """Restore only explicitly requested, validated historic handoffs. Preserve raw evidence."""
    counts = dict(restore=0,restored=0,confirmed=0,review=0)
    with worker_lock(mem.home) as acquired:
        if not acquired:
            raise RuntimeError('Transcript recovery is busy. Retry later.')
        for path in sorted((mem.home/'transcript-rejected').glob('*.json')):
            try:
                item = json.loads(path.read_bytes())
                project,args,entry = handoff_candidate(mem,m,item,path)
            except (KeyError,ValueError,TypeError,AttributeError):
                counts['review']+=1
                continue
            if entry is None:
                counts['restore']+=1
            else:
                counts['confirmed']+=1
            if not apply:
                continue
            call = item['call']
            key = args['request_id']
            with mem.transaction():
                if entry is None:
                    # An ordinary writer can win between validation and BEGIN.
                    if mem.db.execute("SELECT 1 FROM entries WHERE source='note' AND source_key=?",(key,)).fetchone():
                        counts['review']+=1
                        continue
                    fingerprint = m.note_fingerprint(args['title'],args['text'],'handoff',None)
                    row = mem.insert(project['id'],'handoff',args['title'],args['text'],'note',key,
                                     created=call['timestamp'],session=call['sid'],cwd=project.get('root') or call['cwd'],
                                     source_hash=fingerprint)
                    entry = row['id']
                    counts['restored']+=1
                acknowledge_note(mem,m,call,entry)
                resolve_retry(mem,m,item,mem.home/'transcript-retry'/path.name)
            archive=mem.home/'transcript-resolved'
            archive.mkdir(exist_ok=True)
            target=archive/path.name
            if target.exists() and target.read_bytes()!=path.read_bytes():
                raise ValueError('Different archived evidence already exists.')
            os.replace(path,target)
    return counts


def report_failure(mem, m, path, call, error):
    """A failed MCP call and its transcript represent one incident."""
    if call['name'].endswith('project_memory_remember'):
        marker=attempt_marker(m,call['input'])
        if marker and mem.db.execute("""SELECT 1 FROM memory_diagnostics WHERE stage='mcp'
                AND tool='project_memory_remember' AND resolved_at IS NULL AND substr(message,-?)=?""",
                (len(marker),marker)).fetchone():
            return
    diagnostic(mem,m,str(path),str(call['id'])+': '+str(error))


def check_rejected(mem, m, start, seconds):
    # Only check receipts. Never replay a rejected payload as a new note.
    for path in (mem.home/'transcript-rejected').glob('*.json'):
        if time.monotonic()-start >= seconds:
            break
        try:
            item = json.loads(path.read_bytes())
            call = item['call']
            if not item['is_error'] or 'project_memory_remember' not in call['name']:
                continue
            entry_id = confirmed_note(mem, m, call)
            if entry_id is None:
                continue
            with mem.transaction():
                acknowledge_note(mem, m, call, entry_id)
                resolve_retry(mem, m, item, mem.home/'transcript-retry'/path.name)
            archive=mem.home/'transcript-resolved'
            archive.mkdir(exist_ok=True)
            target=archive/path.name
            if target.exists() and target.read_bytes()!=path.read_bytes():
                raise ValueError('Different archived evidence already exists.')
            os.replace(path,target)
        except (ValueError, KeyError, TypeError):
            # The original failure and rejected record stay visible.
            continue


def run_locked(mem,m,config,seconds):
    prepare(mem);start=time.monotonic();total=0;files=0
    since=config['since'];epoch=dt.datetime.fromisoformat(since.replace('Z','+00:00')).timestamp()
    for retry in (mem.home/'transcript-retry').glob('*.json'):
        if time.monotonic()-start>=seconds:break
        try:
            item=json.loads(retry.read_text(encoding='utf8'))
            total+=recover_tool(mem,m,item['call'],item['result'],item['is_error'])
            resolve_retry(mem, m, item, retry)
            retry.unlink(missing_ok=True)
        except InvalidNote as error:
            # Preserve the original and the diagnostic for manual inspection.
            target = mem.home/'transcript-rejected'/retry.name
            target.parent.mkdir(exist_ok=True)
            report_failure(mem,m,item['path'],item['call'],error)
            os.replace(retry, target)
        except Exception as e:
            if writer_busy(e):raise
            diagnostic(mem,m,str(retry),e)
    check_rejected(mem, m, start, seconds)
    candidates=[]
    for platform,root in config['roots'].items():
        root=Path(root)
        paths=root.glob('*/*.jsonl') if platform=='claude' else root.rglob('*.jsonl')
        for path in paths:
            stat=path.stat()
            if stat.st_mtime<epoch:continue
            sid=path.stem if platform=='claude' else path.stem[-36:]
            if not re.fullmatch(r'[0-9a-fA-F-]{36}',sid):continue
            prior=mem.db.execute('SELECT * FROM transcript_cursors WHERE path=?',(str(path.resolve()),)).fetchone()
            if prior and prior['offset']==stat.st_size and prior['mtime_ns']==stat.st_mtime_ns and not needs_order_rescan(mem,prior,path.resolve()):continue
            candidates.append((prior['last_scan'] if prior else '',platform,str(path),sid))
    for _,platform,path,sid in sorted(candidates):
        if time.monotonic()-start>=seconds:break
        try:
            result=scan(mem,m,path,platform,sid,since,seconds=min(2,max(.1,seconds-(time.monotonic()-start))))
            total+=result['recovered'];files+=1
        except Exception as e:
            if writer_busy(e):raise
            diagnostic(mem,m,path,e)
    m.write_json_atomic(mem.home/'reconcile-status.json',{'checked_at':m.now(),'files_processed':files,'files_waiting_at_start':len(candidates),'recovered_this_run':total})
    return {'recovered':total,'files':files,'candidates':len(candidates)}


def kick(home):
    """Short on-demand repair process, not a scheduler or permanent daemon."""
    home=Path(home);config=home/'reconcile-config.json'
    if not config.exists():return
    value=json.loads(config.read_text(encoding='utf8'))
    if not value.get('enabled'):return
    # The worker lock handles concurrent hosts; no host/app restart is needed.
    with (home/'reconcile-worker.log').open('ab') as log:
        subprocess.Popen([sys.executable,str(Path(__file__).with_name('memory.py')),'--home',str(home),'reconcile'],
                         stdin=subprocess.DEVNULL,stdout=log,stderr=log,
                         creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),close_fds=True)
