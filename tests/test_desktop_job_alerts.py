import json
import struct
from datetime import date

from desktop import job_alerts as ja


# ---- helpers that build real LevelDB bytes (log + table) -------------------------------------

def varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F; n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def batch(seq, entries):
    body = struct.pack('<QI', seq, len(entries))
    for key, value in entries:
        if value is None:
            body += b'\x00' + varint(len(key)) + key
        else:
            body += b'\x01' + varint(len(key)) + key + varint(len(value)) + value
    return body


def log_file(batches, block=ja.LOG_BLOCK):
    """Write records exactly like LevelDB, splitting a batch across 32 KiB blocks."""
    out = bytearray()
    for data in batches:
        first = True
        while True:
            left = block - len(out) % block
            if left < 7:
                out += b'\x00' * left; left = block
            chunk = data[:left - 7]; data = data[len(chunk):]
            kind = (1 if not data else 2) if first else (4 if not data else 3)
            out += b'\x00\x00\x00\x00' + struct.pack('<H', len(chunk)) + bytes([kind]) + chunk
            first = False
            if not data:
                break
    return bytes(out)


def snappy_literal(raw):
    """Valid snappy stream using literals plus one back-reference copy."""
    out = bytearray(varint(len(raw)))
    half = len(raw) // 2
    if raw[:half] == raw[half:half * 2] and 4 <= half <= 64:
        out += bytes([(half - 1) << 2]) + raw[:half]           # literal
        out += bytes([((half - 1) << 2) | 2]) + struct.pack('<H', half)  # copy, 2-byte offset
        rest = raw[half * 2:]
    else:
        rest = raw
    if rest:
        n = len(rest) - 1
        out += (bytes([n << 2]) if n < 60 else bytes([60 << 2, n])) + rest
    return bytes(out)


def block(entries, compress=False):
    body = bytearray(); previous = b''
    for key, value in entries:
        shared = 0
        while shared < min(len(key), len(previous)) and key[shared] == previous[shared]:
            shared += 1
        body += varint(shared) + varint(len(key) - shared) + varint(len(value)) + key[shared:] + value
        previous = key
    body += struct.pack('<II', 0, 1)  # one restart point at 0
    data = snappy_literal(bytes(body)) if compress else bytes(body)
    return data + bytes([1 if compress else 0]) + b'\x00' * 4


def table_file(rows, compress=False):
    """rows: [(user_key, seq, value_or_None)] sorted by key."""
    entries = [(k + struct.pack('<Q', (seq << 8) | (0 if v is None else 1)), v or b'') for k, seq, v in rows]
    data = block(entries, compress)
    handle = varint(0) + varint(len(data) - 5)
    index = block([(entries[-1][0], handle)])
    meta = block([])
    meta_at = len(data) + len(index)
    footer = varint(meta_at) + varint(len(meta) - 5) + varint(len(data)) + varint(len(index) - 5)
    footer = footer.ljust(40, b'\x00') + struct.pack('<Q', 0xdb4775248b80fb57)
    return data + index + meta + footer


ORIGIN = ja.ORIGIN
KEY = b'_' + ORIGIN.encode() + b'\x00\x01' + ja.FAV_KEY.encode()


def utf16(value):
    return b'\x00' + json.dumps(value, ensure_ascii=False).encode('utf-16-le')


# ---- LevelDB reader --------------------------------------------------------------------------

def test_snappy_handles_literals_and_overlapping_copies():
    assert ja.snappy_decompress(snappy_literal(b'abcdabcdXYZ')) == b'abcdabcdXYZ'
    # copy with offset 1 repeats the last byte (overlapping copy)
    stream = varint(6) + bytes([0 << 2]) + b'a' + bytes([((5 - 1) << 2) | 2]) + struct.pack('<H', 1)
    assert ja.snappy_decompress(stream) == b'aaaaaa'


