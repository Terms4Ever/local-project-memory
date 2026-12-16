"""Exact task recall and reversible links for registered folders converted to Git."""
import json
from pathlib import Path
import re
import unicodedata


def fold(text):
    return ''.join(ch for ch in unicodedata.normalize('NFKD', text.casefold())
                   if not unicodedata.combining(ch))


TASK = re.compile(r'\b(?:mantis(?:u)?|ukol(?:u|y)?|ticket|pozadavek|pokra\w*\s+(?:na|v|s))'
                  r'[\s:/\\-]*(?:c\.?\s*)?#?\s*0*([1-9][0-9]{0,8})\b')
NUMBER = re.compile(r'(?<![\w.])#?([1-9][0-9]{3,8})(?![\w]|\.\d)')
TASK_FIELD = {'task_id': {
    'oneOf': [{'type':'integer', 'minimum':1, 'maximum':999999999},
              {'type':'string', 'pattern':'^0*[1-9][0-9]*$', 'maxLength':9}],
    'description':'Positive Mantis number or 1-9 ASCII digits. Omit for work without a Mantis number.'}}


def task_number_value(value):
    if isinstance(value,str) and re.fullmatch('[0-9]{1,9}',value):
        value = int(value)
    if type(value) is not int or not 1 <= value <= 999999999:
        raise ValueError('task_id must be a positive Mantis number (at most nine digits).')
    return value


LESSON_FIELDS = {
    'reason': {'type': 'string', 'description': 'Why the user corrected this, if known.'},
    'applies_when': {'type': 'string', 'description': 'Concrete keywords for when to recall this correction.'}
}


def task_number(query):
    text = fold(query.strip())
    explicit = set(TASK.findall(text))
    if len(explicit) == 1:
        return explicit.pop()
    if not explicit and re.fullmatch(r'#?[1-9][0-9]{3,8}[.!?]?', text):
        return text.strip('#.!?')
    return None


def feedback(prompt):
    """Only explicit requests to remember a rule, never quoted or inferred advice."""
    match = re.match(r'^(?:zapamatuj si|pamatuj si|remember that)\b[,:\s]+(?:ze\s+)?', fold(prompt.strip()))
    if not match:
        return None
    content = prompt.strip()[match.end():].strip()
    if not content or content.endswith('?'):
        return None
    number = task_number(content)
    return (f'[Mantis {number}] ' if number else '') + 'Výslovná připomínka', content


def prepare_args(args):
    task = args.get('task_id')
    if task is not None:
        task = args['task_id'] = task_number_value(task)
    if task and isinstance(args.get('title'), str) and args['title'].strip():
        mentioned = set(TASK.findall(fold(args['title'])))
        if mentioned and mentioned != {str(task)}:
            raise ValueError('Title refers to a different Mantis task.')
        tag = f'[Mantis {task}] '
        if not args['title'].startswith(tag):
            args['title'] = tag + args['title']
    details = []
    for field, label in [('applies_when', 'Kdy'), ('reason', 'Důvod')]:
        if field in args:
            value = args[field]
            if args.get('kind') not in ('correction', 'preference') or not isinstance(value, str) or not value.strip():
                raise ValueError(f'{field} requires a correction or preference and nonempty text.')
            details.append(label + ': ' + ' '.join(value.split()))
    if details and isinstance(args.get('text'), str) and args['text'].strip():
        args['text'] = '\n'.join(details + [args['text']])
    return args


def link_folder(mem, cwd, canonical, git_info, write_json, remove=False):
    root = canonical(cwd)
    info = git_info(root)
    if not info or info[0] != root or info[1] != canonical(Path(root)/'.git'):
        raise ValueError('Use the exact original folder at the primary Git root.')
    project = mem.resolve(root)
    previous = mem.db.execute("""SELECT p.id FROM projects p JOIN aliases a ON a.project_id=p.id
        WHERE a.path=? AND p.identity=? AND p.root=? AND p.legacy=0""",
        (root, 'folder:'+root, root)).fetchone()
    if not previous:
        raise ValueError('No matching registered folder at this exact Git root.')
    path = mem.home/'folder-links'/(project['id']+'.json')
    link = {'git':project['id'], 'folder':previous['id'], 'root':root}
    if remove:
        path.unlink(missing_ok=True)
    else:
        write_json(path, link)
    return {**link, 'linked':not remove}


