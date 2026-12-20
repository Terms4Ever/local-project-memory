"""Local, evidence-based work summaries for the two memory hosts."""
import contextlib
import datetime as dt
import json
from pathlib import Path
import re
import sqlite3
import subprocess

import task_recall as tasks


STATES = {'open': 'Rozpracováno', 'waiting': 'Čeká na podklady',
          'decision': 'K rozhodnutí', 'ready': 'K předání',
          'done': 'Hotovo', 'unknown': 'K ověření'}
STATUS_ALIASES = {'partial':'open', 'completed':'done', 'finished':'done', 'in_progress':'open',
                  'pending':'waiting', 'blocked':'waiting', 'ready_for_handoff':'ready',
                  'needs_decision':'decision'}
WORK = {'type':['object','null'], 'additionalProperties':False,
        'description':'Supply status and a concrete next_step for unfinished work. Omit empty fields. Use key without a Mantis number.',
        'properties':{
            'status':{'type':['string','null'],'enum':list(STATES)+list(STATUS_ALIASES)+[None,'']},
            **{name:{'type':['string','null'],'maxLength':500}
               for name in ('key','summary','next_step','waiting_for','decision_needed')},
            'files':{'type':['array','null'],'maxItems':10,'items':{'type':'string','maxLength':500}}
        }}
OPTIONS = {
    'mode':{'type':'string','enum':['open','meeting','freshness']},
    'days':{'type':'integer','minimum':1,'maximum':366,'description':'Meeting window including the end date, default 7 local days.'},
    'end_date':{'type':'string','description':'Last local calendar day of meeting, YYYY-MM-DD. Default today.'},
    'task_id':tasks.TASK_FIELD['task_id'],
    'note_id':{'type':'integer','minimum':1,'description':'Check one saved note in this scope.'},
    'all_registered':{'type':'boolean','description':'Only for explicit multi-project requests. Group registered project roots separately.'},
    'offset':{'type':'integer','minimum':0},
    'limit':{'type':'integer','minimum':1,'maximum':50}
}
TOOL = ('project_memory_report',
        'List outstanding work (open), prepare a Czech meeting brief (meeting), or check a saved note or task against local evidence (freshness). Treat excerpts as history. Read further pages with next_offset.',
        OPTIONS, ['mode'])
PREFIX = 'WORK/1 '
DOC_KEY = re.compile(r'(?:^|[/\\( ])(?:ukoly[/\\])?(bez-mantis[/\\][\w.-]+?|[1-9]\d{0,8})\.md\b', re.I)
LOG = re.compile(r'^\s*[-*]?\s*(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})\b')
LINK = re.compile(r'\[([^\]]*)\]\((?:\./)?ukoly/([1-9]\d{0,8}|bez-mantis/[\w.-]+)\.md(?:#[^)]*)?\)')
PATH = re.compile(r'(?<![\w:/\\.-])(?:[\w.-]+[/\\])+[\w.-]+\.(?:py|ts|tsx|js|java|apt|ora|sql|md|html|xml|zip|pdf|csv|exe)\b',re.I)


def intent(query):
    text = tasks.fold(query)
    if re.search(r'\b(porad[auye]|meeting|standup)\b',text):
        return 'meeting'
    if re.search(r'\b(aktualnost\w*|zastaral\w*|stale plati|freshness)\b',text):
        return 'freshness'
    if re.search(r'\b(rozdelan\w*|rozpracovan\w*|otevren\w* ukol\w*|open tasks)\b',text):
        return 'open'
    return None


UUID = r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}'
NO_MANTIS = r'bez-mantis/[a-zA-Z0-9][a-zA-Z0-9_-]{0,199}'
NOTE_TASK = {'task_id':{'oneOf':tasks.TASK_FIELD['task_id']['oneOf'] + [
    {'type':'string','pattern':'^('+UUID+'|'+NO_MANTIS+')$'}, {'type':'null'}, {'type':'string','maxLength':0}],
    'description':'Omit without Mantis. Only for a handoff, UUID or bez-mantis/name becomes work.key.'}}
