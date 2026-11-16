"""Bounded, local-only document content search."""
import sys
import time
import zipfile
from types import SimpleNamespace

import pytest
from desktop import pc_ops


def search(root, **args):
    handler = pc_ops.OPS.get('find_content')
    assert handler is not None, 'content search must be registered in the PC action handler'
    return handler({'roots': [str(root)], 'query': 'needle', **args}, None)


def test_content_not_filename_and_unicode(tmp_path):
    (tmp_path / 'unrelated.txt').write_text('A NEEDLE and 한글', encoding='utf-8')
    (tmp_path / 'needle.txt').write_text('no match', encoding='utf-8')
    result = search(tmp_path)
    assert [f['path'] for f in result['files']] == [str(tmp_path / 'unrelated.txt')]
    assert 'needle' in result['files'][0]['snippet'].casefold()
    assert search(tmp_path, query='한글')['matches'] == 1


@pytest.mark.parametrize('query', ['', ' ', 'a' * 257, ' '.join(['x'] * 17)])
def test_invalid_queries_rejected(tmp_path, query):
    with pytest.raises(ValueError):
        search(tmp_path, query=query)


def test_utf16_and_literal_all_words(tmp_path):
    (tmp_path / 'a.txt').write_text('NEEDLE [a+b] 한글', encoding='utf-16')
    assert search(tmp_path, query='needle [a+b]')['matches'] == 1
    assert search(tmp_path, query='needle absent')['matches'] == 0


@pytest.mark.parametrize('ext,member,xml', [
    ('docx', 'word/document.xml', '<r><t>needle</t></r>'),
    ('xlsx', 'xl/sharedStrings.xml', '<r><t>needle</t></r>'),
    ('pptx', 'ppt/slides/slide1.xml', '<r><t>needle</t></r>'),
    ('odt', 'content.xml', '<r><t>needle</t></r>'),
])
def test_office_without_optional_dependencies(tmp_path, ext, member, xml):
    with zipfile.ZipFile(tmp_path / ('doc.' + ext), 'w') as archive:
        archive.writestr(member, xml)
    assert search(tmp_path)['matches'] == 1


def test_limits_and_corrupt_documents(tmp_path):
    (tmp_path / 'large.txt').write_bytes(b'needle' * 100)
    (tmp_path / 'bad.docx').write_bytes(b'not zip')
    result = search(tmp_path, max_file_bytes=100)
    assert result['matches'] == 0 and result['skipped'] == 2
    assert result['complete'] is False
    assert search(tmp_path, seconds=0)['complete'] is False


def test_candidate_and_result_limits(tmp_path):
    for i in range(4):
        (tmp_path / f'{i}.txt').write_text('needle')
    result = search(tmp_path, max_files=2, limit=1)
    assert len(result['files']) == 1 and result['complete'] is False
    assert result['scanned'] <= 2


def test_default_scope_reuses_walk_not_whole_pc(tmp_path, monkeypatch):
    from desktop import file_index
    monkeypatch.setattr(pc_ops, 'priority_roots', lambda: [tmp_path])
    monkeypatch.setattr(pc_ops, 'default_roots', lambda: pytest.fail('no whole-PC fallback'))
    monkeypatch.setattr(file_index, 'search', lambda *a: pytest.fail('no index scan'))
    (tmp_path / 'a.txt').write_text('needle')
    assert pc_ops.OPS.get('find_content'), 'missing handler'
    assert pc_ops.OPS['find_content']({'query': 'needle'}, None)['matches'] == 1


def test_pdf_optional_reader_and_missing_fallback(tmp_path, monkeypatch):
    from desktop import content_search
    path = tmp_path / 'doc.pdf'
    path.write_bytes(b'%PDF-fake')
    monkeypatch.setitem(sys.modules, 'pypdf', SimpleNamespace(PdfReader=lambda _: SimpleNamespace(
        pages=[SimpleNamespace(extract_text=lambda: 'needle')], is_encrypted=False)))
    assert content_search.extract(path) == 'needle'
    monkeypatch.setitem(sys.modules, 'pypdf', None)
    monkeypatch.setitem(sys.modules, 'PyPDF2', None)
    with pytest.raises(ValueError, match='PDF'):
        content_search.extract(path)


