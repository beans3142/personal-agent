import asyncio
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.pc_control import PCRegistry, pc_handler
from agent.request_tasks import TaskCancelled
from agent.voice_relay import handle_voice_job


@pytest.fixture
def relay(tmp_path):
    r = PCRegistry(tmp_path / 'relay.db', clock=lambda: 1000)
    pc = r.redeem(r.invite('desktop'))
    token = r.enroll_agent()
    r.ensure_voice()
    return r, pc, token


def voice(r, pc, text='find files'):
    r.request(pc['node'], pc['token'], 'voice', 'voice_command', {'text': text}, 'v1', 300)
    return r.voice_jobs()[0]


def test_cancel_between_forward_check_and_insert_is_atomic(relay, monkeypatch):
    r, pc, token = relay
    job = voice(r, pc)
    enqueue = r.enqueue
    def raced_enqueue(*args, **kwargs):
        r.voice_task_control(pc['node'], '작업 취소')
        return enqueue(*args, **kwargs)
    monkeypatch.setattr(r, 'enqueue', raced_enqueue)
    with pytest.raises(TaskCancelled):
        r.forward_to_agent(job['payload']['text'], 'voice-' + job['id'])
    assert r.poll('agent-main', token) is None


def test_forward_then_cancel_never_dispatches_pending(relay):
    r, pc, token = relay
    job = voice(r, pc)
    forward = r.forward_to_agent(job['payload']['text'], 'voice-' + job['id'])
    r.voice_task_control(pc['node'], '작업 취소')
    assert r.job_result(forward['id'])['status'] == 'cancelled'
    assert r.poll('agent-main', token) is None


@pytest.mark.parametrize('phase', ['before_rule', 'boot', 'forward'])
def test_relay_cancelled_pending_work_never_runs(relay, monkeypatch, phase):
    r, pc, token = relay
    job = voice(r, pc, '노트북 꺼줘' if phase == 'before_rule' else 'find files')
    dm = SimpleNamespace(send=AsyncMock())
    bot = SimpleNamespace(pc_registry=r, owner_id=1,
        fetch_user=AsyncMock(return_value=SimpleNamespace(create_dm=AsyncMock(return_value=dm))),
        handle_pc=AsyncMock(), handle_phone=AsyncMock(), handle=AsyncMock())
    def cancel():
        r.voice_task_control(pc['node'], '작업 취소')
        return 'started'
    bot.control = SimpleNamespace(start=cancel)
    if phase == 'before_rule':
        cancel()
    if phase == 'forward':
        monkeypatch.setattr(r, 'agent_online', lambda: True)
        forward = r.forward_to_agent
        def raced_forward(*args):
            cancel()
            return forward(*args)
        monkeypatch.setattr(r, 'forward_to_agent', raced_forward)
    asyncio.run(handle_voice_job(bot, job, sleep=AsyncMock()))
    bot.handle_pc.assert_not_awaited()
    assert r.poll('agent-main', token) is None
    result = r.job_result(job['id'])
    assert result['status'] == 'failed'
    assert '취소' in result['result']['reply']


def pc_task(r, pc, token):
    return r.request('agent-main', token, pc['node'], 'pc_task',
                     {'op': 'open', 'args': {'path': 'test.txt'}}, 'child', 300)


def test_cancel_pc_task_only_cancels_queued_and_is_idempotent(relay):
    r, pc, token = relay
    job = pc_task(r, pc, token)
    assert r.cancel_pc_task(token, job['id'])['status'] == 'cancelled'
    assert r.cancel_pc_task(token, job['id'])['status'] == 'cancelled'
    assert r.task_poll(pc['node'], pc['token'], wait=0) is None


def test_cancel_dispatched_pc_task_is_too_late_without_mutation(relay):
    r, pc, token = relay
    job = pc_task(r, pc, token)
    assert r.task_poll(pc['node'], pc['token'], wait=0)['id'] == job['id']
    assert r.cancel_pc_task(token, job['id'])['status'] in {'too_late', 'uncertain'}
    assert r.job_result(job['id'])['status'] == 'dispatched'
    r.ack(pc['node'], pc['token'], job['id'], 'succeeded', {'ok': True})
    assert r.cancel_pc_task(token, job['id'])['status'] in {'too_late', 'succeeded'}
    assert r.job_result(job['id'])['status'] == 'succeeded'


def test_cancel_pc_task_rejects_wrong_token_action_and_issuer(relay):
    r, pc, token = relay
    owned = pc_task(r, pc, token)
    with pytest.raises(PermissionError):
        r.cancel_pc_task(pc['token'], owned['id'])
    non_task = r.enqueue(pc['node'], 'pc_shutdown', {}, 'shutdown')
    owner_task = r.enqueue(pc['node'], 'pc_task', {'op': 'windows', 'args': {}}, 'owner')
    for job in (non_task, owner_task):
        with pytest.raises((ValueError, PermissionError)):
            r.cancel_pc_task(token, job['id'])
        assert r.job_result(job['id'])['status'] == 'queued'
    with pytest.raises((ValueError, PermissionError)):
        r.cancel_pc_task(token, 'f' * 32)


def test_cancel_pc_task_http_route_authenticates_main_only(relay, tmp_path):
    r, pc, token = relay
    job = pc_task(r, pc, token)
    server = ThreadingHTTPServer(('127.0.0.1', 0), pc_handler(r, tmp_path))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    def post(node, bearer, extra=None):
        request = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/pc/cancel-task',
            data=json.dumps({'node': node, 'id': job['id'], **(extra or {})}).encode(),
            headers={'Authorization': 'Bearer ' + bearer})
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)
    try:
        assert post(pc['node'], pc['token'])[0] == 401
        assert post('agent-main', pc['token'])[0] == 401
        assert post('agent-main', token, {'extra': True})[0] == 400
        assert r.job_result(job['id'])['status'] == 'queued'
        code, result = post('agent-main', token)
        assert code == 200 and result['status'] == 'cancelled'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
