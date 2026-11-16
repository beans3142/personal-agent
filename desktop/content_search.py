"""On-demand content search. No index, uploads, app automation, or network access.

Literal whitespace-separated words must all occur (NFC, case-insensitive).
Modern Office XML is read without dependencies; PDF needs pypdf or PyPDF2.
Legacy binary Office, images/OCR and encrypted documents are not supported.
Extraction runs in a disposable process with a wall-time limit. Byte/text caps
bound inputs and returned text, but are not an OS-level parser memory quota.
"""
import importlib
import math
import multiprocessing
import os
from pathlib import Path
import time
import unicodedata
import zipfile
from xml.etree import ElementTree

from desktop import file_index

MAX_BYTES = 8 * 1024 * 1024
MAX_TEXT = 200_000
MAX_XML = 16 * 1024 * 1024
TEXT_EXTS = {'.txt', '.md', '.rst', '.csv', '.tsv', '.log', '.json', '.jsonl', '.xml', '.html',
             '.htm', '.yaml', '.yml', '.toml', '.ini', '.cfg', '.py', '.js', '.ts', '.css',
             '.sql', '.sh', '.ps1', '.c', '.cpp', '.h', '.java', '.tex'}
OFFICE_EXTS = {'.docx', '.xlsx', '.pptx', '.odt', '.ods', '.odp'}
EXTS = TEXT_EXTS | OFFICE_EXTS | {'.pdf'}


def norm(text):
    return unicodedata.normalize('NFC', text).casefold()


def extract(path, max_bytes=MAX_BYTES):
    """Extract a bounded prefix; raises on unsupported/unreadable documents."""
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > max_bytes:
        raise ValueError('file unavailable or too large')
    ext = path.suffix.lower()
    # Read a snapshot, not an unbounded file which might grow after stat().
    with path.open('rb') as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError('file too large')
    import io
    if ext in TEXT_EXTS:
        if data.startswith((b'\xff\xfe', b'\xfe\xff')):
            return data.decode('utf-16')[:MAX_TEXT]
        if b'\x00' in data:
            raise ValueError('binary text')
        for encoding in ('utf-8-sig', 'cp949', 'cp1252'):
            try:
                return data.decode(encoding)[:MAX_TEXT]
            except UnicodeError:
                continue
        raise ValueError('unknown encoding')
    if ext in OFFICE_EXTS:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > 2000 or sum(i.file_size for i in infos) > MAX_XML:
                raise ValueError('expanded Office document too large')
            pieces, length = [], 0
            for info in infos:
                name = info.filename
                selected = ((ext == '.docx' and name.startswith('word/')) or
                            (ext == '.xlsx' and name.startswith('xl/')) or
                            (ext == '.pptx' and name.startswith('ppt/slides/')) or
                            (ext.startswith('.od') and name == 'content.xml'))
                if not selected or not name.endswith('.xml'):
                    continue
                xml = archive.read(info)
                if b'<!DOCTYPE' in xml.upper() or b'<!ENTITY' in xml.upper():
                    raise ValueError('XML entities unsupported')
                text = ' '.join(ElementTree.fromstring(xml).itertext())
                pieces.append(text[:MAX_TEXT - length])
                length += len(pieces[-1])
                if length >= MAX_TEXT:
                    break
            return '\n'.join(pieces)[:MAX_TEXT]
    if ext == '.pdf':
        for module in ('pypdf', 'PyPDF2'):
            try:
                reader_class = importlib.import_module(module).PdfReader
                break
            except ImportError:
                continue
        else:
            raise ValueError('PDF reader unavailable (install pypdf)')
        reader = reader_class(io.BytesIO(data))
        if reader.is_encrypted:
            raise ValueError('encrypted PDF unsupported')
        pieces, length = [], 0
        for i, page in enumerate(reader.pages):
            if i >= 100 or length >= MAX_TEXT:
                break
            text = (page.extract_text() or '')[:MAX_TEXT - length]
            pieces.append(text)
            length += len(text)
        return '\n'.join(pieces)[:MAX_TEXT]
    raise ValueError('unsupported format')


def _worker(connection, path, max_bytes):
    try:
        connection.send((True, extract(path, max_bytes)))
    except Exception:
        connection.send((False, 'unreadable, unsupported, encrypted, or dependency unavailable'))
    finally:
        connection.close()


def read_document(path, max_bytes, timeout):
    """Stop hung parsers without leaving background extraction workers."""
    context = multiprocessing.get_context('spawn')
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_worker, args=(sender, str(path), max_bytes), daemon=True)
    try:
        process.start()
        sender.close()
        if not receiver.poll(timeout):
            raise ValueError('extraction timed out')
        ok, text = receiver.recv()
        if not ok:
            raise ValueError(text)
        return text
    finally:
        sender.close()
        receiver.close()
        if process.pid is not None:
            if process.is_alive():
                process.terminate()
            process.join(timeout=1)
            if process.is_alive():
                process.kill()
                process.join(timeout=1)
            process.close()


def _number(args, key, default, low, high):
    value = float(args.get(key, default))
    if not math.isfinite(value):
        raise ValueError(f'{key} must be finite')
    return max(low, min(value, high))


def search(args, roots, skip_dirs):
    query = args.get('query', '')
    if not isinstance(query, str) or not query.strip() or len(query) > 256:
        raise ValueError('query must contain 1–256 characters')
    words = norm(query).split()
    if len(words) > 16:
        raise ValueError('query must contain at most 16 words')
    if len(roots) > 16:
        raise ValueError('at most 16 roots')
    limit = int(_number(args, 'limit', 10, 1, 50))
    max_files = int(_number(args, 'max_files', 200, 1, 2000))
    max_bytes = int(_number(args, 'max_file_bytes', MAX_BYTES, 1, MAX_BYTES))
    deadline = time.monotonic() + _number(args, 'seconds', 10, 0, 30)
    requested = args.get('exts') or sorted(EXTS)
    if not isinstance(requested, (list, tuple)) or len(requested) > 64:
        raise ValueError('exts must be a list of at most 64 extensions')
    extensions = {'.' + str(e).lower().lstrip('.') for e in requested}
    if not extensions <= EXTS:
        raise ValueError('unsupported content-search extension')
    files, seen, scanned, skipped, visited = [], set(), 0, 0, 0
    complete = all(Path(root).is_dir() for root in roots)
    stopped = False
    def stop():
        nonlocal stopped
        stopped = time.monotonic() >= deadline
        return stopped
    # Same name-search walker and excluded folders; never build/read a content index.
    for path, name, size, mtime in file_index.walk(roots, skip_dirs, stop):
        visited += 1
        if stop() or visited > 10000 or scanned >= max_files or len(files) >= limit:
            complete = False
            break
        key = os.path.normcase(os.path.abspath(path))
        if key in seen or Path(name).suffix.lower() not in extensions:
            continue
        seen.add(key)
        scanned += 1
        if size > max_bytes or Path(path).is_symlink():
            skipped += 1
            continue
        try:
            text = read_document(path, max_bytes, min(3, max(0.001, deadline - time.monotonic())))
        except (OSError, ValueError, EOFError):
            skipped += 1
            continue
        normalized = norm(text)
        if all(word in normalized for word in words):
            start = max(0, normalized.find(words[0]) - 60)
            files.append({'path': path, 'size': size, 'snippet': normalized[start:start + 240]})
    return {'files': files, 'matches': len(files), 'scanned': scanned, 'skipped': skipped,
            'complete': complete and not stopped and not skipped and time.monotonic() < deadline,
            'scope': [str(r) for r in roots], 'prefix_only': True}