def test_remote_off_still_blocks_content_search(tmp_path):
    from desktop.remote import Remote
    runner = Remote(None, lambda: {'remote_control': False}, tmp_path / 'log')
    status, result = runner.execute({'expires': time.time() + 30}, 'find_content', {'query': 'needle'})
    assert status == 'failed' and result['error'] == 'remote_off'


def test_skip_dependencies_filter_extensions_and_no_upload(tmp_path):
    (tmp_path / 'node_modules').mkdir()
    (tmp_path / 'node_modules' / 'hidden.txt').write_text('needle')
    (tmp_path / 'visible.md').write_text('needle')
    (tmp_path / 'other.txt').write_text('needle')
    class Context:
        def upload(self, *args):
            pytest.fail('must not send files')
    result = pc_ops.OPS['find_content'](
        {'query': 'needle', 'roots': [str(tmp_path)], 'exts': ['md']}, Context())
    assert [f['path'] for f in result['files']] == [str(tmp_path / 'visible.md')]


def test_xml_bomb_and_expansion_budget(tmp_path):
    from desktop import content_search
    path = tmp_path / 'bomb.docx'
    with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('word/document.xml', b'x' * (content_search.MAX_XML + 1))
    with pytest.raises(ValueError, match='too large'):
        content_search.extract(path)
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('word/document.xml', '<!DOCTYPE r [<!ENTITY x "needle">]><r>&x;</r>')
    with pytest.raises(ValueError, match='entities'):
        content_search.extract(path)


@pytest.mark.parametrize('args', [
    {'seconds': float('nan')}, {'max_files': float('inf')}, {'roots': 'C:/'},
    {'roots': []}, {'exts': 'txt'}, {'exts': ['exe']}, {'roots': ['x'] * 17},
])
def test_bad_options_rejected(tmp_path, args):
    with pytest.raises(ValueError):
        search(tmp_path, **args)


def test_parser_timeout_leaves_no_worker(tmp_path):
    import multiprocessing
    from desktop import content_search
    path = tmp_path / 'a.txt'
    path.write_text('needle')
    before = {p.pid for p in multiprocessing.active_children()}
    with pytest.raises(ValueError, match='timed out'):
        content_search.read_document(path, 100, 0)
    assert {p.pid for p in multiprocessing.active_children()} == before


def test_missing_root_is_not_complete(tmp_path):
    assert search(tmp_path / 'missing')['complete'] is False


@pytest.mark.parametrize('helper', [False, True])
def test_packaged_startup_initializes_multiprocessing_before_main(monkeypatch, helper):
    """Execute only the actual entry block, without starting UI/audio/network."""
    import ast
    from pathlib import Path
    source = Path(__file__).parents[1] / 'desktop' / 'app.py'
    module = ast.parse(source.read_text(encoding='utf-8'))
    entry = module.body[-1]
    assert isinstance(entry, ast.If)
    calls = []
    def freeze_support():
        calls.append('freeze_support')
        if helper:
            raise SystemExit(0)  # PyInstaller diverts helper argv and exits here.
    monkeypatch.setitem(sys.modules, 'multiprocessing', SimpleNamespace(freeze_support=freeze_support))
    namespace = {'__name__': '__main__', 'main': lambda: calls.append('main')}
    code = compile(ast.Module(body=[entry], type_ignores=[]), str(source), 'exec')
    if helper:
        with pytest.raises(SystemExit):
            exec(code, namespace)
        assert calls == ['freeze_support']
    else:
        exec(code, namespace)
        assert calls == ['freeze_support', 'main']


