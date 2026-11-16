"""Task result references must use observed paths, never inferred filenames."""
import importlib
import sqlite3

import pytest


@pytest.fixture
def api():
    return importlib.import_module('agent.task_context')


def test_task_context_feature_exists():
    assert importlib.util.find_spec('agent.task_context') is not None, 'task context feature is missing'


@pytest.fixture
def store(api, tmp_path):
    return api.TaskContext(tmp_path, ttl_seconds=60, max_results=3, max_scopes=4)


def remember(store, files=None, **scope):
    return store.remember_results(
        owner='owner', chat='dm', topic='a' * 32,
        results=files if files is not None else [{'path': 'D:/docs/one.pdf'}, {'path': 'D:/docs/둘.pdf'}],
        source='pc_find_files', target='pc-1', **scope)


def context(store, text='두 번째 거 보내줘', **scope):
    return store.build_context(owner=scope.get('owner', 'owner'), chat=scope.get('chat', 'dm'),
                               topic=scope.get('topic', 'a' * 32), text=text)


def test_persists_exact_path_and_target_without_actions(api, tmp_path):
    store = api.TaskContext(tmp_path, ttl_seconds=60, max_results=3, max_scopes=4)
    remember(store)
    result = context(api.TaskContext(store.context_dir))
    assert result['status'] == 'selected'
    assert result['ordinal'] == 2
    assert result['selected'] == {'path': 'D:/docs/둘.pdf'}
    assert result['target'] == 'pc-1'
    assert result['source'] == 'pc_find_files'
    assert result['authorization'] is False


@pytest.mark.parametrize('text,index', [
    ('첫 번째 파일 보내줘', 1), ('첫번째 거', 1), ('두번째 것 보여줘', 2),
    ('2번 파일 보내줘', 2), ('2 번째 거 보내줘', 2), ('세 번째 자료', 3),
    ('3번', 3), ('두 번째 거 보내주세요.', 2),
])
def test_clear_korean_and_digit_ordinals(store, text, index):
    remember(store, [{'path': f'/output/{i}.pdf'} for i in range(1, 4)])
    assert context(store, text)['selected']['path'] == f'/output/{index}.pdf'


@pytest.mark.parametrize('text', [
    '그거 보내줘', '2개 보내줘', '두 번째 말고 첫 번째', '두 번째랑 세 번째 보내줘',
    '두 번째인지 모르겠어', '보고서 두 번째 장 설명해줘', '2026년 2월 보고서',
    '2번 파일 삭제해줘', '첫 번째 파일 실행해줘', '두 번째 거 보내줘 그리고 종료해',
])
def test_unclear_or_unsupported_language_never_selects(store, text):
    remember(store)
    assert context(store, text)['selected'] is None


@pytest.mark.parametrize('scope', [
    {'owner': 'other'}, {'chat': 'guild:1'}, {'topic': 'b' * 32},
    {'owner': 'owner/dm', 'chat': 'a'},
])
def test_isolates_owner_chat_topic(store, scope):
    remember(store)
    assert context(store, **scope)['status'] == 'missing'
    assert context(store, **scope)['results'] == []


def test_expiration_boundary_does_not_refresh_on_read(api, tmp_path):
    now = [100.0]
    store = api.TaskContext(tmp_path, ttl_seconds=60, clock=lambda: now[0])
    remember(store)
    now[0] = 159
    assert context(store)['status'] == 'selected'
    now[0] = 160
    assert context(store)['status'] == 'missing'


def test_bound_results_preserves_order_and_rejects_out_of_range(store):
    assert remember(store, [{'path': f'/out/{i}'} for i in range(10)]) == 3
    result = context(store, '4번 파일')
    assert result['status'] == 'out_of_range' and result['selected'] is None
    assert [r['path'] for r in result['results']] == ['/out/0', '/out/1', '/out/2']


def test_latest_list_replaces_previous_and_empty_search_clears(store):
    remember(store)
    remember(store, [{'path': '/new/file.pdf'}])
    assert context(store)['status'] == 'out_of_range'
    remember(store, [])
    assert context(store)['status'] == 'missing'


@pytest.mark.parametrize('files', [[{'path': 'relative.pdf'}], [{'name': 'missing path'}],
                                  [{'path': '/ok'}, {'path': None}], [{'path': '/x\x00y'}]])
def test_invalid_results_do_not_shift_ordinals_or_reuse_stale_results(store, files):
    remember(store)
    with pytest.raises(ValueError):
        remember(store, files)
    assert context(store)['status'] == 'missing'


