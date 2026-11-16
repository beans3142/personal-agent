"""Headless real-DOM routine form tests; mocked host API, no network."""
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright, expect

HTML = Path(__file__).resolve().parents[1] / 'desktop/ui/index.html'


@pytest.fixture(scope='module')
def browser():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    page = browser.new_page(viewport={'width': 1100, 'height': 950})
    page.route('**/*', lambda route: route.abort())
    page.set_content(HTML.read_text(encoding='utf-8'))
    page.evaluate('''() => {
      window.sent = []; window.reply = {ok:true};
      window.pywebview = {api: {
        boot: async () => ({registered:true, settings:{rate:0}, voices:[], features:{}, pc:'Test PC'}),
        history: async () => ({items:[], more:false}),
        send: async (text, thread) => {sent.push({text,thread}); return window.reply;}
      }};
      window.dispatchEvent(new Event('pywebviewready'));
    }''')
    page.locator('#openSettings').click()
    yield page
    page.close()


def fill(page, name='수업 준비', steps='수업 폴더, 강의 문서, https://example.org 를 차례로 열어'):
    page.get_by_label('루틴 이름', exact=True).fill(name)
    page.get_by_label('실행할 단계', exact=True).fill(steps)


@pytest.mark.parametrize('label,expected', [
    ('등록 요청', '수업 준비 루틴 등록해줘: 폴더 열기\n문서 열기'),
    ('수정 요청', '수업 준비 루틴 수정해줘: 폴더 열기\n문서 열기'),
    ('삭제 요청', '수업 준비 루틴 삭제해줘'),
    ('실행', '수업 준비 실행해줘'), ('목록 보기', '루틴 목록 보여줘')])
def test_buttons_send_exact_grammar_through_chat(page, label, expected):
    fill(page, steps='폴더 열기\n문서 열기')
    page.evaluate("state.thread = 'existing-thread'")
    page.locator('#input').fill('작성 중인 채팅')
    page.get_by_role('button', name=label, exact=True).click()
    expect(page.locator('#drawer')).not_to_have_class('drawer open')
    assert page.evaluate('window.sent') == [{'text': expected, 'thread': 'existing-thread'}]
    expect(page.locator('#input')).to_have_value('작성 중인 채팅')
    assert '저장 완료' not in page.locator('body').inner_text()


@pytest.mark.parametrize('name', ['', '   ', 'x'*51, '이름\n다음', '이름\r다음', '"이름"', "'이름'", '“이름”', '‘이름’'])
def test_invalid_names_do_not_send(page, name):
    fill(page)
    # A text input normally removes line breaks; dispatch a paste to verify rejection before sanitizing.
    if '\n' in name or '\r' in name:
        page.get_by_label('루틴 이름', exact=True).evaluate('''(el, text) => {
          const event = new Event('paste', {bubbles:true, cancelable:true});
          event.clipboardData = {getData: () => text}; el.dispatchEvent(event);
        }''', name)
    else:
        page.get_by_label('루틴 이름', exact=True).fill(name)
    page.get_by_role('button', name='등록 요청', exact=True).click()
    expect(page.locator('#routineError')).not_to_be_empty()
    assert page.evaluate('window.sent') == []


@pytest.mark.parametrize('action', ['등록 요청', '수정 요청'])
def test_steps_required_and_total_request_limit(page, action):
    fill(page, steps=' ')
    page.get_by_role('button', name=action, exact=True).click()
    assert page.evaluate('window.sent') == []
    expect(page.locator('#routineError')).not_to_be_empty()
    fill(page, steps='x'*500)
    page.get_by_role('button', name=action, exact=True).click()
    expect(page.locator('#routineError')).to_contain_text('500')
    assert page.evaluate('window.sent') == []


def test_list_needs_no_name_or_steps(page):
    fill(page, name='', steps='')
    page.get_by_role('button', name='목록 보기', exact=True).click()
    assert page.evaluate('window.sent[0].text') == '루틴 목록 보여줘'


