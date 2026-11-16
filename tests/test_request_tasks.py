import asyncio
import sys
import threading
import time

import pytest

from agent import request_tasks as tasks


def test_only_same_chat_can_inspect_or_cancel(tmp_path):
    manager = tasks.TaskManager()
    with manager.track('dm:one', tmp_path / 'one'):
        assert '실행 중' in manager.command('dm:one', '지금 뭐 하고 있어?')
        assert '없어요' in manager.command('dm:two', '아까 요청 취소해')
        assert not (tmp_path / 'one' / 'cancel.requested').exists()
        assert '취소 요청' in manager.command('dm:one', '아까 요청 취소해')
        with pytest.raises(tasks.TaskCancelled):
            tasks.check_cancelled(tmp_path / 'one')
    assert '취소' in manager.command('dm:one', '작업 상태')


def test_non_control_text_never_cancels(tmp_path):
    manager = tasks.TaskManager()
    with manager.track('dm', tmp_path):
        assert manager.command('dm', '취소 버튼이 뭔지 설명해') is None
        assert not (tmp_path / 'cancel.requested').exists()


def test_cancel_kills_worker_before_timeout(tmp_path):
    from agent.hermes_runner import run_process
    timer = threading.Timer(.25, lambda: (tmp_path / 'cancel.requested').touch())
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(tasks.TaskCancelled):
            run_process([sys.executable, '-c', 'import time;time.sleep(20)'], input='', timeout=10,
                        env={**__import__('os').environ, 'AGENT_OUTBOX': str(tmp_path)}, text=True,
                        start_new_session=True)
    finally:
        timer.join()
    assert time.monotonic() - started < 3


def test_finished_task_is_not_cancellable(tmp_path):
    manager = tasks.TaskManager()
    with manager.track('dm', tmp_path):
        pass
    assert '완료' in manager.command('dm', '지금 뭐 하고 있어?')
    assert '없어요' in manager.command('dm', '작업 취소')


def test_gateway_control_does_not_wait_for_busy_turn(tmp_path):
    from agent.gateway import Gateway
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    manager = tasks.TaskManager()
    bot = SimpleNamespace(owner_id=1, request_tasks=manager, send_long=AsyncMock())
    msg = SimpleNamespace(author=SimpleNamespace(id=1, bot=False), content='아까 요청 취소해',
                          guild=None, channel=SimpleNamespace(id=7))
    with manager.track('7', tmp_path):
        asyncio.run(Gateway.on_message(bot, msg))
        assert (tmp_path / 'cancel.requested').exists()
        assert '취소 요청' in bot.send_long.await_args.args[1]


def test_cancelled_mcp_request_does_not_call_tool(tmp_path, monkeypatch):
    from agent.mcp_server import ToolBridge
    from agent.loop import Tool
    called = []
    monkeypatch.setenv('AGENT_OUTBOX', str(tmp_path))
    (tmp_path / 'cancel.requested').touch()
    bridge = ToolBridge([Tool('web_search', '', {'type': 'object'}, lambda args: called.append(args) or 'ok')], {'web_search'})
    result = bridge.call('web_search', {})
    assert result.isError
    assert not called


def test_cancel_during_approval_stops_tool(tmp_path, monkeypatch):
    from agent.mcp_server import ToolBridge
    from agent.loop import Tool
    called = []
    monkeypatch.setenv('AGENT_OUTBOX', str(tmp_path))
    def approve(*_):
        (tmp_path / 'cancel.requested').touch()
        return True
    bridge = ToolBridge([Tool('write', '', {'type': 'object'}, lambda a: called.append(a) or 'ok')], {'write'}, approve)
    assert bridge.call('write', {}).isError
    assert not called


def test_relay_cancellation_is_scoped_and_reaches_progress(tmp_path):
    from agent.pc_control import PCRegistry
    registry = PCRegistry(tmp_path / 'relay.db', clock=lambda: 1000)
    registry.ensure_voice()
    pc = registry.redeem(registry.invite('desktop'))
    other = registry.redeem(registry.invite('laptop'))
    agent = registry.enroll_agent()
    original = registry.request(pc['node'], pc['token'], 'voice', 'voice_command', {'text': 'find files'}, 'v1', 300)
    registry.voice_jobs()
    forward = registry.forward_to_agent('find files', 'voice-' + original['id'])
    registry.poll('agent-main', agent)
    assert '없어요' in registry.voice_task_control(other['node'], '작업 취소')
    assert '취소 요청' in registry.voice_task_control(pc['node'], '작업 취소')
    assert registry.agent_progress(agent, forward['id'], {'step': 'search'})['cancel_requested'] is True


