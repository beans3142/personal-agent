"""No phone access: exercise lock ownership and cancellation aftermath only."""
import json
import os
import time

import pytest

from agent.kakao_watch import KakaoWatcher, KakaoSendBlocked


def watcher(tmp_path):
    watch = KakaoWatcher(None, tmp_path / 'watch.json')
    watch.search_chat = lambda _: None
    watch.send_text = lambda *a, **kw: None
    return watch


def test_new_lock_records_owner_and_creation_time(tmp_path):
    watch = watcher(tmp_path)
    lock = tmp_path / 'kakao-direct-send.lock'
    metadata = []
    watch.send_text = lambda *a, **kw: metadata.append(json.loads(lock.read_text()))
    watch.send_once('recipient', 'body')
    assert metadata[0]['pid'] == os.getpid()
    assert abs(metadata[0]['created'] - time.time()) < 10
    assert metadata[0]['token']
    assert not lock.exists()


def test_dead_owner_recovery_preserves_recent_pending_without_send(tmp_path):
    watch = watcher(tmp_path)
    lock = tmp_path / 'kakao-direct-send.lock'
    lock.write_text(json.dumps({'pid': 987654321, 'created': time.time() - 100, 'token': 'old'}))
    journal = tmp_path / 'kakao-direct-send.json'
    pending = {'status': 'pending', 'started_at': time.time(), 'request_hash': 'old'}
    journal.write_text(json.dumps(pending))
    with pytest.raises(KakaoSendBlocked, match='previous direct send uncertain'):
        watch.send_once('recipient', 'body')
    assert not lock.exists()
    assert json.loads(journal.read_text()) == pending


def test_active_owner_lock_is_never_reclaimed_even_when_old(tmp_path):
    watch = watcher(tmp_path)
    lock = tmp_path / 'kakao-direct-send.lock'
    original = json.dumps({'pid': os.getpid(), 'created': 1, 'token': 'live'})
    lock.write_text(original)
    with pytest.raises(KakaoSendBlocked):
        watch.send_once('recipient', 'body')
    assert lock.read_text() == original


def test_legacy_lock_requires_manual_review_with_clear_reason(tmp_path):
    watch = watcher(tmp_path)
    lock = tmp_path / 'kakao-direct-send.lock'
    lock.write_text('')
    with pytest.raises(KakaoSendBlocked, match='owner PID.*manual'):
        watch.send_once('recipient', 'body')
    assert lock.exists()


def test_cleanup_never_unlinks_a_replacement_lock(tmp_path):
    watch = watcher(tmp_path)
    lock = tmp_path / 'kakao-direct-send.lock'
    replacement = json.dumps({'pid': os.getpid(), 'created': time.time(), 'token': 'new-owner'})
    watch.send_text = lambda *a, **kw: lock.write_text(replacement)
    watch.send_once('recipient', 'body')
    assert lock.read_text() == replacement


def test_recovery_rechecks_lock_after_dead_probe(tmp_path, monkeypatch):
    watch = watcher(tmp_path)
    lock = tmp_path / 'kakao-direct-send.lock'
    lock.write_text(json.dumps({'pid': 987654321, 'created': 1, 'token': 'old'}))
    replacement = json.dumps({'pid': os.getpid(), 'created': time.time(), 'token': 'replacement'})
    probes = []
    def probe(pid):
        probes.append(pid)
        lock.write_text(replacement)
        return False
    monkeypatch.setattr('agent.kakao_watch._direct_owner_alive', probe, raising=False)
    with pytest.raises(KakaoSendBlocked):
        watch.send_once('recipient', 'body')
    assert probes == [987654321]
    assert lock.read_text() == replacement


def test_recovered_dead_owner_does_not_forget_uncertain_payload(tmp_path):
    watch = watcher(tmp_path)
    def uncertain(*a, **kw):
        raise RuntimeError('uncertain')
    watch.send_text = uncertain
    with pytest.raises(RuntimeError):
        watch.send_once('recipient', 'body', request_id='old')
    journal = tmp_path / 'kakao-direct-send.json'
    pending = json.loads(journal.read_text())
    pending['started_at'] = time.time() - 7200
    journal.write_text(json.dumps(pending))
    lock = tmp_path / 'kakao-direct-send.lock'
    lock.write_text(json.dumps({'pid': 987654321, 'created': 1, 'token': 'dead'}))
    sends = []
    watch.send_text = lambda *a, **kw: sends.append(1)
    watch.send_once('unrelated', 'other', request_id='new')
    with pytest.raises(KakaoSendBlocked, match='same recipient/message'):
        watch.send_once('recipient', 'body', request_id='fresh')
    assert sends == [1]


