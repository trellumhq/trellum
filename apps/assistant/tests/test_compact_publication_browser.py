"""Real workspace and controls; new publication HTTP handlers are isolated seams.

These checks do not establish Git dispatch, worker or activation correctness.
"""
import os
from pathlib import Path
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from apps.assistant import private_preview as previews, work
from apps.assistant.tests.private_preview_fixtures import (  # noqa: F401
    fast_renderer, installed_package, trusted_install, synthetic_candidate,
)
from apps.assistant.tests.test_private_preview_browser import setup_reports, open_prepared
from apps.assistant.tests.test_source_review import FILES
from apps.assistant.tests.test_workspace_browser import (  # noqa: F401
    ensure_work_overview, open_publication_review, workspace_browser,
)
from apps.orgs.models import PermissionGroupGrant
from apps.studios.models import StudioMembership

NOTICE = ('Publishing saves the report files to the studio’s repository and makes the '
          'report available to your chosen portal audience. Everyone with repository '
          'access can read the saved files and any included data, regardless of portal '
          'access. Your chat stays private.')


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('mobile', [False, pytest.param(True, marks=pytest.mark.heavy)])
def test_compact_publication_approval_access_and_lost_response(workspace_browser, mobile, make_group, settings, fast_renderer, tmp_path):
    page, base, chat, turns, errors = workspace_browser
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    StudioMembership.objects.filter(user=chat.user, studio=chat.studio).update(role='admin')
    chat.studio.default_report_audience = 'studio'
    chat.studio.save(update_fields=['default_report_audience'])
    finance = PermissionGroupGrant.objects.create(group=make_group('Finance'), studio=chat.studio,
                                                  role='viewer', viewer_scope='selected')
    PermissionGroupGrant.objects.create(group=make_group('Sales'), studio=chat.studio,
                                        role='viewer', viewer_scope='selected')
    # Plain LAN review origins expose getRandomValues but not randomUUID.
    page.add_init_script("Object.defineProperty(crypto, 'randomUUID', {value: undefined});")
    source, revision = work.create_work(files=FILES, studio=chat.studio, actor=chat.user, session=chat)
    ctx = {'studio': chat.studio, 'actor': chat.user, 'session': chat}
    _, _, candidate = synthetic_candidate(ctx, revision=revision, title='Regional sales')
    preview = previews.admit(candidate, idempotency_key='publication-browser', **ctx)
    assert previews.run_once()
    review_id = str(uuid4())
    selected = {'audience': 'private', 'grants': []}
    writes, reads, file_reads = [], [], []
    state = {'operation': None, 'available': True, 'latest': None}
    api = base + f'/api/assistant/sessions/{chat.pk}'
    summary = {'id': review_id, 'digest': 'synthetic-bound-digest', 'revision': str(revision.pk),
               'latest_revision': str(revision.pk), 'audience': 'private', 'audience_grants': [],
               'status': 'ready', 'files': [{'path': f['path']} for f in FILES]}

    def seam(route):
        path = route.request.url.split(api, 1)[-1].split('?', 1)[0]
        if path.endswith('/publication-flow'):
            route.fulfill(json={'operation': state['operation']})
        elif path.endswith('/review-status'):
            route.fulfill(json={'latest_revision': str(revision.pk), 'latest_review': state['latest'],
                                'operation_ids': [state['review_operation']] if state.get('review_operation') else [],
                                'publication_operation_id': None})
        elif path.endswith('/review') and route.request.method == 'POST':
            data = route.request.post_data_json
            writes.append(('check', data)); selected.update(data['audience'])
            summary.update(audience=selected['audience'], audience_grants=[int(pk) for pk in selected['grants']])
            state['latest'] = review_id
            state['review_operation'] = data['operation_id']
            route.fulfill(status=202, json={'operation_id': data['operation_id'], 'state': 'pending'})
        elif path.startswith('/review-operations/'):
            if path.endswith('/cancel'):
                writes.append(('cancel-check', route.request.post_data_json)); route.fulfill(json={'state': 'cancelled'})
            else:
                route.fulfill(json={'operation_id': path.rsplit('/', 1)[-1], 'state': 'pending' if state.get('pending') else 'done',
                                    'review_id': None if state.get('pending') else review_id,
                                    'audience': summary['audience'], 'audience_grants': summary['audience_grants']})
        elif path == '/reviews/' + review_id:
            if state.pop('expired_read', False):
                route.fulfill(status=409, json={'error': 'This private review expired.'})
            else:
                route.fulfill(json=summary)
        elif path.endswith('/disclosure'):
            route.fulfill(json={'review_id': review_id, 'digest': summary['digest'], 'policy': 'synthetic-save-and-activate',
                                'notice': NOTICE, 'destination': 'studio/reports', 'branch': 'main', 'path': 'reports/fresh',
                                'audience': {'audience': selected['audience'], 'grants': [int(pk) for pk in selected['grants']]},
                                'expires_at': '2099-01-01T00:00:00Z', 'approval_token': 'synthetic-token',
                                'dispatch_available': state['available'], 'reason': 'Ask a studio administrator to set up publishing.',
                                'publish_url': api + '/reviews/' + review_id + '/publish-report'})
        elif '/files/' in path:
            file_reads.append(path); route.fulfill(json={'source': '# Optional exact source', 'view_token': 'never-consent'})
        elif path.endswith('/publish-report'):
            data = route.request.post_data_json; writes.append(('publish', data))
            assert set(data) == {'operation_id', 'approval_token', 'acknowledged', 'policy'}
            state['operation'] = {'operation_id': data['operation_id'], 'review_id': review_id, 'work': str(source.pk),
                                  'state': 'publishing', 'repository_saved': False, 'live': False, 'cancel_requested': False}
            route.abort('failed')  # Unknown admission: reconcile exactly this operation.
        elif path.startswith('/publication-flows/'):
            reads.append(path)
            if path.endswith('/cancel'):
                writes.append(('cancel', route.request.post_data_json)); state['operation'].update(cancel_requested=True)
            route.fulfill(json=state['operation'])
        else:
            route.continue_()

    page.route('**/api/assistant/sessions/' + str(chat.pk) + '/**', seam)
    page.goto(base + f'/chat?conversation={chat.pk}')
    page.locator('#assistantInput').fill('Keep this unsent chat draft')
    artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', str(tmp_path))); artifacts.mkdir(parents=True, exist_ok=True)
    if mobile:
        page.set_viewport_size({'width': 390, 'height': 844})
    size = 'phone' if mobile else 'desktop'
    page.screenshot(path=str(artifacts / f'base-shell-{size}.png'))
    item = page.locator(f'#privateWorkList li[data-work="{source.pk}"]')
    ensure_work_overview(page)
    item.locator('.assistant-work-open').click()
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_be_visible()
    page.locator('#privateReportFrame iframe').evaluate('n => { window.retainedFrame = n; }')
    page.locator('#publicationReviewOpen').click()
    ensure_work_overview(page, opened=False)
    expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.')
    expect(page.locator('#compactAccessSummary')).to_have_text('Studio viewers')
    expect(page.locator('#compactNotice')).to_have_text(NOTICE)
    expect(page.locator('#compactReportName')).to_have_text('Regional sales')
    expect(page.locator('.assistant-report-toolbar').first).to_be_hidden()
    expect(page.locator('#privateReportFrame')).to_be_hidden()
    expect(page.locator('#compactPublish')).to_be_disabled()
    assert not page.locator('#compactTechnical').evaluate('(n) => n.open')
    assert file_reads == []
    page.locator('#compactApproval').check()
    page.locator('#compactChange').click()
    # Deliberately deliver one obsolete body even after its fetch was aborted.
    page.evaluate("""() => {
      const original = window.fetch; let delay = true;
      window.fetch = (url, options) => {
        if (delay && String(url).endsWith('/disclosure')) {
          delay = false; const copy = {...options}; delete copy.signal;
          return original(url, copy).then(response => new Promise(resolve => {
            window.releaseOlder = () => resolve(response);
          }));
        }
        return original(url, options);
      };
    }""")
    page.locator('input[name=compactAccess][value=private]').check()
    page.wait_for_function('!!window.releaseOlder')
    page.locator('input[name=compactAccess][value=studio]').check()
    expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.')
    page.evaluate('window.releaseOlder()')
    expect(page.locator('#compactAccessSummary')).to_have_text('Studio viewers')
    expect(page.locator('#compactNotice')).to_have_text(NOTICE)
    page.locator('input[name=compactAccess][value=private]').check()
    expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.')
    expect(page.locator('#compactApproval')).not_to_be_checked()
    expect(page.locator('#compactAccessSummary')).to_have_text('Restricted')
    # Use the shared picker by its accessible label, independent of its styling.
    page.locator('#compactGroups').get_by_role('button', name='Add existing groups', exact=False).first.click()
    page.locator('#compactGroups').get_by_role('checkbox', name='Finance', exact=False).check()
    expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.')
    expect(page.locator('#compactAccessSummary')).to_contain_text('1 selected group')
    search = page.locator('#compactGroups input[type=search]')
    search.fill('Sales')
    expect(page.locator('#compactAccessSummary')).to_contain_text('1 selected group')
    search.fill('')
    expect(page.locator('#compactGroups').get_by_role('checkbox', name='Finance', exact=False)).to_be_checked()
    page.keyboard.press('Escape')
    page.locator('#compactChange').click()
    # Reopening a pending check retains its Restricted audience, even when
    # the studio default is Studio viewers. No second check is submitted.
    state.update(pending=True, latest=None)
    checks_before = len([entry for entry in writes if entry[0] == 'check'])
    page.locator('#compactBack').click()
    page.locator('#publicationReviewOpen').click()
    expect(page.locator('#compactStatus')).to_have_text('Checking the report and its destination…')
    expect(page.locator('#compactAccessSummary')).to_have_text('Restricted · 1 selected group')
    state.update(pending=False, latest=review_id)
    expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.')
    assert len([entry for entry in writes if entry[0] == 'check']) == checks_before
    for theme in ['light', 'dark']:
        page.evaluate("theme => { localStorage.setItem('mgmt-theme', theme); document.documentElement.dataset.theme = theme; document.querySelector('[data-console-shell]').dataset.consoleTheme=theme; }", theme)
        page.locator('#compactHeading').scroll_into_view_if_needed()
        page.screenshot(path=str(artifacts / f'compact-{size}-{theme}.png'), animations='disabled')
        page.locator('#compactPublication').screenshot(path=str(artifacts / f'form-{size}-{theme}.png'), animations='disabled')
        assert page.locator('#compactPublication').evaluate('(n) => n.scrollWidth <= n.clientWidth')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.locator('#compactBack').scroll_into_view_if_needed()
        page.screenshot(path=str(artifacts / f'compact-footer-{size}-{theme}.png'), animations='disabled')
        assert page.locator('#compactPublish').bounding_box()['height'] >= 44
        assert page.locator('#compactBack').bounding_box()['height'] >= 44
    # Expired read-only review recovers automatically with the same audience,
    # while prior approval is cleared. No publication has been admitted.
    page.locator('#compactApproval').check()
    checks_before = len([entry for entry in writes if entry[0] == 'check'])
    state['expired_read'] = True
    page.locator('#compactBack').click()
    page.locator('#publicationReviewOpen').click()
    expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.')
    assert len([entry for entry in writes if entry[0] == 'check']) == checks_before + 1
    expect(page.locator('#compactApproval')).not_to_be_checked()
    page.locator('#compactChange').click()
    page.locator('#compactGroups').get_by_role('button', name='Add existing groups', exact=False).first.click()
    expect(page.locator('#compactGroups').get_by_role('checkbox', name='Finance', exact=False)).to_be_checked()
    page.keyboard.press('Escape')
    page.locator('#compactChange').click()
    page.locator('#compactApproval').focus()
    page.keyboard.press('Space')
    expect(page.locator('#compactPublish')).to_be_enabled()
    assert file_reads == []
    # The real, authorized native frame survives approval, polling and Back.
    page.locator('#compactPublish').evaluate('(n) => { n.click(); n.click(); }')
    expect(page.locator('#compactStatus')).to_have_text('Saving report files…', timeout=10000)
    assert len([w for w in writes if w[0] == 'publish']) == 1
    assert selected == {'audience': 'private', 'grants': [str(finance.pk)]}
    assert reads and all(state['operation']['operation_id'] in path for path in reads)
    page.locator('#compactCancel').click()
    expect(page.locator('#compactStatus')).to_contain_text('Stop requested')
    expect(page.locator('#compactCancelHelp')).to_contain_text('cannot undo')
    state['operation'].update(state='saved', repository_saved=True)
    expect(page.locator('#compactStatus')).to_have_text('Saved, but not available in the portal. Stop requested; already-saved files cannot be undone.', timeout=10000)
    assert page.evaluate("window.retainedFrame === document.querySelector('#privateReportFrame iframe')")
    expect(page.locator('#assistantInput')).to_have_value('Keep this unsent chat draft')
    with page.expect_response(lambda response: response.url.endswith('/previews/' + str(preview.pk))):
        page.locator('#compactBack').click()
    assert page.evaluate("window.retainedFrame === document.querySelector('#privateReportFrame iframe')")
    expect(page.locator('#privateReportFrame')).to_be_visible()
    page.locator('#publicationReviewOpen').click()
    expect(page.locator('#compactStatus')).to_contain_text('Saved, but not available')
    # Fresh tab has no session storage but discovers server-owned durable work.
    page.evaluate('sessionStorage.clear()')
    page.reload()
    expect(page.locator('#publicationReviewOpen')).to_be_visible()
    page.locator('#publicationReviewOpen').click()
    expect(page.locator('#compactStatus')).to_contain_text('Saved, but not available')
    state['operation'].update(state='succeeded', live=True, cancel_requested=False,
                              availability={'report_url': base + '/reports/synthetic'})
    page.locator('#compactBack').click(); page.locator('#publicationReviewOpen').click()
    expect(page.locator('#compactStatus')).to_have_text('Report published')
    state['operation'].update(state='expired', live=False, repository_saved=False)
    page.locator('#compactBack').click(); page.locator('#publicationReviewOpen').click()
    expect(page.locator('#compactCheck')).to_be_visible()
    page.locator('#compactCheck').click()
    expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.')
    expect(page.locator('#compactApproval')).not_to_be_checked()
    page.locator('#compactBack').click()
    ensure_work_overview(page)
    page.locator('#privateChatView').click()
    # Existing private access must survive a studio default and developer metadata.
    state['operation'] = None; state['available'] = False
    StudioMembership.objects.filter(user=chat.user, studio=chat.studio).update(role='developer')
    selected.update(audience='private', grants=[str(finance.pk)])
    summary.update(audience='private', audience_grants=[finance.pk])
    page.evaluate('sessionStorage.clear()')
    open_publication_review(page, item)
    expect(page.locator('#compactStatus')).to_have_text('Ask a studio administrator to set up publishing.')
    expect(page.locator('#compactAccessSummary')).to_contain_text('Restricted')
    expect(page.locator('#compactApproval')).to_be_disabled()
    page.locator('#compactChange').click()
    expect(page.locator('#compactGroups')).to_be_hidden()
    expect(page.locator('#compactGroups input')).to_have_count(0)
    assert not page.locator('#compactPublication a:visible').count()
    assert selected == {'audience': 'private', 'grants': [str(finance.pk)]}
    page.screenshot(path=str(artifacts / f'compact-unavailable-{size}.png'))
    # Account changes between readiness and click fail closed in the browser too.
    state['available'] = True
    page.locator('#compactBack').click(); page.locator('#publicationReviewOpen').click()
    expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.')
    page.locator('#compactApproval').check()
    before = len([w for w in writes if w[0] == 'publish'])
    page.locator('[data-assistant-workspace]').evaluate("n => n.dataset.assistantUser = 'changed-actor'")
    page.locator('#compactPublish').evaluate('(n) => n.click()')
    expect(page.locator('#compactPublish')).to_be_disabled()
    assert len([w for w in writes if w[0] == 'publish']) == before
    assert turns == [] and errors == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('denied_at', [
    'publish',
    pytest.param('disclosure', marks=pytest.mark.heavy),
    pytest.param('flow', marks=pytest.mark.heavy),
])
def test_publication_authorization_failure_erases_private_content(workspace_browser, fast_renderer, denied_at):
    page, base, chat, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=chat.user, studio=chat.studio).update(role='developer')
    ctx = {'studio': chat.studio, 'actor': chat.user, 'session': chat}
    source, revision, candidate = synthetic_candidate(ctx)
    previews.admit(candidate, idempotency_key='publication-denial', **ctx)
    assert previews.run_once()
    api = base + f'/api/assistant/sessions/{chat.pk}'
    review_id, operation_id = str(uuid4()), str(uuid4())
    summary = {'id': review_id, 'digest': 'synthetic-bound-digest', 'revision': str(revision.pk),
               'latest_revision': str(revision.pk), 'audience': 'private', 'audience_grants': [],
               'status': 'ready', 'files': []}
    writes = []

    def seam(route):
        path = route.request.url.split(api, 1)[-1].split('?', 1)[0]
        if path.endswith('/publication-flow'):
            route.fulfill(json={'operation': {'operation_id': operation_id, 'state': 'publishing',
                                            'repository_saved': False, 'live': False} if denied_at == 'flow' else None})
        elif path.endswith('/review-status'):
            route.fulfill(json={'latest_revision': str(revision.pk), 'latest_review': review_id})
        elif path == '/reviews/' + review_id:
            route.fulfill(json=summary)
        elif path.endswith('/disclosure') and denied_at != 'disclosure':
            route.fulfill(json={'review_id': review_id, 'digest': summary['digest'], 'policy': 'synthetic-save-and-activate',
                                'notice': NOTICE, 'destination': 'studio/reports', 'branch': 'main', 'path': 'reports/fresh',
                                'audience': {'audience': 'private', 'grants': []}, 'expires_at': '2099-01-01T00:00:00Z',
                                'approval_token': 'synthetic-token', 'dispatch_available': True,
                                'publish_url': api + '/reviews/' + review_id + '/publish-report'})
        elif path.endswith(('/disclosure', '/publish-report')) or path.startswith('/publication-flows/'):
            if route.request.method == 'POST':
                writes.append(path)
            route.fulfill(status=403, json={'error': 'Current access refused.'})
        else:
            route.continue_()

    page.route('**/api/assistant/sessions/' + str(chat.pk) + '/**', seam)
    page.goto(base + f'/chat?conversation={chat.pk}')
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    page.locator('#assistantInput').fill('Private unsent draft')
    item = page.locator(f'#privateWorkList li[data-work="{source.pk}"]')
    item.locator('.assistant-work-open').click()
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_be_visible()
    page.locator('#publicationReviewOpen').click()
    if denied_at == 'publish':
        expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.')
        page.locator('#compactApproval').check()
        page.locator('#compactPublish').click()
    expect(page.locator('#chatStatus')).to_have_text('Private work is unavailable with your current permissions.')
    expect(page.locator('#privateReportFrame iframe')).to_have_count(0)
    expect(page.locator('#assistantMessages')).to_be_empty()
    expect(page.locator('#assistantInput')).to_have_value('')
    expect(page.locator('#assistantInput')).to_be_disabled()
    expect(page.locator('#compactPublication')).to_be_hidden()
    expect(page.locator('#privateWorkList li')).to_have_count(0)
    assert len(writes) == (1 if denied_at == 'publish' else 0)
    assert turns == [] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_compact_status_timeout_ignores_late_body_without_replaying(workspace_browser):
    """Real request deadlines remain abortable under the shared read poller."""
    page, base, chat, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=chat.user, studio=chat.studio).update(role='developer')
    source, _ = work.create_work(files=FILES, studio=chat.studio, actor=chat.user, session=chat)
    operation = {'operation_id': str(uuid4()), 'review_id': str(uuid4()), 'work': str(source.pk),
                 'state': 'publishing', 'repository_saved': False, 'live': False}
    api = base + f'/api/assistant/sessions/{chat.pk}'
    page.route(api + '/work/' + str(source.pk) + '/publication-flow',
               lambda route: route.fulfill(json={'operation': operation}))
    page.route(api + '/publication-flows/' + operation['operation_id'],
               lambda route: route.fulfill(json=operation))
    posts = []
    page.on('request', lambda request: posts.append(request.url) if request.method == 'POST' else None)
    page.goto(base + f'/chat?conversation={chat.pk}')
    item = page.locator(f'#privateWorkList li[data-work="{source.pk}"]')
    expect(item).to_be_visible()
    page.evaluate("""() => {
      const timeout = window.setTimeout, fetch = window.fetch;
      window.setTimeout = (fn, ms, ...args) => timeout(fn, ms === 15000 ? 1000 : ms, ...args);
      window.fetch = (url, options) => {
        if (String(url).includes('/publication-flows/') && !window.latePublication) {
          return new Promise(resolve => { window.latePublication = resolve; });
        }
        return fetch(url, options);
      };
    }""")
    open_publication_review(page, item)
    expect(page.locator('#compactStatus')).to_contain_text('Publication outcome unconfirmed')
    page.evaluate('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
    assert errors == []
    page.evaluate("""async operation => {
      window.latePublication(new Response(JSON.stringify({...operation, state: 'succeeded', live: true})));
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }""", operation)
    expect(page.locator('#compactStatus')).not_to_have_text('Report published')
    expect(page.locator('#compactStatus')).to_have_text('Saving report files…')
    assert posts == [] and turns == [] and errors == []


@pytest.mark.django_db(transaction=True)
def test_missing_combined_handlers_never_start_legacy_publication(workspace_browser, tmp_path):
    """Explicitly simulate absent adapters even though this checkout has handlers."""
    page, base, chat, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=chat.user, studio=chat.studio).update(role='developer')
    source, _ = work.create_work(files=FILES, studio=chat.studio, actor=chat.user, session=chat)
    posts = []
    page.route('**/work/*/publication-flow', lambda route: route.fulfill(status=404, content_type='text/html', body='<h1>Not found</h1>'))
    page.on('request', lambda request: posts.append(request.url) if request.method == 'POST' else None)
    page.goto(base + f'/chat?conversation={chat.pk}')
    page.locator('#assistantInput').fill('Draft remains while publishing is unavailable')
    open_publication_review(page, page.locator(f'#privateWorkList li[data-work="{source.pk}"]'))
    expect(page.locator('#compactStatus')).to_have_text('Publishing is not set up yet. Your report and chat are kept.')
    expect(page.locator('#compactApproval')).to_be_disabled()
    expect(page.locator('#compactPublish')).to_be_disabled()
    assert not any(url.endswith(('/review', '/publish', '/publish-report')) for url in posts)
    expect(page.locator('#compactFiles button')).to_have_count(0)
    artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', str(tmp_path))); artifacts.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(artifacts / 'compact-missing-handlers.png'))
    page.locator('#compactBack').click()
    expect(page.locator('#assistantInput')).to_have_value('Draft remains while publishing is unavailable')
    assert turns == [] and errors == []


