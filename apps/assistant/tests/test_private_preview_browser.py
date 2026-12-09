"""Real Chromium native UI with synthetic stopped candidates; no AI execution."""
import json

import pytest
from playwright.sync_api import expect

from apps.assistant import private_preview as previews, work
from apps.assistant.models import AssistantSession
from apps.assistant.tests.test_workspace_browser import author_workspace_browser, workspace_browser  # noqa: F401
from apps.assistant.tests.private_preview_fixtures import synthetic_candidate, installed_package, trusted_install, fast_renderer  # noqa: F401
import trellum
from trellum.preview import export_preview
from trellum.testing.test_native_preview import synthetic_context


def setup_reports(old):
    ctx={'studio':old.studio,'actor':old.user,'session':old}
    one=synthetic_candidate(ctx)
    doc=json.loads(export_preview(synthetic_context()))
    doc['title']='Synthetic audience preview'
    doc['subtitle']='Synthetic preview UI · test fixture, no AI execution'
    for dataset in doc['datasets']:
        value_index=next(i for i,c in enumerate(dataset['columns']) if c['name']=='value')
        for row in dataset['rows']: row[value_index] *= 10
    two=synthetic_candidate(ctx,value=json.dumps(doc).encode())
    return ctx,one,two


def row(page,item):
    return page.locator('#privateWorkList li[data-work="'+str(item[0].pk)+'"]')


def open_navigation(page):
    toggle=page.locator('[data-console-toggle]')
    if toggle.is_visible() and toggle.get_attribute('aria-expanded') != 'true':
        toggle.click()


def open_prepared(page,item):
    open_navigation(page)
    row(page,item).locator('.assistant-work-open').click()
    page.locator('#privateReportPrepare').click()
    expect(page.locator('#privateReportCancel')).to_be_visible()
    assert previews.run_once()
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_be_visible()


def capture(page,tmp_path,name):
    path=tmp_path/name
    page.screenshot(path=str(path),full_page=False)
    return path


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('mode', [
    'current',
    pytest.param('kept', marks=pytest.mark.heavy),
    pytest.param('exact', marks=pytest.mark.heavy),
    pytest.param('second_upgrade', marks=pytest.mark.heavy),
])
def test_renderer_upgrade_on_work_reopen(author_workspace_browser, fast_renderer, installed_package, mode):
    page, base, old, turns, errors = author_workspace_browser
    ctx = {'studio': old.studio, 'actor': old.user, 'session': old}
    item = synthetic_candidate(ctx)
    original = previews.admit(item[2], idempotency_key='original', **ctx)
    assert previews.run_once()
    if mode == 'kept':
        previews.keep(original.pk, **ctx)
    # Change a file in the temporary installed package. The real resolver
    # rehashes the installation, while rendering uses the fast worker fixture.
    marker = installed_package[1] / 'trellum' / 'renderer-upgrade-test.txt'
    marker.write_text('first upgrade')
    writes = []
    def observe_prepare(route):
        writes.append(route.request.post_data_json)
        route.continue_()
    page.route('**/candidates/*/prepare', observe_prepare)
    url = base + f'/chat?conversation={old.pk}'
    work_url = url + f'&work={item[0].pk}'
    status = page.locator('#privateReportStatus')
    try:
        if mode == 'exact':
            page.goto(url)
            row(page, item).locator('details summary').click()
            row(page, item).get_by_role('button', name='Open preview v1').click()
        else:
            page.goto(work_url + ('&kept=1' if mode == 'kept' else ''))
        if mode in ('kept', 'exact'):
            expect(status).to_contain_text('The installed renderer changed.')
            assert not writes
            assert previews.Job.objects.filter(candidate=item[2]).count() == 1
            expect(page.locator('#privateReportFrame iframe')).to_have_count(0)
            if mode == 'exact':
                with page.expect_response(lambda response: response.request.method == 'POST'
                                          and response.url.endswith('/prepare')) as prepared:
                    page.locator('#privateReportPrepare').click()
                replacement_id = prepared.value.json()['id']
                page.wait_for_function("id => new URL(location.href).searchParams.get('preparation') === id", arg=replacement_id)
                assert previews.run_once()
                expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_have_text('100')
                page.reload()
                expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_have_text('100')
                assert len(writes) == 1
            return
        expect(page.locator('#privateReportCancel')).to_be_visible(timeout=15000)
        replacement = previews.Job.objects.get(candidate=item[2], state='accepted')
        assert replacement.renderer != original.renderer
        if mode == 'second_upgrade':
            page.route('**/previews/' + str(replacement.pk) + '/content',
                       lambda route: (marker.write_text('second upgrade'), route.continue_()))
        assert previews.run_once()
        if mode == 'second_upgrade':
            expect(status).to_contain_text('The installed renderer changed.')
            assert not previews.Job.objects.filter(candidate=item[2], state='accepted').exists()
        else:
            expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_have_text('100')
            assert previews.deliver(replacement.pk, **ctx)['revision'] == str(item[1].pk)
            assert page.url == work_url
        assert [data['replace_preparation'] for data in writes] == [str(original.pk)]
        assert errors == [] and turns == []
    finally:
        marker.unlink(missing_ok=True)