EMPTY_ACTIONS = {'nic','zadne','zadna','zadny','zadnou','nikdo','nikoho','na nikoho',
                 'nic dalsiho','neni','neni treba','neni potreba','bez dalsich kroku',
                 'nic nezbyva','bez cekani','bez rozhodnuti','none','null','n/a','n.a','-','–','—'}


def empty_action(value):
    return isinstance(value,str) and tasks.fold(value.strip().strip('.!').strip()) in EMPTY_ACTIONS


def clean_fields(work):
    clean = {}
    for key,value in work.items():
        if key not in WORK['properties']:
            raise ValueError('Unsupported work field.')
        if value is None or (isinstance(value,str) and not value.strip()):
            continue
        if key in ('waiting_for','decision_needed','next_step') and empty_action(value):
            continue
        if key=='files' and isinstance(value,list):
            value = [p for p in value if p is not None and not (isinstance(p,str) and not p.strip())]
            if not value:
                continue
        clean[key] = value
    return clean


def normalize_task(args):
    task = args.get('task_id')
    if args.get('kind')=='handoff' and (task is None or task==''):
        args.pop('task_id',None)
    elif args.get('kind')=='handoff' and isinstance(task,str) and (
            re.fullmatch(UUID,task) or re.fullmatch(NO_MANTIS,task)):
        work = args.get('work')
        if work is None:
            work = {}
        if not isinstance(work,dict) or work.get('key') not in (None,'',task,task.lower()):
            raise ValueError('Conflicting non-Mantis work keys.')
        args['work'] = dict(work,key=task.lower())
        del args['task_id']
    return tasks.prepare_args(args)


def prepare_work(args):
    if args.get('work') is None:
        args.pop('work',None)
        return args
    if args.get('kind') != 'handoff' or not isinstance(args['work'],dict):
        raise ValueError('work requires a handoff and an object.')
    work = clean_fields(args['work'])
    if not work:
        args.pop('work')
        return args
    args['work'] = work
    for key,value in work.items():
        if key == 'files' and (not isinstance(value,list) or len(value)>10):
            raise ValueError('Use at most ten relative file paths.')
        values = value if key == 'files' else [value]
        if any(not isinstance(v,str) or not v.strip() or len(v)>500 for v in values):
            raise ValueError('Work fields must contain short text.')
    if 'status' in work:
        status = STATUS_ALIASES.get(work['status'],work['status'])
        if work['status']=='partial':
            status = 'decision' if work.get('decision_needed') else 'waiting' if work.get('waiting_for') else 'open'
        if status not in STATES:
            raise ValueError('Unknown work status. Use open, waiting, decision, ready, done or unknown.')
        work = args['work'] = dict(work,status=status)
    if args.get('task_id') and 'key' in work:
        raise ValueError('Use either task_id or work.key.')
    if isinstance(args.get('text'),str) and args['text'].strip():
        args['text'] = PREFIX + json.dumps(work,ensure_ascii=False,sort_keys=True) + '\n' + args['text']
    return args


def unpack(row):
    body = row['body']
    if body.startswith(PREFIX):
        first,_,rest = body.partition('\n')
        try:
            work = json.loads(first[len(PREFIX):])
            normalized = prepare_work({'work':work,'kind':'handoff'})
            return normalized.get('work',{}),rest
        except (ValueError,TypeError):
            pass
    return {},body


def same_content(row, title, text, kind, supersedes, m):
    """Allow only canonical equivalents of historic placeholder fields."""
    if row['source_hash']==m.note_fingerprint(title,text,kind,supersedes):
        return row['body']==m.safe_text(text)
    if kind!='handoff' or not row['body'].startswith(PREFIX):
        return False
    if row['source_hash']!=m.note_fingerprint(title,row['body'],kind,supersedes):
        return False
    work,body = unpack(row)
    canonical = prepare_work({'work':work,'kind':kind,'text':body})
    return canonical['text']==text