@pytest.mark.django_db(transaction=True)
def test_publication_back_restores_the_authorized_native_frame_and_filters(workspace_browser, fast_renderer):
    page, base, chat, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=chat.user, studio=chat.studio).update(role='developer')
    _, first, _ = setup_reports(chat)
    page.goto(base + f'/chat?conversation={chat.pk}')
    open_prepared(page, first)
    native = page.frame_locator('#privateReportFrame iframe')
    native.locator('.ss-main').click()
    native.locator('.ss-option').filter(has_text='A').filter(has_not_text='B').click()
    expect(native.locator('.fw-kpi-value')).to_have_text('40')
    page.keyboard.press('Escape')
    native.locator('.fw-table-search').fill('alpha')
    expect(native.locator('.fw-data-table tbody tr')).to_have_count(1)
    frame = page.locator('#privateReportFrame iframe').element_handle()
    page.locator('#privateReportChat').click()
    page.locator('#assistantInput').fill('Keep this report question')
    page.locator('#publicationReviewOpen').click()
    expect(page.locator('#compactReportName')).to_have_text('Synthetic revenue preview')
    expect(page.locator('#privateReportFrame')).to_be_hidden()
    expect(page.locator('[data-assistant-mount]')).to_be_hidden()
    assert frame.evaluate('(node) => node.isConnected')
    with page.expect_response(lambda response: '/previews/' in response.url and not response.url.endswith('/content')):
        page.locator('#compactBack').click()
    assert frame.evaluate('(node) => node === document.querySelector("#privateReportFrame iframe")')
    expect(native.locator('.fw-kpi-value')).to_have_text('40')
    expect(native.locator('.fw-table-search')).to_have_value('alpha')
    expect(native.locator('.fw-data-table tbody tr')).to_have_count(1)
    expect(page.locator('#publicationReviewOpen')).to_be_focused()
    page.locator('#privateReportChat').click()
    expect(page.locator('#assistantInput')).to_have_value('Keep this report question')
    assert turns == [] and errors == []