def test_runner_exposes_only_same_topic_file_reference(tmp_path):
    import json
    import os
    from agent.task_context import TaskContext
    from agent.hermes_runner import HermesRunner
    TaskContext(tmp_path).remember_results(owner='one', chat='dm', topic='topic-one',
        source='pc_find_files', target='pc-aaaaaaaaaaaaaaaa', results=[{'path': 'C:\\docs\\one.pptx'}, {'path': 'C:\\docs\\two.pptx'}])
    seen = []
    def execute(argv, **kwargs):
        seen.append(kwargs)
        return __import__('subprocess').CompletedProcess(argv, 0, '{"type":"result","completed":true,"text":"ok"}', '')
    runner = HermesRunner('python', 'worker', data=tmp_path, env={'OWNER_ID': 'one'}, run=execute)
    runner.run('두 번째 거 보내줘', '', [], chat_scope='dm', topic_id='topic-one')
    assert 'C:\\\\docs\\\\two.pptx' in json.loads(seen[0]['input'])['text']
    assert seen[0]['env']['DAEVIS_MCP_TOPIC_ID'] == 'topic-one'
    runner.run('두 번째 거 보내줘', '', [], chat_scope='dm', topic_id='other-topic')
    assert 'one.pptx' not in json.loads(seen[1]['input'])['text']


def test_cancel_stops_worker_descendants(tmp_path):
    import os
    psutil = pytest.importorskip('psutil')
    from agent.hermes_runner import run_process
    pidfile = tmp_path / 'child.pid'
    code = "import subprocess,sys,time,pathlib;p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']);pathlib.Path(sys.argv[1]).write_text(str(p.pid));time.sleep(30)"
    def cancel():
        for _ in range(100):
            if pidfile.exists():
                (tmp_path / 'cancel.requested').touch()
                return
            time.sleep(.02)
    thread = threading.Thread(target=cancel)
    thread.start()
    try:
        with pytest.raises(tasks.TaskCancelled):
            run_process([sys.executable, '-c', code, str(pidfile)], input='', timeout=10,
                        env={**os.environ, 'AGENT_OUTBOX': str(tmp_path)}, text=True, start_new_session=True)
    finally:
        thread.join()
    child = int(pidfile.read_text())
    assert not psutil.pid_exists(child) or psutil.Process(child).status() == psutil.STATUS_ZOMBIE


def test_voice_cancel_is_received_while_waiting_for_lock(tmp_path, monkeypatch):
    from agent import voice_agent
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    monkeypatch.setattr(voice_agent, 'REPORT_SECONDS', .01)
    async def scenario():
        lock = asyncio.Lock()
        await lock.acquire()
        observed = asyncio.Event()
        def report(state):
            observed_loop.call_soon_threadsafe(observed.set)
            return {'cancel_requested': True, 'answers': []}
        calls = []
        bot = SimpleNamespace(turn_lock=lock, owner_dm=AsyncMock(return_value=SimpleNamespace(id=123)),
            turn=lambda *a: calls.append(a) or 'should not run', approver=lambda *_: None,
            watch_approvals=AsyncMock(), send_long=AsyncMock(), send_outbox=AsyncMock())
        observed_loop = asyncio.get_running_loop()
        request = asyncio.create_task(voice_agent.voice_turn(bot, 'find files', report=report))
        await asyncio.wait_for(observed.wait(), 2)
        lock.release()
        result = await asyncio.wait_for(request, 2)
        assert not calls
        assert '취소' in result['text']
    asyncio.run(scenario())


def test_content_search_op_passes_actual_relay_validation(tmp_path):
    from agent.pc_control import PCRegistry
    registry = PCRegistry(tmp_path / 'real-validation.db', clock=lambda: 1000)
    pc = registry.redeem(registry.invite('desktop'))
    token = registry.enroll_agent()
    registry.ensure_pc_tasks()
    result = registry.request('agent-main', token, pc['node'], 'pc_task', {'op': 'find_content', 'args': {'query': 'needle'}}, 'content-qa', 60)
    assert result['status'] == 'queued'


def test_new_work_has_specific_progress_labels():
    from agent.progress import render
    assert '문서 내용' in render([{'tool': 'pc_find_content'}])
    assert '반복 작업' in render([{'tool': 'routine_run'}])