def test_windows_paths_metadata_and_artifact_sources(store):
    files = [{'path': r'C:\reports\한글.pdf', 'name': '한글.pdf', 'size': 123,
              'modified': '2026-01-01', 'ignored': 'x' * 100000}]
    store.remember_results(owner='owner', chat='dm', topic='a' * 32,
                           results=files, source='artifact', target='server')
    selected = context(store, '첫 번째 파일')['selected']
    assert selected['path'] == files[0]['path']
    assert selected['name'] == '한글.pdf' and selected['size'] == 123
    assert 'ignored' not in selected


def test_global_scope_cap_evicts_oldest(api, tmp_path):
    now = [0.0]
    store = api.TaskContext(tmp_path, max_scopes=2, clock=lambda: now[0])
    for topic in ['a' * 32, 'b' * 32, 'c' * 32]:
        now[0] += 1
        store.remember_results(owner='owner', chat='dm', topic=topic,
                               results=[{'path': '/file'}], source='artifact', target='server')
    assert context(store)['status'] == 'missing'
    assert context(store, '첫 번째 파일', topic='b' * 32)['status'] == 'selected'
    with sqlite3.connect(store.path) as db:
        assert db.execute('SELECT COUNT(*) FROM result_context').fetchone()[0] == 2


@pytest.mark.parametrize('field', ['owner', 'chat', 'topic'])
def test_scope_required_no_default_shared_bucket(store, field):
    scope = dict(owner='owner', chat='dm', topic='a' * 32)
    scope[field] = ''
    with pytest.raises(ValueError):
        store.build_context(**scope, text='2번')


@pytest.mark.parametrize('text,index', [('열한 번째 파일', 11), ('열두번째 거', 12),
                                       ('스무 번째 결과', 20), ('20번 결과', 20)])
def test_ordinals_through_default_result_limit(api, text, index):
    assert api.resolve_ordinal(text) == index


@pytest.mark.parametrize('options', [{'ttl_seconds': 0}, {'ttl_seconds': float('nan')},
                                    {'ttl_seconds': 86401}, {'max_results': 0},
                                    {'max_results': 101}, {'max_scopes': 1001},
                                    {'max_scopes': True}])
def test_configuration_has_hard_bounds(api, tmp_path, options):
    with pytest.raises(ValueError):
        api.TaskContext(tmp_path, **options)


def test_scope_components_do_not_collide_when_delimiters_match(store):
    store.remember_results(owner='a:b', chat='c', topic='topic', results=[{'path': '/first'}],
                           source='artifact', target='server')
    result = store.build_context(owner='a', chat='b:c', topic='topic', text='1번')
    assert result['status'] == 'missing'


def test_results_are_detached_and_new_pc_replaces_target(store):
    files = [{'path': '/old'}]
    remember(store, files)
    files[0]['path'] = '/mutated'
    assert context(store, '1번')['selected']['path'] == '/old'
    result = context(store, '1번')
    result['results'][0]['path'] = '/mutated-again'
    assert context(store, '1번')['selected']['path'] == '/old'
    store.remember_results(owner='owner', chat='dm', topic='a' * 32,
                           results=[{'path': '/other'}], source='pc_find_files', target='pc-2')
    assert context(store, '1번')['target'] == 'pc-2'


def test_expired_scopes_physically_removed_on_lookup(api, tmp_path):
    now = [0.0]
    store = api.TaskContext(tmp_path, ttl_seconds=1, clock=lambda: now[0])
    remember(store)
    now[0] = 2
    assert context(store)['status'] == 'missing'
    with sqlite3.connect(store.path) as db:
        assert db.execute('SELECT COUNT(*) FROM result_context').fetchone()[0] == 0


def test_parent_helpers_bind_existing_environment_and_actual_pc(api, tmp_path):
    env = {'OWNER_ID': 'owner', 'DAEVIS_MCP_OWNER_REQUEST': 'owner',
           'DAEVIS_MCP_CHAT_SCOPE': 'dm', 'DAEVIS_MCP_TOPIC_ID': 'a' * 32,
           'DAEVIS_MCP_CURRENT_TEXT': '두 번째 거 보내줘'}
    assert api.remember_pc_results(tmp_path, env, {'files': [{'path': '/one'}, {'path': '/two'}]},
                                   target='actual-node') == 2
    scoped = api.scoped_context(tmp_path, env)
    result = scoped.build_context()
    assert result['selected']['path'] == '/two' and result['target'] == 'actual-node'
    import json
    assert json.loads(scoped.render_context())['authorization'] is False


@pytest.mark.parametrize('field', ['OWNER_ID', 'DAEVIS_MCP_OWNER_REQUEST',
                                  'DAEVIS_MCP_CHAT_SCOPE', 'DAEVIS_MCP_TOPIC_ID'])