@pytest.mark.django_db(transaction=True)
def test_snapshot_review_rejection_finishes_sharing_notice(workspace_browser, fast_renderer):
    page, base, chat, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=chat.user, studio=chat.studio).update(role='developer')
    source, revision = work.create_work(files=FILES, studio=chat.studio, actor=chat.user, session=chat)
    ctx = {'studio': chat.studio, 'actor': chat.user, 'session': chat}
    _, _, candidate = synthetic_candidate(ctx, revision=revision, title='Snapshot report')
    previews.admit(candidate, idempotency_key='snapshot-refusal-browser', **ctx)
    assert previews.run_once()
    api = base + f'/api/assistant/sessions/{chat.pk}'
    reason = 'This report uses a private chat snapshot and cannot be published.'

    def seam(route):
        path = route.request.url.split(api, 1)[-1].split('?', 1)[0]
        if path.endswith('/publication-flow'):
            route.fulfill(json={'operation': None})
        elif path.endswith('/review-status'):
            route.fulfill(json={'latest_revision': str(revision.pk), 'latest_review': None})
        elif path.endswith('/publication-access'):
            route.fulfill(json={'can_assign_groups': False, 'default_audience': 'studio',
                                'selected_access_available': False, 'groups_url': None})
        elif path.endswith('/review') and route.request.method == 'POST':
            route.fulfill(status=409, json={'error': reason})
        else:
            route.continue_()

    page.route(f'**/api/assistant/sessions/{chat.pk}/**', seam)
    page.goto(base + f'/chat?conversation={chat.pk}')
    page.locator('#assistantInput').fill('Keep this unsent draft')
    open_publication_review(page, page.locator(f'#privateWorkList li[data-work="{source.pk}"]'))
    expect(page.locator('#compactStatus')).to_have_text(reason)
    expect(page.locator('#compactNotice')).to_have_text(reason)
    expect(page.locator('#compactPublish')).to_be_disabled()
    expect(page.locator('#compactApproval')).not_to_be_checked()
    expect(page.locator('#assistantInput')).to_have_value('Keep this unsent draft')
    assert turns == [] and errors == []


