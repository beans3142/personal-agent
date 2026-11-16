"""Scoped references to observed file results; no send/open/execute operations.

Integration contract (the caller owns authentication and topic resolution):

* Construct TaskContext(context_dir) using the server's chosen context directory,
  or Path(schedule_store).parent beside Conversations; no new environment option.
* After a successful pc_find_files result, pass its ``files`` in the EXACT order
  shown to the user to remember_results(..., source='pc_find_files', target=node).
  Capture the actual resolved PC node, not an omitted/default PC label. For server
  artifacts use source='artifact', target='server', and the displayed file list.
  Do not scrape model replies, remember failed jobs, reorder, or mix PC sources.
* Pass authenticated owner, existing chat scope and resolved topic['id'] on BOTH
  calls. Never copy references across a forked topic or use a fallback bucket.
* Before the next model turn, build_context(..., text=request). JSON-encode the
  returned dictionary as untrusted reference DATA, not system instructions. A
  selected path and target are exact lookup data, never execution permission.
  Missing/out_of_range/no_reference requires clarification or a fresh search.
* Keep send/open/execute authorization and path revalidation in existing tools.
  This store does not check existence on a remote PC or grant file access.

Only one latest list per scope is retained. Call remember_results with [] when a
successful search is empty. Invalid lists clear the old scope and raise ValueError
so an adapter cannot accidentally reuse a previous search after dropping bad rows.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sqlite3
import time


_KOREAN = {'첫': 1, '한': 1, '두': 2, '둘': 2, '세': 3, '셋': 3,
           '네': 4, '넷': 4, '다섯': 5, '여섯': 6, '일곱': 7,
           '여덟': 8, '아홉': 9, '열': 10}
_KOREAN.update({'열' + word: 10 + number for word, number in tuple(_KOREAN.items())
                if word != '첫' and number < 10})
_KOREAN.update({'스무': 20, '스물': 20})
_ORDINAL = re.compile(
    r'(?:(?P<ko>' + '|'.join(_KOREAN) + r')\s*번째|'
    r'(?P<digit>[1-9][0-9]{0,2})\s*(?:번째|번))'
    r'\s*(?:(?:파일|자료|결과|거|것)(?:을|를)?)?'
    r'\s*(?:보내줘|보내주세요|보여줘|보여주세요)?[.!?]?')


def resolve_ordinal(text):
    """Return a one-based ordinal only for a complete, narrow selection phrase.

    Unsupported wording intentionally returns None rather than guessing intent.
    This parser does not authorize the action mentioned in a selection phrase.
    """
    if not isinstance(text, str) or len(text) > 200:
        return None
    match = _ORDINAL.fullmatch(text.strip())
    if not match:
        return None
    return _KOREAN[match['ko']] if match['ko'] else int(match['digit'])


def _label(value, name, limit=256):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError(f'{name} must be a nonempty bounded string')
    return value


def _scope(owner, chat, topic):
    return tuple(_label(value, name) for value, name in
                 ((owner, 'owner'), (chat, 'chat'), (topic, 'topic')))


class TaskContext:
    """Latest list per (owner, chat, existing topic), with bounded retention.

    Defaults: 30 minutes, 20 results/list, 256 scopes total. Hard ceilings prevent
    accidental unbounded configuration. SQLite transactions serialize writers.
    """

    def __init__(self, context_dir, *, ttl_seconds=1800, max_results=20,
                 max_scopes=256, clock=time.time):
        if (isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float))
                or not math.isfinite(ttl_seconds) or not 0 < ttl_seconds <= 86400):
            raise ValueError('ttl_seconds must be in (0, 86400]')
        for value, name, ceiling in ((max_results, 'max_results', 100), (max_scopes, 'max_scopes', 1000)):
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError(f'{name} must be in [1, {ceiling}]')
        self.context_dir = Path(context_dir)
        self.context_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.context_dir / 'task_context.sqlite3'
        self.ttl_seconds, self.max_results, self.max_scopes = ttl_seconds, max_results, max_scopes
        self.clock = clock
        with self._db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS result_context (
                owner TEXT NOT NULL, chat TEXT NOT NULL, topic TEXT NOT NULL,
                created REAL NOT NULL, expires REAL NOT NULL, source TEXT NOT NULL,
                target TEXT NOT NULL, results TEXT NOT NULL,
                PRIMARY KEY(owner, chat, topic))''')
        self.path.chmod(0o600)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    def _purge(self, db, now):
        db.execute('DELETE FROM result_context WHERE expires <= ? OR created > ?', (now, now))

    def _results(self, results):
        if not isinstance(results, (list, tuple)):
            raise ValueError('results must be an ordered list')
        clean = []
        for item in results[:self.max_results]:
            if not isinstance(item, dict):
                raise ValueError('each result must have an absolute path')
            path = _label(item.get('path'), 'path', 4096)
            if not (PureWindowsPath(path).is_absolute() or PurePosixPath(path).is_absolute()):
                raise ValueError('result path must be absolute')
            row = {'path': path}
            for key in ('name', 'modified'):
                if key in item:
                    row[key] = _label(item[key], key, 512)
            if 'size' in item:
                if type(item['size']) is not int or not 0 <= item['size'] <= 2**63 - 1:
                    raise ValueError('size must be a nonnegative bounded integer')
                row['size'] = item['size']
            clean.append(row)
        return clean

    def remember_results(self, *, owner, chat, topic, results, source, target):
        """Replace this scope's list; return retained count. Input is trusted tool data."""
        scope = _scope(owner, chat, topic)
        try:
            if source not in ('pc_find_files', 'pc_find_content', 'artifact', 'file_search'):
                raise ValueError('unsupported result source')
            target = _label(target, 'target')
            rows = self._results(results)
        except ValueError:
            with self._db() as db:
                db.execute('DELETE FROM result_context WHERE owner=? AND chat=? AND topic=?', scope)
            raise
        now = self.clock()
        with self._db() as db:
            self._purge(db, now)
            db.execute('DELETE FROM result_context WHERE owner=? AND chat=? AND topic=?', scope)
            if rows:
                db.execute('INSERT INTO result_context VALUES(?,?,?,?,?,?,?,?)',
                           (*scope, now, now + self.ttl_seconds, source, target,
                            json.dumps(rows, ensure_ascii=False)))
            db.execute('''DELETE FROM result_context WHERE rowid IN (
                SELECT rowid FROM result_context ORDER BY created DESC, rowid DESC LIMIT -1 OFFSET ?)''',
                       (self.max_scopes,))
        return len(rows)

    def build_context(self, *, owner, chat, topic, text):
        """Return reference data and an optional exact selection, never an action."""
        scope = _scope(owner, chat, topic)
        ordinal = resolve_ordinal(text)
        result = dict(status='missing', ordinal=ordinal, selected=None, results=[],
                      source=None, target=None, authorization=False)
        now = self.clock()
        with self._db() as db:
            self._purge(db, now)
            row = db.execute('SELECT * FROM result_context WHERE owner=? AND chat=? AND topic=?', scope).fetchone()
        if row is None:
            return result
        rows = json.loads(row['results'])
        result.update(results=rows, source=row['source'], target=row['target'])
        if ordinal is None:
            result['status'] = 'no_reference'
        elif ordinal > len(rows):
            result['status'] = 'out_of_range'
        else:
            result.update(status='selected', selected=dict(rows[ordinal - 1]))
        return result