def test_packaging_includes_pdf_dependency():
    from pathlib import Path
    from desktop.build import arguments
    args = arguments('unused-dist')
    hidden = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == '--hidden-import']
    assert 'pypdf' in hidden
    requirements = (Path(__file__).parents[1] / 'desktop' / 'requirements.txt').read_text()
    assert 'pypdf==6.18.1' in requirements.splitlines()


def test_real_pdf_content_through_disposable_worker(tmp_path):
    # Minimal valid PDF, including byte-accurate xref; no fixture dependency.
    stream = b'BT /F1 12 Tf 20 100 Td (Actual PDF needle content) Tj ET'
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
               b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] '
               b'/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
               b'<< /Length ' + str(len(stream)).encode() + b' >>\nstream\n' + stream + b'\nendstream']
    data = bytearray(b'%PDF-1.4\n')
    offsets = [0]
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data += f'{number} 0 obj\n'.encode() + body + b'\nendobj\n'
    xref = len(data)
    data += b'xref\n0 6\n0000000000 65535 f \n'
    for offset in offsets[1:]:
        data += f'{offset:010d} 00000 n \n'.encode()
    data += b'trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n' + str(xref).encode() + b'\n%%EOF\n'
    path = tmp_path / 'document.pdf'
    path.write_bytes(data)
    result = search(tmp_path, exts=['pdf'])
    assert result['matches'] == 1 and result['skipped'] == 0
    assert 'actual pdf needle content' in result['files'][0]['snippet']


def test_frozen_mode_reaches_spawn_context(tmp_path, monkeypatch):
    from desktop import content_search
    # Native frozen executable behavior is supplied by the PyInstaller runtime;
    # here prove the source-only rejection is gone, without launching an EXE.
    class ReachedSpawn(Exception):
        pass
    def context(method):
        assert method == 'spawn'
        raise ReachedSpawn
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(content_search.multiprocessing, 'get_context', context)
    with pytest.raises(ReachedSpawn):
        content_search.read_document(tmp_path / 'a.txt', 100, 1)


@pytest.mark.parametrize('helper', [False, True])
def test_entry_with_installed_pyinstaller_runtime_hook(monkeypatch, helper):
    """Use the shipped runtime dispatcher, without a build or UI startup."""
    import ast
    import multiprocessing
    import multiprocessing.spawn
    import runpy
    from pathlib import Path
    import PyInstaller
    # The runtime hook replaces these globals; restore all of them after the test.
    monkeypatch.setattr(multiprocessing, 'freeze_support', multiprocessing.freeze_support)
    monkeypatch.setattr(multiprocessing.spawn, 'freeze_support', multiprocessing.spawn.freeze_support)
    monkeypatch.setattr(multiprocessing.process, 'ORIGINAL_DIR', multiprocessing.process.ORIGINAL_DIR)
    calls = []
    monkeypatch.setattr(multiprocessing.spawn, 'spawn_main', lambda **kw: calls.append(kw))
    monkeypatch.setattr(sys, 'argv', ['Daevis.exe', '--multiprocessing-fork', 'parent_pid=17', 'pipe_handle=23']
                        if helper else ['Daevis.exe', '--agent'])
    hook = Path(PyInstaller.__file__).parent / 'hooks' / 'rthooks' / 'pyi_rth_multiprocessing.py'
    runpy.run_path(str(hook))
    source = Path(__file__).parents[1] / 'desktop' / 'app.py'
    entry = ast.parse(source.read_text(encoding='utf-8')).body[-1]
    code = compile(ast.Module(body=[entry], type_ignores=[]), str(source), 'exec')
    namespace = {'__name__': '__main__', 'main': lambda: calls.append('main')}
    if helper:
        with pytest.raises(SystemExit):
            exec(code, namespace)
        assert calls == [{'parent_pid': 17, 'pipe_handle': 23}]
    else:
        exec(code, namespace)
        assert calls == ['main']