def test_queued_and_error_use_existing_send_feedback(page):
    fill(page)
    page.evaluate("state.busy = 1; window.reply = {ok:true,queued:true}")
    page.get_by_role('button', name='실행', exact=True).click()
    expect(page.locator('.toast')).to_contain_text('앞 요청이 끝나면')
    page.locator('#openSettings').click()
    page.evaluate("window.reply = {ok:false,error:'테스트 전송 실패'}")
    page.get_by_role('button', name='등록 요청', exact=True).click()
    expect(page.locator('.toast').last).to_have_text('테스트 전송 실패')
    expect(page.locator('#drawer')).to_have_class('drawer open')


def test_pending_send_prevents_duplicate_and_renders_host_response(page):
    fill(page)
    page.evaluate('''() => { window.pywebview.api.send = (text,thread) => {
      sent.push({text,thread}); return new Promise(resolve => window.finishSend=resolve);
    }; }''')
    page.get_by_role('button', name='등록 요청', exact=True).click()
    expect(page.get_by_role('button', name='등록 요청', exact=True)).to_be_disabled()
    assert len(page.evaluate('window.sent')) == 1
    page.evaluate("window.finishSend({ok:true}); window.daevis.on({kind:'started',job:'test-job',thread:'test-thread',text:sent[0].text}); window.daevis.on({kind:'answer',job:'test-job',text:'서버 응답: 등록을 거절했습니다',ok:false})")
    expect(page.locator('#col')).to_contain_text('서버 응답: 등록을 거절했습니다')
    expect(page.get_by_role('button', name='등록 요청', exact=True)).to_be_enabled()


@pytest.mark.parametrize('width,height', [(1100,950), (390,844)])
def test_layout_and_screenshots(page, width, height, tmp_path):
    page.set_viewport_size({'width':width,'height':height})
    fill(page)
    page.locator('#routineForm').scroll_into_view_if_needed()
    page.screenshot(path=str(tmp_path / f'routines-{width}.png'))
    assert page.locator('#drawer').evaluate('(el) => el.scrollWidth <= el.clientWidth')
    for label in ['등록 요청','수정 요청','삭제 요청','실행','목록 보기']:
        button = page.get_by_role('button',name=label,exact=True)
        box = button.bounding_box()
        assert box and box['x'] >= 0 and box['x'] + box['width'] <= width


def test_exact_name_and_request_length_boundaries(page):
    name = '가' * 50
    prefix = f'{name} 루틴 등록해줘: '
    fill(page, name=name, steps='단' * (500-len(prefix)))
    page.get_by_role('button', name='등록 요청', exact=True).click()
    assert len(page.evaluate('window.sent[0].text')) == 500
    page.locator('#openSettings').click()
    fill(page, name=name, steps='단' * (501-len(prefix)))
    page.get_by_role('button', name='등록 요청', exact=True).click()
    assert len(page.evaluate('window.sent')) == 1
    expect(page.locator('#routineError')).to_contain_text('500')


def test_normal_chat_send_button_and_enter_still_work(page):
    page.locator('#closeSettings').click()
    page.locator('#input').fill('일반 요청 하나')
    page.locator('#send').click()
    page.locator('#input').fill('일반 요청 둘')
    page.locator('#input').press('Enter')
    assert [item['text'] for item in page.evaluate('window.sent')] == ['일반 요청 하나', '일반 요청 둘']
    expect(page.locator('#input')).to_have_value('')


def test_host_exception_unlocks_form_without_claiming_success(page):
    fill(page)
    page.evaluate("() => { window.pywebview.api.send = async () => {throw new Error('mock transport failure')}; }")
    page.get_by_role('button', name='수정 요청', exact=True).click()
    expect(page.locator('#routineError')).to_contain_text('보내지 못했어요')
    expect(page.get_by_role('button', name='수정 요청', exact=True)).to_be_enabled()
    expect(page.locator('#drawer')).to_have_class('drawer open')
    expect(page.get_by_label('루틴 이름',exact=True)).to_have_value('수업 준비')