def test_manual_unlock_cannot_remove_active_owner(tmp_path):
    from agent.kakao_watch import unlock_direct_send
    lock = tmp_path / 'kakao-direct-send.lock'
    original = json.dumps({'pid': os.getpid(), 'created': time.time(), 'token': 'active'})
    lock.write_text(original)
    journal = tmp_path / 'kakao-direct-send.json'
    pending = {'status': 'pending', 'request_hash': 'pending'}
    journal.write_text(json.dumps(pending))
    with pytest.raises(KakaoSendBlocked, match='active or unverifiable'):
        unlock_direct_send(tmp_path)
    assert lock.read_text() == original
    assert json.loads(journal.read_text()) == pending


def test_unverifiable_pid_is_not_reclaimed(tmp_path, monkeypatch):
    watch = watcher(tmp_path)
    lock = tmp_path / 'kakao-direct-send.lock'
    original = json.dumps({'pid': 123, 'created': 1, 'token': 'unknown'})
    lock.write_text(original)
    monkeypatch.setattr('agent.kakao_watch._direct_owner_alive', lambda _: None)
    with pytest.raises(KakaoSendBlocked, match='active or unverifiable'):
        watch.send_once('recipient', 'body')
    assert lock.read_text() == original


def test_recovery_guard_serializes_other_processes(tmp_path):
    import subprocess
    import sys
    from agent.kakao_watch import _direct_lock_guard
    lock = tmp_path / 'kakao-direct-send.lock'
    original = json.dumps({'pid': 987654321, 'created': 1, 'token': 'dead'})
    lock.write_text(original)
    code = '''
import sys
from pathlib import Path
from agent.kakao_watch import _acquire_direct_lock, KakaoSendBlocked
try:
    _acquire_direct_lock(Path(sys.argv[1]))
except KakaoSendBlocked as error:
    assert 'recovery busy' in str(error)
    sys.exit(42)
sys.exit(1)
'''
    with _direct_lock_guard(lock):
        result = subprocess.run([sys.executable, '-c', code, str(lock)], capture_output=True, text=True, timeout=15)
        assert result.returncode == 42, result.stderr
        assert lock.read_text() == original


def test_recovery_guard_is_released_after_abrupt_process_exit(tmp_path):
    import subprocess
    import sys
    from agent.kakao_watch import _acquire_direct_lock, _release_direct_lock
    lock = tmp_path / 'kakao-direct-send.lock'
    code = '''
import os, sys
from pathlib import Path
from agent.kakao_watch import _direct_lock_guard
with _direct_lock_guard(Path(sys.argv[1])):
    os._exit(0)
'''
    result = subprocess.run([sys.executable, '-c', code, str(lock)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    owner = _acquire_direct_lock(lock)
    _release_direct_lock(lock, owner)
    assert not lock.exists()


def test_native_probe_distinguishes_live_and_exited_processes():
    import subprocess
    import sys
    from agent.kakao_watch import _direct_owner_alive
    assert _direct_owner_alive(os.getpid()) is True
    child = subprocess.run([sys.executable, '-c', 'import os; print(os.getpid())'], capture_output=True, text=True, timeout=15)
    assert child.returncode == 0, child.stderr
    assert _direct_owner_alive(int(child.stdout.strip())) is False


@pytest.mark.parametrize('raw', ['', '{', '[]', '{"pid": 0, "created": 1}', '{"pid": true, "created": 1}'])
def test_unproven_owner_metadata_stays_manual(tmp_path, raw):
    watch = watcher(tmp_path)
    lock = tmp_path / 'kakao-direct-send.lock'
    lock.write_text(raw)
    with pytest.raises(KakaoSendBlocked, match='owner PID.*manual'):
        watch.send_once('recipient', 'body')
    assert lock.read_text() == raw