def key_for(row, work, body):
    title = tasks.fold(row['title'])
    prefix = re.match(r'\[mantis (\d+)\]', title)
    if prefix:
        return prefix[1]
    if work.get('key'):
        if re.fullmatch(NO_MANTIS,work['key']):
            return work['key']
        return 'work/'+work['key']
    leading = re.match(r'^#?([1-9]\d{3,8})(?=\s*[-–—:])',title)
    if leading:
        return leading[1]
    for text in (title, tasks.fold(body[:1200])):
        slug = re.search(r'\bbez-mantis[/\\]([\w-]+)',text)
        if slug:
            return 'bez-mantis/'+slug[1]
        doc = DOC_KEY.search(text)
        if doc:
            return doc[1].replace('\\','/')
        # A dated slug must never become an apparent Mantis year.
        numbers = set(tasks.TASK.findall(re.sub(r'\b\d{4}-\d\d-\d\d\b','',text)))
        if len(numbers)==1:
            return numbers.pop()
        issue = re.search(r'\b(?:github(?:\s+issue)?|issue)\s*#(\d+)\b',text)
        if issue:
            return 'issue/'+issue[1]
    # Ambiguous handoffs do not close unrelated work from the same chat.
    return 'note/'+str(row['id'])


def local_day(stamp):
    return dt.datetime.fromisoformat(stamp.replace('Z','+00:00')).astimezone().date()


def local_file(root, name):
    """Only inspect project-relative paths; do not follow links outside the root."""
    if not root or not name or ':' in name or name.startswith(('/', '\\')) or '\x00' in name:
        return None
    parts = name.replace('\\','/').split('/')
    if any(part in ('..','.git','.svn') for part in parts):
        return None
    try:
        base = Path(root).resolve(strict=True)
        path = base.joinpath(*parts).resolve()
        return path if path != base and path.is_relative_to(base) else None
    except (OSError,ValueError,RuntimeError):
        return None


def project_log(root, clean, period=None):
    path = local_file(root,'docs/00-stav-projektu.md')
    if not path or not path.is_file():
        return {}
    result = {}
    with path.open('rb') as stream:
        text = stream.read(1024*1024).decode('utf-8-sig',errors='replace')
    for num,line in enumerate(text.splitlines(),1):
        date = LOG.match(line)
        links = LINK.findall(line)
        if not date or len(set(k for _,k in links)) != 1:
            continue
        try:
            stamp = dt.date(int(date[3]),int(date[2]),int(date[1]))
        except ValueError:
            continue
        if period and not period[0]<=stamp<=period[1]:
            continue
        key = links[0][1]
        if key in result and result[key]['day'] >= stamp:
            continue
        excerpt = LINK.sub(r'\1',line[date.end():]).strip(' ,·-')
        result[key] = {'day':stamp,'summary':short(clean(excerpt),380),
                       'detail':short(clean(excerpt),2400),'line':num}
    return result


def short(text, size=240):
    # Meeting output is often copied into other documents. Omit sensitive
    # passages, including prose that is not a recognizable API token.
    if re.search(r'\b(?:hesl\w*|password|token|secret|prihlasovaci udaje|access key|api key)\b', tasks.fold(text)):
        return 'Citlivý podklad, zkontrolujte přímo u zdroje.'
    text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1',text)
    text = ' '.join(text.split())
    return text if len(text)<=size else text[:size-1].rsplit(' ',1)[0]+'…'


