from types import SimpleNamespace

from desktop import core


def test_wake_feedback_precedes_hinted_recognition():
    events = []
    listener = core.Listener(lambda text: None, lambda text: None, lambda: True,
                             on_event=events.append)
    def transcribe(model, audio, **kwargs):
        if kwargs.get('prompt', 'hint') is None:
            return '대비스 테스트 명령'
        assert events == [
            {'kind': 'listening', 'on': True},
            {'kind': 'heard', 'text': '테스트 명령', 'final': False},
            {'beep': True},
        ]
        return '대비스 테스트 명령 수정'
    voice = SimpleNamespace(transcribe=transcribe,
                            after_wake=lambda text: text.removeprefix('대비스 '),
                            choose_command=lambda plain, hinted: hinted.removeprefix('대비스 '),
                            beep=lambda: events.append({'beep': True}))
    assert listener.recognize_wake(voice, object(), []) == '테스트 명령 수정'


def test_unaddressed_speech_produces_no_feedback():
    events = []
    listener = core.Listener(None, None, lambda: True, on_event=events.append)
    voice = SimpleNamespace(transcribe=lambda *a, **k: '일반 대화', after_wake=lambda text: None)
    assert listener.recognize_wake(voice, None, []) is None
    assert events == []


def test_final_text_is_visible_before_dispatch_and_listening_always_ends():
    events = []
    def command(text):
        assert events[-2:] == [{'kind': 'heard', 'text': '테스트 명령', 'final': True},
                               {'kind': 'listening', 'on': False}]
        events.append({'dispatched': text})
    listener = core.Listener(command, None, lambda: True, on_event=events.append)
    listener.finish_command(SimpleNamespace(usable=lambda text: True), '테스트 명령')
    assert events[-1] == {'kind': 'mode', 'mode': 'idle'}


def test_unusable_command_still_ends_listening():
    events = []
    listener = core.Listener(lambda text: (_ for _ in ()).throw(AssertionError()), None,
                             lambda: True, on_event=events.append)
    listener.finish_command(SimpleNamespace(usable=lambda text: False), '')
    assert events == [{'kind': 'listening', 'on': False}, {'kind': 'mode', 'mode': 'idle'}]


def test_listener_error_resets_listening():
    events = []
    def broken(text):
        raise RuntimeError('synthetic failure')
    listener = core.Listener(broken, None, lambda: True, on_event=events.append)
    import pytest
    with pytest.raises(RuntimeError):
        listener.finish_command(SimpleNamespace(usable=lambda text: True), '테스트 명령')
    assert events[-1] == {'kind': 'mode', 'mode': 'idle'}


def test_feedback_channel_delivers_only_ui_events_without_persisting_text(tmp_path):
    import json
    import threading
    from multiprocessing.connection import Listener
    from desktop import voice_feedback
    config = tmp_path / 'node.json'
    token = tmp_path / 'token'
    token.write_text('synthetic-test-credential', encoding='utf-8')
    config.write_text(json.dumps({'node': 'synthetic', 'token_file': str(token)}), encoding='utf-8')
    address, key = voice_feedback.endpoint(config)
    received = []
    done = threading.Event()
    with Listener(address, family='AF_PIPE', authkey=key) as server:
        def receive():
            with server.accept() as connection:
                received.append(json.loads(connection.recv_bytes()))
            done.set()
        threading.Thread(target=receive, daemon=True).start()
        sender = voice_feedback.Publisher(config)
        sender({'kind': 'voice_diagnostic', 'seconds': 1})
        sender({'kind': 'heard', 'text': 'synthetic command', 'final': False})
        assert done.wait(3)
        sender.close()
    assert received == [{'kind': 'heard', 'text': 'synthetic command', 'final': False}]
    assert sorted(p.name for p in tmp_path.iterdir()) == ['node.json', 'token']


def test_bare_wake_does_not_wait_for_a_second_transcription():
    events = []
    listener = core.Listener(None, None, lambda: True, on_event=events.append)
    def transcribe(*args, **kwargs):
        assert kwargs == {'prompt': None}
        return '대비스'
    voice = SimpleNamespace(transcribe=transcribe, after_wake=lambda text: '',
                            choose_command=lambda plain, hinted: '', beep=lambda: events.append({'beep': True}))
    assert listener.recognize_wake(voice, None, []) == ''
    assert events[0] == {'kind': 'listening', 'on': True}


