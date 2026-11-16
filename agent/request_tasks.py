"""Chat-scoped request controls; cancellation stops future work, never undoes effects."""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import re
import json
import subprocess
import threading
import time
import urllib.request


class TaskCancelled(Exception):
    pass


def control_kind(text):
    normalized = re.sub(r'[\s?.!]', '', text)
    if normalized in {'작업취소', '요청취소', '아까요청취소해', '지금작업취소해', '지금요청취소해', '아까작업취소해'}:
        return 'cancel'
    if normalized in {'작업상태', '요청상태', '지금뭐하고있어', '지금뭐하는중이야', '진행상황'}:
        return 'status'
    return None


def check_cancelled(outbox):
    if outbox and (Path(outbox) / 'cancel.requested').exists():
        raise TaskCancelled('요청을 취소했습니다. 이미 실행된 전송이나 PC 동작은 되돌리지 않았어요.')


def cancel_remote_tasks(outbox, env):
    """Revoke known queued PC jobs after stopping their issuing worker tree."""
    if not outbox or not (Path(outbox) / 'cancel.requested').exists():
        return
    token = env.get('DAEVIS_AGENT_NODE_TOKEN')
    path = Path(outbox) / 'pc-jobs.jsonl'
    if not token or not path.exists():
        return
    from .pc_control import BASE
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    for identity in list(dict.fromkeys(path.read_text(encoding='utf-8').splitlines()))[-8:]:
        if not re.fullmatch(r'[a-f0-9]{32}', identity):
            continue
        request = urllib.request.Request(BASE + '/pc/cancel-task', method='POST',
            data=json.dumps({'node': 'agent-main', 'id': identity}).encode(),
            headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        try:
            with opener.open(request, timeout=3) as response:
                response.read(4096)
        except (OSError, ValueError):
            pass  # A disconnected or already executing PC is never labelled undone.


def communicate(process, value, timeout, outbox):
    """Keep draining both pipes while checking the request cancellation marker."""
    deadline = time.monotonic() + timeout
    first = True
    while True:
        check_cancelled(outbox)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        try:
            return process.communicate(value if first else None, timeout=min(.25, remaining))
        except subprocess.TimeoutExpired:
            first = False


@dataclass
class Task:
    outbox: Path
    started: float
    state: str = 'running'


class TaskManager:
    def __init__(self):
        self.tasks = {}
        self.lock = threading.RLock()

    @contextmanager
    def track(self, scope, outbox):
        task = Task(Path(outbox), time.monotonic())
        with self.lock:
            self.tasks[scope] = task
            if len(self.tasks) > 200:
                done = [key for key, value in self.tasks.items() if value.state != 'running']
                for key in done[:100]:
                    self.tasks.pop(key, None)
        try:
            yield task
        except TaskCancelled:
            task.state = 'cancelled'
            raise
        except BaseException:
            task.state = 'failed'
            raise
        finally:
            if task.state == 'running':
                task.state = 'cancelled' if (task.outbox / 'cancel.requested').exists() else 'completed'

    def command(self, scope, text):
        kind = control_kind(text)
        cancel = kind == 'cancel'
        if kind is None:
            return None
        with self.lock:
            task = self.tasks.get(scope)
            if not task or cancel and task.state != 'running':
                return '현재 실행 중인 요청이 없어요.'
            if cancel:
                task.outbox.mkdir(parents=True, exist_ok=True)
                (task.outbox / 'cancel.requested').touch()
                return '취소 요청을 접수했어요. 이후 작업을 중단합니다. 이미 실행된 전송이나 PC 동작은 되돌리지 않아요.'
            labels = {'running': '실행 중', 'completed': '완료', 'cancelled': '취소', 'failed': '실패'}
            detail = ''
            if task.state == 'running':
                from .progress import read_steps, render
                detail = ' · ' + render(read_steps(task.outbox))
            return f'최근 요청: {labels[task.state]} · {int(time.monotonic() - task.started)}초 경과{detail}'


def manager(gateway):
    if not hasattr(gateway, 'request_tasks'):
        gateway.request_tasks = TaskManager()
    return gateway.request_tasks


def tracked_turn(gateway, scope, text, approve, outbox):
    with manager(gateway).track(scope, outbox):
        check_cancelled(outbox)
        result = gateway.turn(scope, text, approve)
        check_cancelled(outbox)
        return result