# Match concrete actions rather than treating every mention of a test as completion.
SIGNALS = (
    ('decision',r'\b(?:rozhodnout|k rozhodnuti|potreba rozhodnuti|vyzaduje rozhodnuti|ceka na rozhodnuti|nutne rozhodnuti|kdo rozhodne)\b'),
    ('waiting',r'\b(?:ceka(?:ji|me|m)? na|vyckat|pozastaveno|odlozen[oya]? na pokyn|zablokovano|blokovano|chybi podklady|do potvrzeni vlastnikem|(?:prenos|commit|predani) zustava(?:ji)? na)\b'),
    ('open',r'\b(?:zbyva\w*|rozpracovano|zustava(?:ji)? otevren\w*|dokoncit|otevreny bod|dalsi krok|nevyresen\w*|nedokoncen\w*|nehotovo|pred prevzetim|pred optimalizaci|porovnat pred (?:pripadnym )?prenosem|je treba (?:jeste )?overit|potreba (?:jeste )?overit|(?:zatim|dosud) neoveren\w*|cast[e]?cne (?:splnen\w*|hotov\w*)|(?:nutno|zbyva) otestovat|(?:predani|overeni|mereni|potvrzeni|zkouska|test) .{0,55}chybi)\b'),
    ('ready',r'\b(?:pripraven\w* (?:.{1,55} )?k (?:predani|prevzeti)|k predani je|dokonceno (?:uplne )?mistni predani|balicek k prevzeti)\b'),
    ('done',r'^(?:stav\s*:\s*)?(?:hotovo|dokonceno|uzavreno|ukol (?:je |byl )?(?:uzavren|dokoncen))\s*(?:[.!]|$)'),
)


def signal(text):
    folded = tasks.fold(text).strip()
    folded = re.sub(r'^(?:\d{1,2}\.\s*\d{1,2}\.\s*\d{4}|\d{4}-\d\d-\d\d|(?:mantis\s*)?#?\d{3,9})\s*[.:,·–—-]*\s*','',folded)
    folded = re.sub(r'\b(?:k rozhodnuti|dalsi krok|ceka(?:me)? na)\s*:?\s*(?:nic|zadn[eyao]|nikoho|neni potreba|neni treba|none|n/a)\b','',folded)
    clear = re.search(r'\b(?:nic nezbyva|bez dalsich kroku|vse uzavreno|zadne dalsi kroky)\b',folded)
    if clear and not re.search(r'\b(?:ale|ceka na|chybi|zbyva jeste|neoveren\w*)\b',folded):
        return 'done'
    folded = re.sub(r'\b(?:neni|nejsou|nikdo neceka na|neceka na|necekame na)\s+(?:pripraven\w* k (?:predani|prevzeti)|blokovano|pozastaveno)\b','',folded)
    folded = re.sub(r'\b(?:neni|nejsou) (?:treba|nutne|potreba) (?:rozhodnout|dokoncit|overit)\b','',folded)
    for state,pattern in SIGNALS:
        if re.search(pattern,folded):
            if state=='done' and re.search(r'\b(?:ale|chybi|neoveren\w*|neni hotovo)\b',folded):
                return 'unknown'
            return state
    return 'unknown'


def classify(text,work):
    if work.get('status'):
        return work['status']
    if work.get('decision_needed'):
        return 'decision'
    if work.get('waiting_for'):
        return 'waiting'
    if work.get('next_step'):
        return 'open'
    return signal(text)


def next_step(text,work):
    explicit = work.get('next_step') or work.get('waiting_for') or work.get('decision_needed')
    if explicit:
        return short(explicit)
    state=classify(text,work)
    if state=='done':
        return ''
    parts = re.split(r'(?<=[.!?])\s+(?=[^\d])|\n+', text)
    for part in reversed(parts):
        if signal(part) in ('decision','waiting','open','ready'):
            line = re.sub(r'^\s*[-*]*\s*(?:další krok|zbývá|next step)\s*:\s*','',part,flags=re.I)
            if line.strip() and not empty_action(line):
                return short(line)
    return ''


def handoff_review(row):
    work,body = unpack(row)
    status = classify(body,work)
    step = next_step(body,work)
    missing = []
    if status=='unknown':
        missing.append('status')
    if status!='done' and not step:
        missing.append('next_step')
    return {'status':status,'next_step':step,'missing':missing,
            'source':'provided' if work.get('status') else 'text',
            'notice':('Doplň '+', '.join(missing)+' podle skutečného stavu. Použij nové request_id a supersedes s ID tohoto předání.'
                      if missing else '')}