def test_disabled_listener_never_dispatches_recognized_text():
    events = []
    listener = core.Listener(lambda text: (_ for _ in ()).throw(AssertionError()), None,
                             lambda: False, on_event=events.append)
    listener.finish_command(SimpleNamespace(usable=lambda text: True), '테스트 명령')
    assert events == [{'kind': 'listening', 'on': False}, {'kind': 'mode', 'mode': 'idle'}]


def test_existing_hud_renders_listening_and_partial_then_final_text():
    import json
    from pathlib import Path
    import subprocess
    page = Path('desktop/ui/index.html').read_text(encoding='utf-8')
    handler = page[page.index('window.daevis = {'):page.index('function setLink(')]
    script = '''
const assert = require('node:assert/strict');
const window = {}, state = {mode: 'idle'};
const mic = {classList: {toggle(name, on) { this[name] = on; }}};
const input = {value: ''};
const $ = id => id === 'mic' ? mic : input;
const setMode = mode => { state.mode = mode; };
const autosize = () => {};
''' + handler + '''
window.daevis.on({kind: 'listening', on: true});
assert.equal(state.mode, 'wake');
assert.equal(mic.classList.listening, true);
window.daevis.on({kind: 'heard', text: 'synthetic partial', final: false});
assert.equal(input.value, 'synthetic partial');
window.daevis.on({kind: 'heard', text: '<synthetic final>', final: true});
assert.equal(input.value, '<synthetic final>');
window.daevis.on({kind: 'listening', on: false});
assert.equal(mic.classList.listening, false);
assert.equal(state.mode, 'idle');
'''
    subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)


def test_publisher_worker_stops_when_listener_is_retried(tmp_path):
    import json
    from desktop import voice_feedback
    token = tmp_path / 'token'
    token.write_text('synthetic-test-credential', encoding='utf-8')
    config = tmp_path / 'node.json'
    config.write_text(json.dumps({'token_file': str(token)}), encoding='utf-8')
    sender = voice_feedback.Publisher(config)
    sender.close()
    sender.worker.join(timeout=2)
    assert not sender.worker.is_alive()


def test_real_wake_parser_still_gates_the_reused_feedback():
    voice = core.load_script('voice-pc.py', 'test_feedback_voice')
    original_beep = voice.beep
    try:
        for plain, expected in [('대비스 테스트 명령', '테스트 명령'), ('일반 대화', None), ('대비스', '')]:
            events = []
            listener = core.Listener(None, None, lambda: True, on_event=events.append)
            voice.transcribe = lambda *args, **kwargs: plain
            voice.beep = lambda: events.append({'beep': True})
            assert listener.recognize_wake(voice, None, []) == expected
            assert sum(event.get('beep', False) for event in events) == (expected is not None)
    finally:
        voice.beep = original_beep


def test_closing_publisher_flushes_queued_listening_reset(tmp_path, monkeypatch):
    import json
    import threading
    from desktop import voice_feedback
    token = tmp_path / 'token'
    token.write_text('synthetic-test-credential', encoding='utf-8')
    config = tmp_path / 'node.json'
    config.write_text(json.dumps({'token_file': str(token)}), encoding='utf-8')
    entered, release = threading.Event(), threading.Event()
    delivered = []
    class Connection:
        def __enter__(self):
            entered.set()
            assert release.wait(2)
            return self
        def __exit__(self, *args):
            pass
        def send_bytes(self, value):
            delivered.append(json.loads(value))
    monkeypatch.setattr(voice_feedback, 'Client', lambda *a, **k: Connection())
    sender = voice_feedback.Publisher(config)
    sender({'kind': 'listening', 'on': True})
    assert entered.wait(2)
    sender({'kind': 'listening', 'on': False})
    sender.close()
    release.set()
    sender.worker.join(timeout=2)
    assert delivered == [{'kind': 'listening', 'on': True}, {'kind': 'listening', 'on': False}]
