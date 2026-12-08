"""Deadline alerts for postings starred on the jobs report.

The report page keeps stars in the browser's localStorage, so this reads that value straight
from each Chromium profile's LevelDB folder (read-only), matches the ids to the report's
deadlines, and shows a Windows toast at D-7, D-3, D-1 and on the day itself.

Run: python -m desktop.job_alerts            (one check; scheduled task runs this)
     python -m desktop.job_alerts --install  (register the scheduled task for this user)
     python -m desktop.job_alerts --sample   (show one sample toast)
Standard library only, so it runs without the desktop app's packages.
"""
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
from urllib.parse import urlsplit
from urllib.request import urlopen
from xml.sax.saxutils import escape

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desktop.daily import FOLDER, read_json, today, write_json
from desktop.daily_jobs import REPORT, Cards, safe_url

ORIGIN = 'https://personal-agent-brief.vercel.app'
FAV_KEY = 'jb-favorites-v1'
STAGES = (7, 3, 1, 0)
LOG_BLOCK = 32768
CACHE_SECONDS = 6 * 3600
APP_ID = r'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
TASK = 'Daevis job deadline alerts'
WEEKDAYS = '월화수목금토일'


# ---- LevelDB (read-only) ----------------------------------------------------------------------

def _varint(data, pos):
    shift = value = 0
    while True:
        b = data[pos]; pos += 1
        value |= (b & 0x7F) << shift
        if b < 0x80:
            return value, pos
        shift += 7
        if shift > 63:
            raise ValueError('varint too long')


def snappy_decompress(data):
    size, pos = _varint(data, 0)
    out = bytearray()
    while pos < len(data):
        tag = data[pos]; pos += 1; kind = tag & 3
        if kind == 0:
            n = tag >> 2
            if n >= 60:
                width = n - 59; n = int.from_bytes(data[pos:pos + width], 'little'); pos += width
            n += 1
            out += data[pos:pos + n]; pos += n
            continue
        if kind == 1:
            length = ((tag >> 2) & 7) + 4; offset = ((tag >> 5) << 8) | data[pos]; pos += 1
        elif kind == 2:
            length = (tag >> 2) + 1; offset = int.from_bytes(data[pos:pos + 2], 'little'); pos += 2
        else:
            length = (tag >> 2) + 1; offset = int.from_bytes(data[pos:pos + 4], 'little'); pos += 4
        if not 0 < offset <= len(out):
            raise ValueError('bad snappy offset')
        start = len(out) - offset
        for i in range(length):  # copies may overlap their own output
            out.append(out[start + i])
    if len(out) != size:
        raise ValueError('snappy size mismatch')
    return bytes(out)


def _batch(data):
    seq, count = struct.unpack_from('<QI', data, 0); pos = 12
    for i in range(count):
        tag = data[pos]; pos += 1
        n, pos = _varint(data, pos); key = data[pos:pos + n]; pos += n
        if tag == 1:
            n, pos = _varint(data, pos); value = data[pos:pos + n]; pos += n
        elif tag == 0:
            value = None
        else:
            raise ValueError('bad batch tag')
        yield seq + i, key, value


def log_records(data):
    pos = 0; pending = None
    while pos + 7 <= len(data):
        left = LOG_BLOCK - pos % LOG_BLOCK
        if left < 7:
            pos += left; continue
        length, kind = struct.unpack_from('<HB', data, pos + 4)
        chunk = data[pos + 7:pos + 7 + length]
        if kind == 0 or len(chunk) < length:
            pos += left; continue  # zero padding / preallocated tail
        pos += 7 + length
        if kind == 1:
            pending = None; yield from _safe_batch(chunk)
        elif kind == 2:
            pending = bytearray(chunk)
        elif kind == 3 and pending is not None:
            pending += chunk
        elif kind == 4 and pending is not None:
            pending += chunk; yield from _safe_batch(bytes(pending)); pending = None


def _safe_batch(data):
    try:
        yield from list(_batch(data))
    except (ValueError, IndexError, struct.error):
        return


