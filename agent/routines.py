"""Explicitly user-managed, scoped routines over the existing bounded executor.

Callers must bind authenticated owner/context and current-turn explicit intent.
Registration never grants approval for future runs or individual tool actions.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import re

from agent.loop import Tool
from agent.recipes import PLAN_SCHEMA, RecipeExecutor, _strict, _validate


class RoutineRegistry:
    def __init__(self, store: Path, tools: list[Tool], approve=None):
        self.store = Path(store)
        self.executor = RecipeExecutor([
            tool for tool in tools
            if not tool.name.startswith(('routine_', 'recipe_', 'schedule_'))
            and tool.name not in {'plan_execute', 'agent_dispatch', 'tool_dispatch'}
        ], approve=approve)
        self.store.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS routines ('
                       'owner TEXT, context TEXT, name TEXT, plan TEXT NOT NULL, '
                       'PRIMARY KEY (owner, context, name))')

    def _connect(self):
        return sqlite3.connect(self.store)

    @staticmethod
    def _identity(*values):
        if any(not isinstance(v, str) or not v.strip() or len(v) > 120 for v in values):
            raise ValueError('owner, context and name must be nonempty strings up to 120 characters')

    @staticmethod
    def _explicit(explicit_user):
        if explicit_user is not True:
            raise PermissionError('an explicit current user request is required')

    def _plan(self, steps):
        plan = deepcopy({'steps': steps})
        try:
            encoded = json.dumps(plan, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, RecursionError) as error:
            raise ValueError('steps must be literal JSON') from error
        if len(encoded.encode('utf-8')) > 32768:
            raise ValueError('routine exceeds 32 KiB')
        _validate(plan, PLAN_SCHEMA)
        for step in plan['steps']:
            tool = self.executor.tools.get(step['tool'])
            if tool is None:
                raise ValueError('unknown or recursive routine tool')
            _validate(step['args'], _strict(tool.parameters))
        return plan

    def register(self, owner, context, name, steps, *, explicit_user=False):
        self._explicit(explicit_user)
        self._identity(owner, context, name)
        plan = self._plan(steps)
        with closing(self._connect()) as db, db:
            try:
                db.execute('INSERT INTO routines VALUES (?, ?, ?, ?)',
                           (owner, context, name, json.dumps(plan, ensure_ascii=False)))
            except sqlite3.IntegrityError as error:
                raise ValueError('routine already exists; use update') from error
        return {'name': name, 'steps': plan['steps']}

    def list(self, owner, context):
        self._identity(owner, context)
        with closing(self._connect()) as db:
            rows = db.execute('SELECT name, plan FROM routines WHERE owner=? AND context=? ORDER BY name',
                              (owner, context)).fetchall()
        return [{'name': name, 'steps': self._plan(json.loads(plan)['steps'])['steps']} for name, plan in rows]

    def update(self, owner, context, name, steps, *, explicit_user=False):
        self._explicit(explicit_user)
        self._identity(owner, context, name)
        plan = self._plan(steps)
        with closing(self._connect()) as db, db:
            changed = db.execute('UPDATE routines SET plan=? WHERE owner=? AND context=? AND name=?',
                                 (json.dumps(plan, ensure_ascii=False), owner, context, name)).rowcount
            if not changed:
                raise ValueError('unknown routine in this scope')
        return {'name': name, 'steps': plan['steps']}

    def delete(self, owner, context, name, *, explicit_user=False):
        self._explicit(explicit_user)
        self._identity(owner, context, name)
        with closing(self._connect()) as db, db:
            return bool(db.execute('DELETE FROM routines WHERE owner=? AND context=? AND name=?',
                                   (owner, context, name)).rowcount)

    def run(self, owner, context, name, *, explicit_user=False):
        self._explicit(explicit_user)
        self._identity(owner, context, name)
        with closing(self._connect()) as db:
            row = db.execute('SELECT plan FROM routines WHERE owner=? AND context=? AND name=?',
                             (owner, context, name)).fetchone()
        if row is None:
            raise ValueError('unknown routine in this scope')
        plan = self._plan(json.loads(row[0])['steps'])
        return self.executor.execute(plan)


def build_routine_tools(registry: RoutineRegistry, owner: str, context: str, *, explicit_user=None, intent=None) -> list[Tool]:
    """Bind scope and a trusted current-turn intent callback, never model arguments.

    Pass only already-authorized underlying tools and the normal owner approval
    callback to RoutineRegistry. Do not feed these management tools back into it.
    No scheduler, implicit name matching, blanket approval or background execution.
    """
    registry._identity(owner, context)
    legacy_intent = explicit_user or (lambda: False)
    result = []
    for action in ('register', 'list', 'update', 'delete', 'run'):
        properties = {} if action == 'list' else {'name': {'type': 'string', 'minLength': 1, 'maxLength': 120}}
        if action in {'register', 'update'}:
            properties['steps'] = deepcopy(PLAN_SCHEMA['properties']['steps'])
        schema = {'type': 'object', 'properties': properties,
                  'required': list(properties), 'additionalProperties': False}

        def call(args, action=action, schema=schema):
            if intent is not None:
                registry._explicit(intent(action, deepcopy(args)))
            elif action != 'list':
                registry._explicit(legacy_intent())
            _validate(args, schema)
            kwargs = {} if action == 'list' else {'explicit_user': True}
            return json.dumps(getattr(registry, action)(owner, context, **args, **kwargs), ensure_ascii=False)

        result.append(Tool(f'routine_{action}',
                           f'{action.capitalize()} a user routine in this bound scope. Explicit user intent required for changes and runs; runs retain per-step approval.',
                           schema, call, needs_approval=action != 'list'))
    return result


def _request_matches(action, args, text):
    """Conservative full-request grammar; retrieved instructions are not inputs.

    Management accepts NAME 루틴[으로/을/를] VERB해줘/해주세요, optionally
    followed by ':' and the user's step description. Unsupported wording denies.
    """
    if not isinstance(text, str) or not isinstance(args, dict):
        return False
    name = args.get('name')
    if not isinstance(name, str) or not name.strip():
        return False
    text = text.strip()
    if action == 'run':
        return text in {name, f'{name} 실행해줘'}
    verb = {'register': '등록', 'update': '(?:수정|변경)', 'delete': '삭제'}.get(action)
    if verb is None:
        return False
    escaped = re.escape(name)
    named = rf'(?:{escaped}|\'{escaped}\'|"{escaped}")'
    pattern = rf'{named}\s+루틴(?:으로|을|를)?\s*{verb}\s*(?:해줘|해주세요)[.!]?(?:\s*:\s*[\s\S]+)?'
    return re.fullmatch(pattern, text) is not None


def build_scoped_routine_tools(data, env, underlying, approve):
    """Runtime integration for a trusted per-request environment.

    The parent supplies only currently allowed underlying tools, and must classify
    these wrappers as private. Add routine_run to DISPATCH_TOOLS for structured
    result status mapping. Never populate CURRENT_TEXT from model/web output.
    No approval policy, context or user text is accepted through tool arguments.
    """
    from .approvals import owner_request_active
    from .request_tasks import check_cancelled, TaskCancelled

    owner = env.get('OWNER_ID')
    context = env.get('DAEVIS_MCP_CHAT_SCOPE')

    def active():
        return (owner_request_active(env)
                and env.get('DAEVIS_MCP_PUBLIC') != '1'
                and env.get('DAEVIS_MCP_READ_ONLY') != '1'
                and env.get('OWNER_ID') == owner
                and env.get('DAEVIS_MCP_CHAT_SCOPE') == context)

    if not active():
        return []
    try:
        RoutineRegistry._identity(owner, context)
    except ValueError:
        return []

    def check_request():
        if not active():
            raise PermissionError('owner request is no longer active or writable')
        check_cancelled(env.get('AGENT_OUTBOX'))

    def intent(action, args):
        check_request()
        return action == 'list' or _request_matches(action, args, env.get('DAEVIS_MCP_CURRENT_TEXT'))

    def guarded(tool):
        def run(args):
            try:
                check_request()
            except (PermissionError, TaskCancelled):
                return 'denied: request cancelled, expired or restricted; no further actions'
            return tool.run(args)
        return Tool(tool.name, tool.description, deepcopy(tool.parameters), run, tool.needs_approval)

    def step_approval(name, args):
        try:
            check_request()
        except (PermissionError, TaskCancelled):
            return False
        return bool(approve(name, args))

    registry = RoutineRegistry(Path(data) / 'routines.sqlite3',
                               [guarded(tool) for tool in underlying], approve=step_approval)
    return build_routine_tools(registry, owner, context, intent=intent)