def test_parent_helpers_disable_missing_scope_without_creating_store(api, tmp_path, field):
    env = {'OWNER_ID': 'owner', 'DAEVIS_MCP_OWNER_REQUEST': 'owner',
           'DAEVIS_MCP_CHAT_SCOPE': 'dm', 'DAEVIS_MCP_TOPIC_ID': 'a' * 32}
    del env[field]
    assert api.scoped_context(tmp_path / 'unused', env) is None
    assert not (tmp_path / 'unused').exists()


def test_pc_helper_ignores_other_operations_and_does_not_store_errors(api, tmp_path):
    env = {'OWNER_ID': 'owner', 'DAEVIS_MCP_OWNER_REQUEST': 'owner',
           'DAEVIS_MCP_CHAT_SCOPE': 'dm', 'DAEVIS_MCP_TOPIC_ID': 'a' * 32}
    assert api.remember_pc_results(tmp_path, env, {'files': [{'path': '/one'}]},
                                   target='pc', operation='send_file') == 0
    assert api.remember_pc_results(tmp_path, env, {'error': 'failed'}, target='pc') == 0
    assert not (tmp_path / 'task_context.sqlite3').exists()


def test_content_search_keeps_its_exact_source_target_and_order(store):
    store.remember_results(owner='owner', chat='dm', topic='a' * 32,
                           source='pc_find_content', target='actual-node',
                           results=[{'path': '/first.pdf'}, {'path': '/second.pdf'}])
    result = context(store)
    assert result['source'] == 'pc_find_content'
    assert result['target'] == 'actual-node'
    assert result['selected']['path'] == '/second.pdf'


def bound_refs(api, store, text='두 번째 거 보내줘'):
    return api.ScopedContext(store, 'owner', 'dm', 'a' * 32, text)


def test_guard_fills_actual_pc_without_mutating_or_sending(api, store):
    remember(store)
    args = {'path': 'D:/docs/둘.pdf'}
    result = api.guard_pc_selection(bound_refs(api, store), args)
    assert result == {'path': 'D:/docs/둘.pdf', 'pc': 'pc-1'}
    assert args == {'path': 'D:/docs/둘.pdf'}
    assert result is not args


def test_guard_accepts_exact_selected_path_and_actual_pc(api, store):
    remember(store)
    args = {'path': 'D:/docs/둘.pdf', 'pc': 'pc-1'}
    assert api.guard_pc_selection(bound_refs(api, store), args) == args


@pytest.mark.parametrize('args', [
    {'path': 'D:/docs/one.pdf'}, {'path': 'D:/docs/둘.pdf', 'pc': 'other-pc'},
    {'path': 'D:/docs/둘.pdf', 'pc': 'friendly-label'},
    {'path': 'd:/docs/둘.pdf'}, {'path': r'D:\docs\둘.pdf'},
    {'path': 'D:/docs/둘.pdf', 'pc': ''}, {'path': 'D:/docs/둘.pdf', 'pc': None},
    {}, {'path': None},
])
def test_guard_rejects_model_path_or_pc_mismatch(api, store, args):
    remember(store)
    with pytest.raises(ValueError):
        api.guard_pc_selection(bound_refs(api, store), args)


@pytest.mark.parametrize('text,has_results', [('두 번째 거 보내줘', False),
                                            ('3번 파일 보내줘', True)])
def test_guard_denies_missing_or_out_of_range_ordinal(api, store, text, has_results):
    if has_results:
        remember(store)
    with pytest.raises(ValueError):
        api.guard_pc_selection(bound_refs(api, store, text), {'path': '/guessed', 'pc': 'pc-1'})


def test_guard_checks_expiration_at_execution_time(api, tmp_path):
    now = [0.0]
    store = api.TaskContext(tmp_path, ttl_seconds=1, clock=lambda: now[0])
    remember(store)
    refs = bound_refs(api, store)
    assert refs.build_context()['status'] == 'selected'
    now[0] = 1
    with pytest.raises(ValueError):
        api.guard_pc_selection(refs, {'path': 'D:/docs/둘.pdf', 'pc': 'pc-1'})


def test_guard_leaves_explicit_nonordinal_request_to_existing_policy(api, store):
    remember(store)
    args = {'path': '/explicit.pdf', 'pc': 'other-pc'}
    result = api.guard_pc_selection(bound_refs(api, store, '/explicit.pdf 보내줘'), args)
    assert result == args and result is not args


def test_guard_rejects_server_artifact_as_pc_selection(api, store):
    store.remember_results(owner='owner', chat='dm', topic='a' * 32, source='artifact',
                           target='server', results=[{'path': '/first'}, {'path': '/second'}])
    with pytest.raises(ValueError):
        api.guard_pc_selection(bound_refs(api, store), {'path': '/second'})


def test_guard_fails_closed_without_scoped_request(api):
    with pytest.raises(ValueError):
        api.guard_pc_selection(None, {'path': '/guessed'})