@pytest.mark.django_db(transaction=True)
def test_compact_rejected_409_post_preserves_chat_without_403_wipe(workspace_browser):
    page, base, chat, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=chat.user, studio=chat.studio).update(role='developer')
    chat.state = {'transcript': [{'role': 'assistant', 'content': 'Keep this answer visible.'}]}
    chat.save(update_fields=['state'])
    source, revision = work.create_work(files=FILES, studio=chat.studio, actor=chat.user, session=chat)
    api = base + f'/api/assistant/sessions/{chat.pk}'
    review_id = str(uuid4())
    summary = {
        'id': review_id, 'digest': 'synthetic-bound-digest', 'revision': str(revision.pk),
        'latest_revision': str(revision.pk), 'audience': 'private', 'audience_grants': [],
        'status': 'ready', 'files': [],
    }

    def seam(route):
        path = route.request.url.split(api, 1)[-1].split('?', 1)[0]
        if path.endswith('/publication-flow'):
            route.fulfill(json={'operation': None})
        elif path.endswith('/review-status'):
            route.fulfill(json={'latest_revision': str(revision.pk), 'latest_review': review_id})
        elif path == '/reviews/' + review_id:
            route.fulfill(json=summary)
        elif path.endswith('/disclosure'):
            route.fulfill(json={
                'review_id': review_id, 'digest': summary['digest'], 'policy': 'synthetic-save-and-activate',
                'notice': NOTICE, 'destination': 'studio/reports', 'branch': 'main', 'path': 'reports/fresh',
                'audience': {'audience': 'private', 'grants': []}, 'expires_at': '2099-01-01T00:00:00Z',
                'approval_token': 'synthetic-token', 'dispatch_available': True,
                'publish_url': api + '/reviews/' + review_id + '/publish-report',
            })
        elif path.endswith('/publish-report'):
            route.fulfill(status=409, json={'error': 'Report changed on disk; check again.'})
        else:
            route.continue_()

    page.route(f'**/api/assistant/sessions/{chat.pk}/**', seam)
    page.goto(base + f'/chat?conversation={chat.pk}')
    page.locator('#assistantInput').fill('Keep unsent draft on 409')
    item = page.locator(f'#privateWorkList li[data-work="{source.pk}"]')
    open_publication_review(page, item)
    expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.')
    page.locator('#compactApproval').check()
    page.locator('#compactPublish').click()
    expect(page.locator('#compactStatus')).to_have_text('Report changed on disk; check again.')
    expect(page.locator('#compactPublication')).to_be_visible()
    expect(page.locator('#assistantMessages')).to_contain_text('Keep this answer visible.')
    expect(page.locator('#assistantInput')).to_have_value('Keep unsent draft on 409')
    assert turns == [] and errors == []