@pytest.mark.django_db(transaction=True)
def test_two_native_reports_keep_reopen_inline_and_opaque_frame(author_workspace_browser,fast_renderer,tmp_path,settings):
    page,base,old,turns,errors=author_workspace_browser
    settings.CSP_REPORT_ONLY=False  # inherited parent CSP must work when enforced
    ctx,one,two=setup_reports(old)
    outbound=[]
    page.route('https://invalid.example/**',lambda route:(outbound.append(route.request.url),route.abort()))
    page.goto(base+f'/chat?conversation={old.pk}')
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    expect(page.locator('#privateWorkList li')).to_have_count(2)
    open_prepared(page,one)
    native=page.frame_locator('#privateReportFrame iframe')
    expect(native.locator('.fw-kpi-value')).to_have_text('100')
    native.locator('.ss-main').click()
    native.locator('.ss-option').filter(has_text='A').filter(has_not_text='B').click()
    expect(native.locator('.fw-kpi-value')).to_have_text('40')
    expect(native.locator('.fw-data-table tbody tr')).to_have_count(2)
    page.keyboard.press('Escape')
    native.locator('.fw-table-search').fill('alpha')
    expect(native.locator('.fw-data-table tbody tr')).to_have_count(1)
    native.locator('.fw-table-search').fill('')
    native.locator('th').filter(has_text='value').click()
    expect(native.locator('tbody tr').first.locator('td').nth(2)).to_have_text('30')
    page.locator('#privateReportChat').click()
    page.locator('#assistantInput').fill('Draft stays beside the report')
    page.locator('#privateOverlayClose').click()
    page.locator('#privateReportKeep').click()
    expect(page.locator('#privateReportKeep')).to_have_text('Kept this version')
    expect(page.locator('#privateReportVersion')).to_contain_text('Kept v1 stays pinned')
    one[0].refresh_from_db(); assert one[0].kept_revision_id==one[1].pk and one[0].kept_preview_id
    later=work.append_revision(one[0],parent_revision=one[1],files=[{'path':'report.py','content':'# revised synthetic source'}],**ctx)
    open_prepared(page,two)
    expect(native.locator('.fw-kpi-value')).to_have_text('1.0k')
    expect(page.locator('#privateReportTabs [role=tab]')).to_have_count(2)
    expect(page.locator('#privateReportTabs')).to_contain_text('Synthetic revenue preview')
    expect(page.locator('#privateReportTabs')).to_contain_text('Synthetic audience preview')
    row(page,one).locator('.assistant-work-open').click()
    expect(page.locator('#privateReportFrame iframe[title*="Synthetic revenue preview"]')).to_be_visible(timeout=15000)
    expect(page.locator('#privateReportFrame iframe')).to_have_count(1, timeout=15000)
    expect(native.locator('.fw-kpi-value')).to_have_text('40')
    expect(page.locator('#assistantInput')).to_have_value('Draft stays beside the report')
    iframe=page.locator('#privateReportFrame iframe')
    expect(iframe).to_have_attribute('sandbox','allow-scripts')
    frame=iframe.element_handle().content_frame()
    assert frame.evaluate("() => { try { return parent.document.body.tagName; } catch(e) { return e.name; } }")=='SecurityError'
    assert frame.evaluate("() => { try { top.location='/escaped'; return 'bad'; } catch(e) { return e.name; } }")=='SecurityError'
    assert frame.evaluate("window.open('https://invalid.example/blocked') === null")
    assert frame.evaluate("async () => { try { await fetch('https://invalid.example/leak');return false; } catch(e){return true;} }")
    assert frame.evaluate("() => { const s=document.createElement('script');s.textContent='window.injected=true';document.body.append(s);return !window.injected; }")
    popups=[];page.context.on('page',lambda p:popups.append(p))
    native.locator('.trellum-source a').click()
    assert not popups and frame.url=='about:srcdoc'
    assert native.locator('img,script[src],iframe,object,embed').count()==0
    assert frame.evaluate('window.pwned') is None
    expect(page.locator('#privateReportSource')).to_have_attribute('href',f'https://github.com/trellumhq/trellum/tree/v{trellum.__version__}')
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    frame.evaluate('scrollTo(0,0)')
    capture(page,tmp_path,'synthetic-private-report-desktop-1600x900.png')
    page.locator('#privateReportClose').click()
    expect(iframe).to_be_hidden()
    expect(page.locator('#assistantInput')).to_have_value('Draft stays beside the report')
    page.locator('#assistantInput').fill('Compare regions')
    page.locator('#assistantSend').click()
    expect(page.locator('.assistant-source-table td').last).to_have_text('42')
    assert page.locator('.assistant-source-table button').count()==0
    assert page.locator('#privateReportPane').is_hidden()
    page.reload()
    expect(page.locator('.assistant-source-table td').last).to_have_text('42')
    expect(row(page,one).locator('.assistant-work-badge')).to_have_text('Changed')
    with page.expect_request(lambda r:r.url.endswith('/content')):
        row(page,one).locator('.assistant-work-open').click()
    expect(page.locator('#privateReportFrame iframe[title*="Synthetic revenue preview"]')).to_be_visible(timeout=15000)
    expect(page.locator('#privateReportFrame iframe')).to_have_count(1, timeout=15000)
    expect(native.locator('.fw-kpi-value')).to_have_text('40')
    expect(page.locator('#privateReportKeep')).to_have_text('Kept this version')
    one[0].refresh_from_db();assert one[0].kept_revision_id != later.pk
    rendered=iframe.element_handle()
    page.once('dialog',lambda dialog:dialog.accept())
    row(page,two).locator('details summary').click()
    row(page,two).get_by_role('button',name='Discard',exact=True).click()
    expect(row(page,two)).to_have_count(0)
    expect(native.locator('.fw-kpi-value')).to_have_text('40')
    assert rendered.evaluate('(element) => element.isConnected')
    expect(page.locator('#privateReportTabs [role=tab]')).to_have_count(1)
    assert errors==[] and turns==['Compare regions'] and outbound==[]


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_mobile_real_installed_renderer_drafts_and_discard(author_workspace_browser,trusted_install,tmp_path):
    page,base,old,turns,errors=author_workspace_browser
    page.set_viewport_size({'width':390,'height':844})
    ctx,one,two=setup_reports(old)
    page.goto(base+f'/chat?conversation={old.pk}')
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    page.locator('#assistantInput').fill('A mobile draft')
    open_prepared(page,one)
    expect(page.locator('#privateReportPane')).to_be_visible()
    assert page.locator('[data-assistant-mount]').is_hidden()
    expect(page.frame_locator('iframe').locator('.fw-kpi-value')).to_have_text('100')
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    capture(page,tmp_path,'synthetic-private-report-mobile-390x844.png')
    open_navigation(page)
    page.locator('#privateChatView').click()
    expect(page.locator('#assistantInput')).to_have_value('A mobile draft')
    assert page.locator('#assistantPanel').evaluate('n=>getComputedStyle(n).animationName')=='none'
    assert page.locator('iframe').count()==0
    capture(page,tmp_path,'synthetic-private-chat-mobile-390x844.png')
    open_navigation(page)
    row(page,one).locator('.assistant-work-open').click()
    expect(page.frame_locator('iframe').locator('.fw-kpi-value')).to_have_text('100')
    page.locator('#privateReportKeep').click()
    expect(page.locator('#privateReportKeep')).to_have_text('Kept this version')
    open_navigation(page)
    page.locator('#privateChatView').click()
    open_navigation(page)
    row(page,one).locator('summary').click()
    page.once('dialog',lambda d:d.dismiss()); row(page,one).get_by_role('button',name='Discard',exact=True).click()
    assert one[0].__class__.objects.filter(pk=one[0].pk).exists()
    row(page,one).locator('summary').click()
    page.once('dialog',lambda d:d.accept()); row(page,one).get_by_role('button',name='Discard',exact=True).click()
    expect(row(page,one)).to_have_count(0)
    page.locator('[data-console-close]').click()
    expect(page.locator('#assistantInput')).to_have_value('A mobile draft')
    assert not one[0].__class__.objects.filter(pk=one[0].pk).exists()
    assert errors==[] and turns==[]


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_late_payload_chat_switch_and_navigation_clear_frame(author_workspace_browser,fast_renderer):
    page,base,old,turns,errors=author_workspace_browser
    ctx,one,two=setup_reports(old)
    job=previews.admit(one[2],idempotency_key='ready',**ctx);assert previews.run_once()
    page.goto(base+f'/chat?conversation={old.pk}')
    held=[]
    page.route('**/previews/*/content',lambda route:held.append(route))
    with page.expect_request(lambda r:r.url.endswith('/content')):
        row(page,one).locator('.assistant-work-open').click()
    expect(page.locator('[data-console-loading]')).to_contain_text('Loading')
    page.locator('#chatNew').click()
    expect(page.locator('#privateReportPane')).to_be_hidden()
    assert held
    held.pop().fulfill(json=previews.deliver(job.pk,**ctx))
    expect(page.locator('#privateReportFrame iframe')).to_have_count(0)
    assert 'Synthetic revenue' not in page.locator('#privateReportTabs').inner_text()
    page.unroute('**/previews/*/content')
    page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]').click()
    row(page,one).locator('.assistant-work-open').click()
    expect(page.locator('#privateReportFrame iframe')).to_have_count(1)
    page.locator('#privateReportFrame iframe').evaluate("n=>{window.removedFrame=n;}")
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
    assert page.locator('#privateReportFrame iframe').count()==0
    assert page.evaluate('!window.removedFrame.hasAttribute("srcdoc")')
    assert not page.evaluate("Object.keys(localStorage).concat(Object.keys(sessionStorage)).some(k=>k.includes('preview'))")


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_current_account_rejection_clears_frame_and_draft(author_workspace_browser,fast_renderer,login,other_viewer):
    page,base,old,turns,errors=author_workspace_browser
    ctx,one,two=setup_reports(old)
    job=previews.admit(one[2],idempotency_key='ready',**ctx);assert previews.run_once()
    page.goto(base+f'/chat?conversation={old.pk}')
    row(page,one).locator('.assistant-work-open').click()
    expect(page.locator('#privateReportFrame iframe')).to_have_count(1)
    page.locator('#privateReportChat').click()
    page.locator('#assistantInput').fill('Private draft of the original account')
    page.locator('#privateOverlayClose').click()
    client=login(other_viewer)
    page.context.add_cookies([{'name':name,'value':cookie.value,'url':base.split('/s/')[0]}
                             for name,cookie in client.cookies.items()])
    page.locator('#privateReportKeep').click()
    expect(page.locator('#privateReportFrame iframe')).to_have_count(0)
    expect(page.locator('#assistantInput')).to_have_value('')
    expect(page.locator('#assistantInput')).to_be_disabled()
    expect(page.locator('#privateWorkList')).to_be_empty()
    expect(page.locator('#chatHistoryList')).to_be_empty()
    one[0].refresh_from_db();assert one[0].kept_revision_id is None


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_unconfirmed_keep_is_not_replayed_and_preserves_draft(author_workspace_browser,fast_renderer):
    page,base,old,turns,errors=author_workspace_browser
    ctx,one,two=setup_reports(old)
    job=previews.admit(one[2],idempotency_key='ready',**ctx);assert previews.run_once()
    page.goto(base+f'/chat?conversation={old.pk}')
    row(page,one).locator('.assistant-work-open').click()
    expect(page.locator('#privateReportFrame iframe')).to_have_count(1)
    page.locator('#privateReportChat').click()
    page.locator('#assistantInput').fill('Draft beside an unconfirmed save')
    page.locator('#privateOverlayClose').click()
    writes=[]
    def unknown(route):
        writes.append(route.request.url)
        previews.keep(job.pk,**ctx)  # commit happened, transport outcome lost
        route.abort('failed')
    page.route('**/previews/*/keep',unknown)
    page.locator('#privateReportKeep').click()
    expect(page.locator('#privateReportStatus')).to_contain_text('Outcome unconfirmed')
    expect(page.locator('#assistantInput')).to_have_value('Draft beside an unconfirmed save')
    assert len(writes)==1
    page.locator('#privateReportClose').click()
    row(page,one).locator('.assistant-work-open').click()
    expect(page.locator('#privateReportKeep')).to_have_text('Kept this version')
    assert len(writes)==1