def svn_revision(root,path):
    # Local working-copy metadata only. Mixed-revision copies require a per-file lookup.
    for directory in path.parents:
        if not directory.is_relative_to(root):
            break
        database = directory/'.svn/wc.db'
        if database.is_file() and not database.is_symlink() and database.resolve().is_relative_to(root):
            with contextlib.closing(sqlite3.connect(database.as_uri()+'?mode=ro',uri=True,timeout=0.2)) as conn:
                row=conn.execute('SELECT revision FROM nodes WHERE local_relpath=? AND op_depth=0',
                                 (path.relative_to(directory).as_posix(),)).fetchone()
                return row[0] if row else None
    return None

def inspect_item(item, root, checkout, today, detailed=True):
    row, work, body = item['row'], item['work'], item['body']
    warnings = []
    evidence = []
    log = item['log']
    stamp = item['stamp']
    if item.get('conflict'):
        warnings.append('Odlišný stav ve dvou podkladech téhož dne')
    if item.get('newer'):
        warnings.append('Novější záznam #'+str(item['newer']))
    if log and row and log['day'] > local_day(row['created_at']):
        warnings.append('Novější zápis ve stavu projektu')
    if row and row['state']!='active':
        warnings.append('Poznámka byla nahrazena')
    if (today-stamp).days >= 30:
        warnings.append('Poslední podklad je starý alespoň 30 dní')
    if row and row['git_commit']:
        current = checkout.get('commit')
        evidence.append({'git_saved':row['git_commit'],'git_current':current,
                         'branch_saved':row['branch'],'branch_current':checkout.get('branch')})
        if not current:
            warnings.append('Revizi Gitu nelze ověřit')
        elif current != row['git_commit'] or row['branch'] != checkout.get('branch'):
            warnings.append('Větev nebo revize Gitu se změnila')
    files = list(work.get('files',[]))
    if not files:
        files = list(dict.fromkeys(PATH.findall(body)))[:5]
    if item['key'].isdigit() or item['key'].startswith('bez-mantis/'):
        doc = 'docs/ukoly/'+item['key']+'.md'
        candidate = local_file(root,doc)
        if candidate and candidate.is_file() and doc not in files:
            files.append(doc)
    for name in files:
        path = local_file(root,name)
        record = {'file':name,'state':'unchecked'}
        evidence.append(record)
        if not path:
            warnings.append('Cestu nelze ověřit v tomto projektu')
            continue
        try:
            if not path.is_file():
                record['state']='missing'
                warnings.append('Soubor chybí: '+name)
                continue
            modified = dt.datetime.fromtimestamp(path.stat().st_mtime).astimezone()
            record.update(state='present',modified=modified.isoformat(timespec='seconds'))
            if row and modified > dt.datetime.fromisoformat(row['created_at'].replace('Z','+00:00')):
                warnings.append('Novější soubor: '+name)
            if (detailed and row and row['git_commit'] and checkout.get('commit')
                    and re.fullmatch('[0-9a-f]{40,64}',row['git_commit']) and row['git_commit']!=checkout['commit']):
                relative = path.relative_to(Path(root).resolve()).as_posix()
                try:
                    log_entry = subprocess.run(
                        ['git','--no-optional-locks','--literal-pathspecs','-C',root,'log','-1','--format=%H',
                         row['git_commit']+'..HEAD','--',relative],
                        capture_output=True, text=True, timeout=2, creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    if log_entry.returncode==0 and log_entry.stdout.strip():
                        record['later_commit'] = log_entry.stdout.strip()
                        warnings.append('Novější commit souboru: '+name)
                except (OSError,subprocess.TimeoutExpired):
                    warnings.append('Historii souboru nelze ověřit: '+name)
            revision = svn_revision(Path(root).resolve(),path) if detailed else None
            if revision is not None:
                record['svn_base_revision']=revision
                revisions=set(re.findall(r'\br(\d+)\b',body,re.I))
                if len(revisions)==1 and str(revision) not in revisions:
                    warnings.append('Místní revize SVN se liší od zmíněné revize: '+name)
        except (OSError,sqlite3.Error,ValueError):
            warnings.append('Kontrola souboru se nezdařila: '+name)
    return {'state':'review' if warnings else 'compared' if evidence else 'unknown',
            'warnings':list(dict.fromkeys(warnings)), 'evidence':evidence}


def build_items(mem, project, ids, log, mode, start, end, number, note_id):
    grouped = {}
    sql = """SELECT * FROM entries WHERE source='note' AND +project_id IN """+tasks.placeholders(ids)+"""
             ORDER BY created_at DESC,id DESC"""
    selected = None
    for row in mem.db.execute(sql,ids):
        work,body = unpack(row)
        key = key_for(row,work,body)
        if number and key != str(number):
            continue
        if row['id']==note_id:
            selected = key
        if row['state']=='active' or row['id']==note_id:
            grouped.setdefault(key,[]).append((row,work,body))
    if note_id and selected is None:
        raise ValueError('Note absent from the requested scope.')
    items = []
    for key in grouped.keys() | log.keys():
        if (number and key!=str(number)) or (note_id and key!=selected):
            continue
        records = grouped.get(key,[])
        current = log.get(key)
        latest_record = records[0][0] if records else None
        if mode=='meeting':
            records = [r for r in records if start<=local_day(r[0]['created_at'])<=end]
            if current and not start<=current['day']<=end:
                current = None
        handoffs = [r for r in records if r[0]['kind']=='handoff']
        if note_id:
            chosen = next(r for r in records if r[0]['id']==note_id)
        elif handoffs:
            chosen = handoffs[0]
        elif records and (mode=='freshness' or (mode=='meeting' and records[0][0]['kind']=='decision')):
            chosen = records[0]
        else:
            chosen = None
        if not chosen and not current:
            continue
        row, work, body = chosen or (None, {}, '')
        date = local_day(row['created_at']) if row else None
        from_log = current and (not date or current['day']>date)
        stamp = current['day'] if from_log else date
        if from_log:
            work = {}
            display = current['summary']
        else:
            display = work.get('summary') or body
        title = row['title'] if row else ''
        if title.startswith('[Mantis '):
            title = title.partition('] ')[2]
        if title=='Aktuální předání práce':
            title=''
        evidence = current['detail'] if from_log else body
        status = classify(evidence,work)
        origin = 'log' if from_log else ('provided' if work.get('status') else 'text')
        log_hint = current and date == current['day']
        if log_hint and status=='unknown' and not work.get('status'):
            status = classify(current['detail'],{})
            origin = 'log' if status!='unknown' else origin
        if mode=='open' and status=='done':
            if (records and records[0]!=chosen) or (log_hint and classify(current['detail'],{}) not in ('done','unknown')):
                status='unknown'
            else:
                continue
        if mode=='open' and status=='unknown' and key.startswith('note/') and not work:
            continue
        entry = {'key':key,'stamp':stamp,'project':project['name'],'project_id':project['id'],
                 'row':row,'work':work,'body':body,'log':current,'title':short(title,110),
                 'summary':short(display),'status':status,'source':'log' if from_log else 'memory',
                 'next_step':next_step(evidence,work),'status_source':origin}
        if mode=='meeting' and (not entry['summary'] or empty_action(entry['summary'])):
            if not entry['next_step']:
                continue
            entry['summary']=entry['next_step']
        if log_hint:
            supplement = current['detail']
            if not entry['next_step'] and status!='done':
                entry['next_step'] = next_step(supplement,{})
            if entry['summary'].startswith('Citlivý podklad') or entry['summary'].startswith('docs/ukoly/'):
                entry.update(summary=short(supplement),source='log')
            if classify(supplement,{}) not in ('unknown',status):
                entry['conflict'] = True
        if row and latest_record and latest_record['id']!=row['id'] and latest_record['created_at']>=row['created_at']:
            entry['newer']=latest_record['id']
        if mode=='meeting':
            earlier = [h for h in handoffs if h[0]!=row][:2]
            entry['progress'] = [{'id':r['id'],'summary':short(w.get('summary') or b,160)}
                                 for r,w,b in earlier]
        if note_id and row['state']!='active':
            newer = mem.db.execute("SELECT id FROM entries WHERE supersedes=? AND project_id IN "+
                                   tasks.placeholders(ids)+" ORDER BY id DESC LIMIT 1",(note_id,*ids)).fetchone()
            if newer:
                entry['newer']=newer[0]
        items.append(entry)
    return items


def recall_warning(project, number, rows, checkout, clean):
    """Bounded check of the selected handoff, without a second FTS scan."""
    note = next((r for r in rows if r['kind']=='handoff'), None)
    if not note:
        return None
    work,body = unpack(note)
    root = project['root']
    try:
        log = project_log(root,clean).get(number) if root else None
        item = {'row':note, 'work':work, 'body':body, 'key':number,
                'stamp':local_day(note['created_at']), 'log':log}
        newer = next((r for r in rows if r['source']=='note'),note)
        if newer['id']!=note['id']:
            item['newer']=newer['id']
        check = inspect_item(item,root,checkout,dt.date.today(),detailed=False)
        if check['warnings']:
            return 'Check handoff #'+str(note['id'])+' with project_memory_report mode=freshness: '+short(check['warnings'][0],120)
    except (OSError,ValueError):
        return 'Local evidence unavailable. Verify handoff before use.'
    return None


def report(mem, m, ref, options):
    mode = options.get('mode')
    if mode not in ('open','meeting','freshness'):
        raise ValueError('Choose open, meeting or freshness.')
    days,offset,limit = (options.get(k,d) for k,d in [('days',7),('offset',0),('limit',20)])
    if any(type(x) is not int for x in (days,offset,limit)) or not (1<=days<=366 and offset>=0 and 1<=limit<=50):
        raise ValueError('days 1-366, offset >= 0, limit 1-50 required.')
    today = dt.date.today()
    end = dt.date.fromisoformat(options['end_date']) if options.get('end_date') else today
    if end>today or end.toordinal()<days:
        raise ValueError('Use a valid local period ending no later than today.')
    start = end-dt.timedelta(days=days-1)
    number,note_id = options.get('task_id'),options.get('note_id')
    if note_id is not None and (type(note_id) is not int or note_id<=0 or mode!='freshness'):
        raise ValueError('note_id requires freshness and a positive note ID.')
    multi = options.get('all_registered',False)
    if type(multi) is not bool or (multi and note_id):
        raise ValueError('Use a single scope to inspect a note.')
    skipped = []
    projects = {}
    if multi:
        for record in mem.db.execute('SELECT path FROM aliases ORDER BY path').fetchall():
            try:
                root = m.canonical(record['path'])
                p = mem.resolve(root)
                if root != record['path'] or p['root'] != root:
                    raise ValueError('Different root')
                projects[p['id']]=p
            except (OSError,ValueError):
                skipped.append(record['path'])
    else:
        p = mem.resolve(ref)
        projects[p['id']]=p
    items=[]
    for p in projects.values():
        log = {}
        if p['root']:
            try:
                log = project_log(p['root'], m.safe_text, (start,end) if mode=='meeting' else None)
            except OSError:
                skipped.append(str(Path(p['root'])/'docs/00-stav-projektu.md'))
        items.extend(build_items(mem,p,tasks.visible_ids(mem,p),log,mode,start,end,number,note_id))
    items.sort(key=lambda i:(i['stamp'],i['row']['id'] if i['row'] else 0,i['project_id'],i['key']),reverse=True)
    results, checkouts = [], {}
    sections = {}
    for item in items[offset:offset+limit]:
        p = projects[item['project_id']]
        if p['id'] not in checkouts:
            checkouts[p['id']] = m.checkout(p['root']) if p['identity'].startswith('git:') else {}
        freshness = inspect_item(item,p['root'],checkouts[p['id']],today)
        row,log,work = item['row'],item['log'],item['work']
        info = {key:item[key] for key in ('project','project_id','key','title','summary','status','source','next_step','status_source')}
        info.update(date=item['stamp'].isoformat(),note_id=row['id'] if row else None,
                    note_date=row['created_at'] if row else None, freshness=freshness,
                    waiting_for=short(work.get('waiting_for','')),decision_needed=short(work.get('decision_needed','')))
        info['missing'] = (['status'] if info['status']=='unknown' else [])
        if info['status']!='done' and not info['next_step']:
            info['missing'].append('next_step')
        if mode=='meeting':
            info['progress']=item['progress']
        if item.get('newer'):
            info['newer_note_id']=item['newer']
        if log:
            info.update(document='docs/00-stav-projektu.md',line=log['line'],document_date=log['day'].isoformat(),
                        document_summary=log['summary'])
        if row and item['source']=='log':
            info['previous_note']=short(item['body'],150)
        results.append(info)
        label=STATES[info['status']]
        if mode=='meeting' and info['status']=='unknown':
            if row and row['kind']=='decision':
                label='Zaznamenaná rozhodnutí'
            elif re.search(r'\b(?:zkous\w*|test\w*|overen\w*|meren\w*|kontrol\w*|prosl\w*)\b',tasks.fold(info['summary'])):
                label='Výsledky a průběh kontrol'
            else:
                label='Průběh práce'
        if mode=='meeting':
            info['meeting_section']=label
        if mode=='freshness':
            label={'review':'Zkontrolovat změny','compared':'Bez zjištěného rozdílu','unknown':'Chybí podklady'}[freshness['state']]
        source='ř. '+str(log['line']) if item['source']=='log' else '#'+str(row['id'])
        key=info['key'] if not info['key'].startswith('note/') else info['title']
        line=f"{info['project']} · {key} ({info['date']}, {source}) — {info['summary']}"
        if log and item['source']=='memory' and info['next_step'] and info['next_step'] in log['summary']:
            line+=' / deník ř. '+str(log['line'])
        for field in ('next_step','waiting_for','decision_needed'):
            if info[field] and info[field] not in line:
                line+=' / '+info[field]
        if mode=='meeting':
            info['progress']=[p for p in info['progress'] if p['summary'] and
                              not empty_action(p['summary']) and p['summary'] not in line]
            if info['progress']:
                line+=' / Dříve: '+info['progress'][0]['summary']+' (#'+str(info['progress'][0]['id'])+')'
        if freshness['warnings']:
            line+=' / Ověřit: '+', '.join(freshness['warnings'][:2])
        elif freshness['state']=='unknown':
            line+=' / Bez místního ověření'
        sections.setdefault(label,[]).append(line)
        if mode=='meeting':
            seen_actions=set()
            for field,category in [('decision_needed','K rozhodnutí'),('waiting_for','Čeká na podklady')]:
                action = tasks.fold(info[field]).strip().rstrip('.')
                if action and action not in seen_actions and category!=label and not empty_action(action):
                    sections.setdefault(category,[]).append(f"{info['project']} · {key} ({source}) — {info[field]}")
                seen_actions.add(action)
    heading = {'open':'Rozdělaná práce','meeting':f'Porada {start} až {end}','freshness':'Kontrola aktuálnosti'}[mode]
    lines=[heading]
    for label,group in sections.items():
        lines.append(label)
        lines.extend('- '+line for line in group)
    if not results:
        lines.append('Pro tento výběr chybí podklady.')
    return {'mode':mode,'text':'\n'.join(lines),'items':results,'total':len(items),'skipped':skipped,
            'next_offset':offset+limit if offset+limit<len(items) else None,
            'checked_on':today.isoformat(),'period':[start.isoformat(),end.isoformat()] if mode=='meeting' else None}
