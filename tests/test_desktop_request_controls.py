import threading
from types import SimpleNamespace
from desktop.core import Controller


def test_client_control_grammar_matches_server():
    from agent.request_tasks import control_kind
    from desktop.relay import is_request_control
    for phrase in ['아까 요청 취소해', '지금 뭐 하고 있어?', '작업 취소', '요청 상태', '진행 상황',
                   '카톡 취소 버튼 설명해줘', '다른 PC 작업 취소해', '페이지에 작업 취소라고 쓰여 있어']:
        assert is_request_control(phrase) == (control_kind(phrase) is not None)


def test_cancel_can_be_sent_while_another_request_is_busy():
    posted = threading.Event()
    class Relay:
        def submit(self, text, via):
            posted.set()
            return 'control'
        def follow(self, job, update):
            return {'status': 'succeeded', 'result': {'text': 'cancel accepted'}}
    controller = Controller(Relay(), SimpleNamespace(speak=lambda *_: None),
                            {'speak_typed': False}, lambda _: None)
    controller.busy.acquire()
    worker = threading.Thread(target=controller.request, args=('아까 요청 취소해', 'typed'), daemon=True)
    try:
        worker.start()
        assert posted.wait(.5), 'cancellation was queued behind the request it must stop'
    finally:
        controller.busy.release()
        worker.join(2)


def test_voice_dispatch_returns_while_server_is_busy():
    entered, release = threading.Event(), threading.Event()
    controller = Controller(None, None, {}, lambda _: None)
    def request(text, via):
        entered.set()
        release.wait(2)
    controller.request = request
    try:
        worker = controller.voice_request('find files')
        assert entered.wait(.5)
        assert worker.is_alive()
    finally:
        release.set()
        if 'worker' in locals():
            worker.join(2)


def test_speaking_temporarily_mutes_listener():
    controller = Controller(None, None, {'voice': 'test', 'rate': 0}, lambda _: None)
    seen = []
    controller.speaker = SimpleNamespace(speak=lambda *_: seen.append(controller.speaking.is_set()))
    controller.say('test')
    assert seen == [True]
    assert not controller.speaking.is_set()