def _block(data, offset, size):
    raw = data[offset:offset + size]
    if len(raw) != size or offset + size >= len(data):
        raise ValueError('block outside file')
    if data[offset + size] == 1:
        raw = snappy_decompress(raw)
    elif data[offset + size] != 0:
        raise ValueError('unsupported compression')
    restarts = struct.unpack_from('<I', raw, len(raw) - 4)[0]
    end = len(raw) - 4 - 4 * restarts; pos = 0; key = b''
    while pos < end:
        shared, pos = _varint(raw, pos); fresh, pos = _varint(raw, pos); vlen, pos = _varint(raw, pos)
        key = key[:shared] + raw[pos:pos + fresh]; pos += fresh
        yield key, raw[pos:pos + vlen]; pos += vlen


def table_records(data):
    if len(data) < 48 or struct.unpack_from('<Q', data, len(data) - 8)[0] != 0xdb4775248b80fb57:
        raise ValueError('not a table')
    footer = data[-48:]
    _, pos = _varint(footer, 0); _, pos = _varint(footer, pos)
    index_at, pos = _varint(footer, pos); index_size, pos = _varint(footer, pos)
    for _, handle in _block(data, index_at, index_size):
        at, p = _varint(handle, 0); size, _ = _varint(handle, p)
        for key, value in _block(data, at, size):
            if len(key) < 8:
                continue
            tag = struct.unpack('<Q', key[-8:])[0]
            yield tag >> 8, key[:-8], (value if tag & 0xFF == 1 else None)


def read_value(folder, key):
    """Newest value of `key` in a LevelDB folder, by sequence number; None if absent or deleted."""
    best = (-1, None)
    for path in sorted(Path(folder).glob('*')):
        if path.suffix not in ('.log', '.ldb', '.sst'):
            continue
        try:
            data = path.read_bytes()
            rows = log_records(data) if path.suffix == '.log' else table_records(data)
            for seq, k, value in rows:
                if k == key and seq > best[0]:
                    best = (seq, value)
        except (OSError, ValueError, IndexError, struct.error):
            continue
    value = best[1]
    if not value:
        return None
    return value[1:].decode('utf-16-le' if value[0] == 0 else 'latin-1', 'replace')


def favorite_ids(base=None):
    """Union of starred ids across Chrome, Edge, Brave and Whale profiles on this PC."""
    base = Path(base or os.environ.get('LOCALAPPDATA', ''))
    key = b'_' + ORIGIN.encode() + b'\x00\x01' + FAV_KEY.encode()
    ids = set()
    for folder in sorted(base.glob('*/*/User Data/*/Local Storage/leveldb'))[:40]:
        try:
            value = json.loads(read_value(folder, key) or '{}')
        except ValueError:
            continue
        if isinstance(value, dict):
            ids |= {k for k, v in value.items() if v and isinstance(k, str)}
    return ids


# ---- report, schedule, toast ------------------------------------------------------------------

def parse_report(html):
    parser = Cards(); parser.feed(html); rows = {}
    for card in parser.rows:
        attrs = card['attrs']; ident = attrs.get('data-id'); url = card.get('url', '')
        if not ident or not safe_url(url) or ident in rows:
            continue
        deadline = attrs.get('data-deadline') or None
        try:
            time.strptime(deadline, '%Y-%m-%d') if deadline else None
        except ValueError:
            deadline = None
        rows[ident] = dict(title=' '.join(''.join(card['title']).split())[:180],
                           company=' '.join(''.join(card['company']).split())[:100],
                           deadline=deadline, url=url)
    return rows


def fetch_report():
    with urlopen(REPORT, timeout=20) as response:
        if urlsplit(response.geturl()).hostname != urlsplit(REPORT).hostname:
            raise ValueError('unexpected report redirect')
        body = response.read(40_000_001)
        if len(body) > 40_000_000:
            raise ValueError('report too large')
        return body.decode('utf-8')


def stage_for(days_left, sent):
    """Smallest stage already reached; a PC that was off sends one catch-up alert, not several."""
    if days_left < 0 or days_left > STAGES[0]:
        return None
    stage = min(s for s in STAGES if s >= days_left)
    if any(s <= stage for s in sent):
        return None
    return stage