def test_latest_value_wins_across_log_and_table_and_deletion_clears_it(tmp_path):
    (tmp_path / '000005.ldb').write_bytes(table_file([(KEY, 10, utf16({'old': True}))], compress=True))
    (tmp_path / '000007.log').write_bytes(log_file([batch(20, [(KEY, utf16({'사람인-rec_idx=1': True}))])]))
    assert ja.read_value(tmp_path, KEY) == '{"사람인-rec_idx=1": true}'
    (tmp_path / '000009.log').write_bytes(log_file([batch(30, [(KEY, None)])]))
    assert ja.read_value(tmp_path, KEY) is None


def test_log_record_split_across_blocks_is_reassembled(tmp_path):
    big = {f'id-{i}': True for i in range(30)}
    data = batch(5, [(b'x' * 40, b'\x01pad'), (KEY, utf16(big))])
    (tmp_path / '000001.log').write_bytes(log_file([data], block=128))
    old = ja.LOG_BLOCK
    try:
        ja.LOG_BLOCK = 128
        assert json.loads(ja.read_value(tmp_path, KEY)) == big
    finally:
        ja.LOG_BLOCK = old


def test_older_sequence_in_newer_file_does_not_override(tmp_path):
    (tmp_path / '000003.log').write_bytes(log_file([batch(50, [(KEY, utf16({'new': True}))])]))
    (tmp_path / '000004.ldb').write_bytes(table_file([(KEY, 40, utf16({'stale': True}))]))
    assert json.loads(ja.read_value(tmp_path, KEY)) == {'new': True}


def test_broken_files_are_skipped(tmp_path):
    (tmp_path / '000001.ldb').write_bytes(b'garbage')
    (tmp_path / '000002.log').write_bytes(log_file([batch(3, [(KEY, utf16({'a': True}))])]) + b'\x01\x02')
    assert json.loads(ja.read_value(tmp_path, KEY)) == {'a': True}


def test_favorites_are_read_from_every_browser_profile_and_unfavorited_ids_are_dropped(tmp_path):
    a = tmp_path / 'Google/Chrome/User Data/Default/Local Storage/leveldb'; a.mkdir(parents=True)
    b = tmp_path / 'Microsoft/Edge/User Data/Profile 1/Local Storage/leveldb'; b.mkdir(parents=True)
    (a / '000001.log').write_bytes(log_file([batch(1, [(KEY, utf16({'x': True, 'y': False}))])]))
    (b / '000001.log').write_bytes(log_file([batch(1, [(KEY, b'\x01{"z":true}')])]))
    assert ja.favorite_ids(tmp_path) == {'x', 'z'}


# ---- report and alert schedule ---------------------------------------------------------------

def card(ident, deadline, title='백엔드 개발자', url='https://jobs.example.org/a'):
    return f'''<div class="jb-card" data-id="{ident}" data-deadline="{deadline}" data-kind="intern">
<span class="jb-co">테스트 회사</span><div class="jb-title"><a href="{url}">{title}</a></div></div>'''


def test_report_rows_include_bootcamps_and_keep_unsafe_links_out():
    html = card('a', '2026-12-15') + card('b', '').replace('intern', 'bootcamp') + card('c', '2026-12-20', url='javascript:1')
    rows = ja.parse_report(html)
    assert rows['a'] == dict(title='백엔드 개발자', company='테스트 회사', deadline='2026-12-15', url='https://jobs.example.org/a')
    assert rows['b']['deadline'] is None and 'c' not in rows


def plan(days, sent=()):
    return ja.stage_for(days, set(sent))


def test_stages_are_d7_d3_d1_and_day_of():
    assert plan(10) is None and plan(8) is None
    assert plan(7) == 7 and plan(5) == 7 and plan(3) == 3 and plan(2) == 3 and plan(1) == 1 and plan(0) == 0
    assert plan(-1) is None
    assert plan(5, [7]) is None and plan(3, [7]) == 3
    # PC off from D-7 to D-2: one catch-up alert, not three
    assert plan(2) == 3 and plan(2, [3]) is None


