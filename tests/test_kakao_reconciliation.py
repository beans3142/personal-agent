import json
import time
import pytest
from types import SimpleNamespace
from agent.kakao_watch import KakaoWatcher, KakaoSendBlocked


def test_stale_uncertainty_dedupes_payload_across_request_ids_and_other_sends(tmp_path):
    watch = KakaoWatcher(None, tmp_path / 'watch.json')
    watch.search_chat = lambda state: None
    watch.send_text = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('uncertain'))
    with pytest.raises(RuntimeError):
        watch.send_once('recipient', 'body', request_id='first')
    journal = tmp_path / 'kakao-direct-send.json'
    data = json.loads(journal.read_text())
    data['started_at'] = time.time() - 7200
    journal.write_text(json.dumps(data))
    sent = []
    watch.send_text = lambda *a, **kw: sent.append(1)
    watch.send_once('other', 'different', request_id='other')
    with pytest.raises(KakaoSendBlocked):
        watch.send_once('recipient', 'body', request_id='fresh')
    assert sent == [1]


@pytest.mark.parametrize('retry_id', ['first', 'fresh'])
def test_reconciles_pending_from_new_outgoing_without_resend(tmp_path, monkeypatch, retry_id):
    monkeypatch.setattr('agent.kakao_watch.time.sleep', lambda _: None)
    from test_kakao_watch import screen
    watch = KakaoWatcher(None, tmp_path / 'watch.json')
    clicked = []
    dumps = [screen(messages=[(False, 'old')])] * 3
    def dump():
        if dumps:
            return dumps.pop(0)
        raise OSError('temporary observation failure')
    observations = iter([
        {'snapshot': 's', 'nodes': [{'id': 1, 'resource': 'com.kakao.talk:id/message_edit_text'}]},
        {'snapshot': 's', 'nodes': [{'id': 2, 'description': 'Send'}]},
    ])
    watch.control = SimpleNamespace(device=SimpleNamespace(dump_hierarchy=dump), observe=lambda: next(observations),
        input=lambda *a, **kw: None, click=lambda *a: clicked.append(1))
    watch.search_chat = lambda state: state.update(members=5)
    with pytest.raises((RuntimeError, OSError)):
        watch.send_once('room', 'body', request_id='first')
    watch.control.device.dump_hierarchy = lambda: screen(messages=[(False, 'old'), (False, 'body')])
    watch.send_text = lambda *a, **kw: pytest.fail('must not resend')
    watch.send_once('room', 'body', request_id=retry_id)
    assert clicked == [1]
    assert json.loads((tmp_path / 'kakao-direct-send.json').read_text())['status'] == 'succeeded'

@pytest.mark.parametrize('messages,room', [
    ([(False, 'old')], 'room'),
    ([(False, 'old'), (True, 'body')], 'room'),
    ([(False, 'old'), (False, 'body')], 'other'),
    ([(False, 'body')], 'room'),
])
def test_reconciliation_needs_new_outgoing_in_exact_room(tmp_path, monkeypatch, messages, room):
    from test_kakao_watch import screen
    from agent.kakao_watch import message_evidence
    monkeypatch.setattr('agent.kakao_watch.time.sleep', lambda _: None)
    watch = KakaoWatcher(None, tmp_path / 'watch.json')
    proof = {'room': 'room', 'members': 5, 'before': message_evidence([{'incoming': False, 'text': 'old'}]),
             'text': message_evidence([{'incoming': False, 'text': 'body'}])[0]['text']}
    journal = tmp_path / 'kakao-direct-send.json'
    journal.write_text(json.dumps({'status': 'pending', 'started_at': time.time(), 'request_hash': 'old', 'evidence': proof}))
    reads = []
    watch.control = SimpleNamespace(device=SimpleNamespace(dump_hierarchy=lambda: reads.append(1) or screen(room=room, messages=messages)))
    watch.search_chat = lambda _: pytest.fail('must not navigate or send')
    with pytest.raises(KakaoSendBlocked):
        watch.send_once('room', 'body')
    assert len(reads) == 4
    assert json.loads(journal.read_text())['status'] == 'pending'


def test_tool_reports_uncertain_without_claiming_sent(tmp_path, monkeypatch):
    from agent.kakao_watch import build_kakao_send_tools
    monkeypatch.setattr(KakaoWatcher, 'send_once', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('send result is uncertain; do not retry automatically')))
    tool = build_kakao_send_tools(None, tmp_path)[0]
    assert tool.run({'recipient': 'recipient', 'text': 'body'}) == 'KAKAO_UNCERTAIN'