def check(path, day, *, favorites=favorite_ids, fetch=fetch_report, notify=None, clock=time.time):
    notify = notify or toast
    state = read_json(path)
    known = state.get('known') if isinstance(state.get('known'), dict) else {}
    sent = state.get('sent') if isinstance(state.get('sent'), dict) else {}
    starred = favorites()
    stale = clock() - float(state.get('fetched_at', -1e18)) >= CACHE_SECONDS
    if starred and (stale or not starred <= known.keys()):
        try:
            fresh = parse_report(fetch())
            known = {**{k: v for k, v in known.items() if k in starred}, **fresh}
            state['fetched_at'] = clock()
        except Exception:
            pass
    count = 0
    for ident in sorted(starred):
        row = known.get(ident)
        if not isinstance(row, dict) or not row.get('deadline') or not safe_url(row.get('url', '')):
            continue
        y, m, d = map(int, row['deadline'].split('-'))
        end = type(day)(y, m, d); left = (end - day).days
        stage = stage_for(left, set(sent.get(ident, [])))
        if stage is None:
            continue
        title = ('오늘 마감' if left == 0 else f'마감 D-{left}') + ' · ' + row['company']
        body = f"{row['title']} · {m}/{d}({WEEKDAYS[end.weekday()]}) 마감"
        try:
            notify(title, body, row['url'])
        except Exception:
            continue
        sent[ident] = sorted(set(sent.get(ident, [])) | {stage}, reverse=True); count += 1
    # Forget postings that closed; keep the cache bounded.
    live = {k: v for k, v in known.items() if isinstance(v, dict) and (not v.get('deadline') or v['deadline'] >= day.isoformat())}
    state.update(known=live, sent={k: v for k, v in sent.items() if k in live})
    write_json(path, state)
    return count


def toast_xml(title, body, url):
    u = escape(url, {'"': '&quot;'})
    return (f'<toast activationType="protocol" launch="{u}"><visual><binding template="ToastGeneric">'
            f'<text>{escape(title)}</text><text>{escape(body)}</text>'
            '<text placement="attribution">대비스 · 즐겨찾기 공고</text></binding></visual>'
            f'<actions><action content="공고 열기" activationType="protocol" arguments="{u}"/></actions></toast>')


SCRIPT = ('[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]>$null;'
          '[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom,ContentType=WindowsRuntime]>$null;'
          '$x=New-Object Windows.Data.Xml.Dom.XmlDocument;$x.LoadXml($env:DAEVIS_TOAST);'
          '[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:DAEVIS_TOAST_APP)'
          '.Show([Windows.UI.Notifications.ToastNotification]::new($x))')


def toast(title, body, url):
    env = dict(os.environ, DAEVIS_TOAST=toast_xml(title, body, url), DAEVIS_TOAST_APP=APP_ID)
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', SCRIPT], env=env,
                            capture_output=True, timeout=60, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise OSError(result.stderr.decode('utf-8', 'replace')[:300])


def install():
    """Per-user task: at logon and at 09:00 / 18:00, catching up if the PC was off."""
    python = Path(sys.executable)
    pythonw = python.with_name('pythonw.exe')
    root = Path(__file__).resolve().parents[1]
    ps = (f"$a=New-ScheduledTaskAction -Execute '{pythonw if pythonw.exists() else python}' "
          f"-Argument '-m desktop.job_alerts' -WorkingDirectory '{root}';"
          "$t=@((New-ScheduledTaskTrigger -AtLogOn -User \"$env:USERDOMAIN\\$env:USERNAME\"),"
          "(New-ScheduledTaskTrigger -Daily -At 09:00),(New-ScheduledTaskTrigger -Daily -At 18:00));"
          "$t[0].Delay='PT2M';"
          "$s=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
          "-ExecutionTimeLimit (New-TimeSpan -Minutes 10);"
          f"Register-ScheduledTask -TaskName '{TASK}' -Action $a -Trigger $t -Settings $s "
          "-Description 'Daevis: toast at D-7, D-3, D-1 and on the day for starred job postings' -Force | Out-Null")
    subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps], check=True)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if '--install' in argv:
        install(); return 0
    if '--sample' in argv:
        toast('마감 D-3 · 대비스 알림 시험', '즐겨찾기 공고 마감 알림이 이렇게 보입니다', REPORT); return 0
    log = FOLDER / 'job-alerts.log'
    try:
        count = check(FOLDER / 'job-alerts.json', today())
        line = f'sent {count}'
    except Exception as error:
        line = f'failed {type(error).__name__}'
    FOLDER.mkdir(parents=True, exist_ok=True)
    with log.open('a', encoding='utf-8') as f:
        print(time.strftime('%F %T'), line, file=f)
    return 0


if __name__ == '__main__':
    sys.exit(main())