def run(tmp_path, favorites, html, day, sent_out):
    return ja.check(tmp_path / 'alerts.json', day, favorites=lambda: favorites, fetch=lambda: html,
                    notify=lambda title, body, url: sent_out.append((title, body, url)), clock=lambda: 0)


def test_check_notifies_once_per_stage_and_remembers_deadline_after_card_disappears(tmp_path):
    html = card('a', '2026-12-15') + card('b', '2026-12-30') + card('c', '2026-12-09')
    out = []
    assert run(tmp_path, {'a', 'b'}, html, date(2026, 12, 8), out) == 1
    assert out == [('마감 D-7 · 테스트 회사', '백엔드 개발자 · 12/15(화) 마감', 'https://jobs.example.org/a')]
    out.clear(); run(tmp_path, {'a', 'b'}, html, date(2026, 12, 9), out); assert out == []
    # card removed from report: last known deadline still alerts
    run(tmp_path, {'a'}, card('b', '2026-12-30'), date(2026, 12, 12), out)
    assert [t for t, _, _ in out] == ['마감 D-3 · 테스트 회사']
    out.clear(); run(tmp_path, {'a'}, '', date(2026, 12, 15), out)
    assert [t for t, _, _ in out] == ['오늘 마감 · 테스트 회사']


def test_unfavorited_posting_is_not_alerted(tmp_path):
    out = []
    run(tmp_path, set(), card('a', '2026-12-09'), date(2026, 12, 8), out)
    assert out == []


def test_failed_notification_is_retried_next_run(tmp_path):
    calls = []
    def notify(*args):
        calls.append(args)
        if len(calls) == 1:
            raise OSError('toast failed')
    args = dict(favorites=lambda: {'a'}, fetch=lambda: card('a', '2026-12-09'), clock=lambda: 0)
    assert ja.check(tmp_path / 's.json', date(2026, 12, 8), notify=notify, **args) == 0
    assert ja.check(tmp_path / 's.json', date(2026, 12, 8), notify=notify, **args) == 1
    assert ja.check(tmp_path / 's.json', date(2026, 12, 8), notify=notify, **args) == 0


def test_report_is_fetched_only_when_cache_is_old_or_a_favorite_is_unknown(tmp_path):
    fetched = []; now = [0]
    def fetch():
        fetched.append(1); return card('a', '2027-01-30') + card('b', '2027-01-30')
    args = dict(notify=lambda *a: None, fetch=fetch, clock=lambda: now[0])
    ja.check(tmp_path / 's.json', date(2026, 12, 8), favorites=lambda: {'a'}, **args)
    ja.check(tmp_path / 's.json', date(2026, 12, 8), favorites=lambda: {'a'}, **args)
    assert len(fetched) == 1
    ja.check(tmp_path / 's.json', date(2026, 12, 8), favorites=lambda: {'a', 'b'}, **args)  # b known from cache
    assert len(fetched) == 1
    ja.check(tmp_path / 's.json', date(2026, 12, 8), favorites=lambda: {'a', 'new'}, **args)
    assert len(fetched) == 2
    now[0] = 7 * 3600
    ja.check(tmp_path / 's.json', date(2026, 12, 8), favorites=lambda: {'a'}, **args)
    assert len(fetched) == 3


def test_fetch_failure_still_uses_known_deadlines(tmp_path):
    out = []
    run(tmp_path, {'a'}, card('a', '2026-12-30'), date(2026, 12, 8), out)
    def broken():
        raise OSError('offline')
    ja.check(tmp_path / 'alerts.json', date(2026, 12, 29), favorites=lambda: {'a', 'zz'}, fetch=broken,
             notify=lambda *a: out.append(a), clock=lambda: 10 ** 9)
    assert out[-1][0] == '마감 D-1 · 테스트 회사'


def test_toast_xml_escapes_text_and_url():
    xml = ja.toast_xml('A & <B>', '"제목"', 'https://x.example/?a=1&b=2')
    assert '&amp;' in xml and '&lt;B&gt;' in xml and 'launch="https://x.example/?a=1&amp;b=2"' in xml
    assert 'activationType="protocol"' in xml
