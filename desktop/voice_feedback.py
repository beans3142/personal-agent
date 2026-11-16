"""Ephemeral, authenticated Windows pipe for the headless listener's HUD feedback.

Only existing UI events are forwarded. Recognition never waits for a window and
no recognised text is written to disk. Credentials reuse the registered PC token.
"""
import hashlib
import json
from pathlib import Path
import queue
import threading
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client, Listener

KINDS = {'listening', 'heard', 'mode'}


def endpoint(config_path):
    config = json.loads(Path(config_path).read_text(encoding='utf-8-sig'))
    token = Path(config['token_file']).read_text(encoding='utf-8').strip()
    key = hashlib.sha256(('daevis-local-feedback:' + token).encode()).digest()
    return r'\\.\pipe\daevis-voice-' + key.hex()[:24], key


class Publisher:
    def __init__(self, config_path):
        self.address, self.key = endpoint(config_path)
        self.events = queue.Queue(maxsize=64)
        self.closed = threading.Event()
        self.worker = threading.Thread(target=self._send, daemon=True)
        self.worker.start()

    def __call__(self, event):
        if self.closed.is_set() or event.get('kind') not in KINDS:
            return
        try:
            self.events.put_nowait(event)
        except queue.Full:
            pass  # A stalled HUD cannot stall recognition.

    def close(self):
        self.closed.set()

    def _send(self):
        while not self.closed.is_set() or not self.events.empty():
            try:
                event = self.events.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                with Client(self.address, family='AF_PIPE', authkey=self.key) as connection:
                    connection.send_bytes(json.dumps(event, ensure_ascii=False).encode())
            except (OSError, EOFError, AuthenticationError):
                pass  # No window is a normal headless session.


def receive(config_path, emit):
    """Run on a desktop daemon thread; reopening the HUD creates a fresh pipe."""
    address, key = endpoint(config_path)
    with Listener(address, family='AF_PIPE', authkey=key) as server:
        while True:
            try:
                with server.accept() as connection:
                    event = json.loads(connection.recv_bytes(8192))
                if isinstance(event, dict) and event.get('kind') in KINDS:
                    emit(event)
            except (OSError, EOFError, ValueError, AuthenticationError):
                continue