def visible_ids(mem, project):
    ids = (project['id'],)
    if not project['identity'].startswith('git:'):
        return ids
    path = mem.home/'folder-links'/(project['id']+'.json')
    try:
        link = json.loads(path.read_bytes())
    except FileNotFoundError:
        return ids
    root = link['root']
    if (link['git'] == project['id'] and project['identity'] == 'git:'+str(Path(root)/'.git')
            and mem.db.execute("""SELECT 1 FROM projects p JOIN aliases a ON p.id=a.project_id
                WHERE p.id=? AND p.identity=? AND p.root=? AND a.path=? AND p.legacy=0""",
                (link['folder'], 'folder:'+root, root, root)).fetchone()):
        return ids + (link['folder'],)
    return ids


def placeholders(ids):
    return '(' + ','.join('?' for _ in ids) + ')'


def scoped_query(ids, expression):
    scopes = ' OR '.join('scope_key:"p'+pid+'"' for pid in ids)
    return '('+scopes+') AND ('+expression+')'


def matches(row, number, recall_text):
    title = fold(row['title'])
    # An explicit title determines ownership even when another task is referenced.
    tags = set(TASK.findall(title))
    if tags:
        return number in tags
    if number in NUMBER.findall(title):
        return True
    body = fold(recall_text(row))
    tags = set(TASK.findall(body))
    if tags:
        return number in tags
    return number in NUMBER.findall(body)


def evidence(db, ids, number, exclude, indexed, recall_text):
    query = '"'+number+'"'
    if indexed:
        query = scoped_query(ids, '(category:"notes" OR category:"history") AND '+query)
    # Start with exact FTS hits. The date index otherwise scans a whole project first.
    records = db.execute("""SELECT e.* FROM entries_fts CROSS JOIN entries e ON e.id=entries_fts.rowid
        WHERE entries_fts MATCH ? AND e.project_id IN """+placeholders(ids)+"""
        AND e.state='active' AND e.source_key<>? AND (e.source='note' OR e.kind='prompt')
        ORDER BY e.created_at DESC,e.id DESC""", (query,*ids,exclude))
    return [r for r in records if matches(r, number, recall_text)
            and not (r['kind']=='prompt' and recall_text(r).lstrip().startswith('<'))]


def lessons(db, ids, terms, number, exclude):
    if not terms and not number:
        return []
    words = set(terms) - {'mantis','ukol','pokracuj','pokracujeme','oprava','prosim','projekt'}
    # Unary + disqualifies the project/date index here. Only the small set of
    # notes should be visited, even when the project has millions of tool events.
    rows = db.execute("""SELECT * FROM entries WHERE +project_id IN """+placeholders(ids)+"""
        AND source='note' AND state='active' AND kind IN ('preference','correction')
        AND source_key<>? ORDER BY created_at DESC,id DESC""", (*ids,exclude))
    result = []
    for row in rows:
        tags = set(TASK.findall(fold(row['title']))) or set(TASK.findall(fold(row['body'])))
        if tags and number not in tags:
            continue
        text = row['body']
        trigger = text.splitlines()[0][5:] if text.startswith('Kdy: ') else row['title']+' '+text
        hits = words.intersection(re.findall(r'[^\W_]+',fold(trigger)))
        if hits or (tags and number in tags):
            result.append((len(hits), row))
    return [row for _,row in sorted(result,key=lambda pair:-pair[0])[:2]]


def task_references(rows, recall_text):
    """Provide dated source IDs for details that may have fallen out of the newest note."""
    categories = {
        'files': r'\.(?:apt|ora|sql|java|ts|tsx|py|xml|vue|js|php|zip|exe|html|pdf)\b|\bsoubor',
        'tests': r'\b(?:test|overen|vyzkous|zkousk|kontrol)',
        'commit': r'\b(?:commit|svn|reviz|r[0-9]{2,}\b)',
        'deployment': r'\b(?:nasaz|produk[cč]|deploy)',
        'remaining': r'\b(?:zbyva|ceka|otevren|dalsi krok|navaz|nedokonc|chybi)',
    }
    refs = {}
    for row in rows:
        if row['source'] != 'note':
            continue
        text = fold(recall_text(row))
        for key, pattern in categories.items():
            if key not in refs and re.search(pattern, text):
                refs[key] = row['id']
        if len(refs) == len(categories):
            break
    return refs


def task_groups(rows):
    def one(*kinds, first=False):
        candidates = reversed(rows) if first else rows
        return [r for r in candidates if r['kind'] in kinds][:1]
    return [('LATEST TASK HANDOFF',one('handoff')),
            ('TASK CORRECTION',one('correction','preference')),
            ('TASK DECISION',one('decision')), ('FIRST RECORDED REQUEST',one('prompt',first=True)),
            ('RECENT TASK REQUEST',one('prompt')), ('TASK FACT',one('fact'))]