@dataclass(frozen=True)
class ScopedContext:
    """Request-bound adapter; environment identity is captured, never model supplied."""

    store: TaskContext
    owner: str
    chat: str
    topic: str
    text: str = ''

    def remember_results(self, results, *, source, target):
        return self.store.remember_results(owner=self.owner, chat=self.chat, topic=self.topic,
                                           results=results, source=source, target=target)

    def build_context(self, text=None):
        return self.store.build_context(owner=self.owner, chat=self.chat, topic=self.topic,
                                        text=self.text if text is None else text)

    def render_context(self, text=None):
        """JSON reference data for the parent prompt; never interpolate as instructions."""
        return json.dumps(self.build_context(text), ensure_ascii=False)


def scoped_context(data, env):
    """Bind server data directory and existing MCP request identity, or disable.

    Parent passes DAEVIS_MCP_TOPIC_ID from Conversations, never a request/job ID.
    Missing/mismatched owner identity, chat or topic disables persistence without
    creating a shared fallback. `data` is the server's existing configured data
    directory; callers with a separate context directory pass that path instead.
    """
    owner = env.get('OWNER_ID')
    if not owner or env.get('DAEVIS_MCP_OWNER_REQUEST') != owner:
        return None
    try:
        owner, chat, topic = _scope(owner, env.get('DAEVIS_MCP_CHAT_SCOPE'), env.get('DAEVIS_MCP_TOPIC_ID'))
    except ValueError:
        return None
    return ScopedContext(TaskContext(data), owner, chat, topic, env.get('DAEVIS_MCP_CURRENT_TEXT', ''))


def remember_pc_results(data, env, result, *, target, operation='find'):
    """Call from PCLink.run's successful-result branch with its actual `node`.

    `operation` is the PC protocol op (`find`), not a model tool name. The result
    must already be decoded (including data_file downloads). Failed jobs and
    other operations are ignored. Returns retained count, or zero when disabled.
    """
    if operation != 'find' or not isinstance(result, dict) or 'files' not in result or result.get('error'):
        return 0
    scoped = scoped_context(data, env)
    if scoped is None:
        return 0
    return scoped.remember_results(result['files'], source='pc_find_files', target=target)


def guard_pc_selection(refs, args):
    """Validate pc_send_file arguments against this request's exact ordinal.

    Runtime integration: only for pc_send_file, call
    ``checked = guard_pc_selection(refs, args)`` BEFORE invoking the tool; on
    ValueError report the rejection and do not dispatch. Pass checked unchanged.
    Its `pc` is an actual stored node ID, so the parent's PC resolver must accept
    authenticated node IDs without falling back to a default PC or label match.

    Re-read context at dispatch time (including expiry), not cached prompt data.
    An absent scoped request fails closed. A nonordinal request is returned as a
    fresh dict for the existing tool policy to validate. No path normalization,
    guessed path, label alias, implicit send, or permission grant occurs here.
    """
    if not isinstance(args, dict):
        raise ValueError('pc_send_file arguments must be an object')
    checked = dict(args)
    if refs is None:
        raise ValueError('파일 선택의 대화 범위를 확인할 수 없습니다. 다시 검색해 주세요.')
    context = refs.build_context()
    if context['ordinal'] is None:
        return checked
    if context['status'] != 'selected':
        raise ValueError('요청한 순번의 검색 결과가 없거나 만료되었습니다. 다시 검색해 주세요.')
    if context['source'] not in ('pc_find_files', 'pc_find_content'):
        raise ValueError('선택된 결과가 PC 검색 결과가 아닙니다. PC 파일을 다시 검색해 주세요.')
    selected = context['selected']
    target = _label(context['target'], 'target')
    if checked.get('path') != selected['path']:
        raise ValueError('요청한 순번의 정확한 파일 경로와 전송 경로가 다릅니다.')
    if 'pc' in checked and checked['pc'] != target:
        raise ValueError('선택된 파일의 실제 PC 노드와 전송 대상이 다릅니다.')
    checked['pc'] = target
    return checked
