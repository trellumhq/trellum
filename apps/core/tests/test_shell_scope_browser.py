"""The sidebar studio and organization switchers and the assistant picker."""
from urllib.parse import urlsplit

import pytest
from django.conf import settings
from playwright.sync_api import expect, sync_playwright

from apps.studios.models import Studio

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _route_handlers_use_the_orm(monkeypatch):
    # Playwright route handlers run in its event loop, which gets its own
    # database connection: committed rows and the async-unsafe override are
    # both required for the handlers to render authenticated pages.
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")


def serve_browser(browser, client, *, width=1440, failure=None):
    context = browser.new_context(viewport={'width': width, 'height': 900})
    def handle(route):
        url = urlsplit(route.request.url)
        if url.path.startswith('/static/'):
            asset = settings.BASE_DIR / 'static' / url.path.removeprefix('/static/')
            if asset.is_file():
                route.fulfill(path=str(asset), content_type='text/css' if asset.suffix == '.css' else 'application/javascript')
            else:
                route.fulfill(status=404, body='')
        elif url.path.startswith('/_vendor/'):
            route.fulfill(status=200, body='')
        elif url.path == '/api/shell/scopes/' and failure and failure(route):
            return
        else:
            response = client.get(url.path + ('?' + url.query if url.query else ''))
            body = response.content
            route.fulfill(status=response.status_code, body=body,
                          headers={key: value for key, value in response.items() if key.lower() in ('content-type', 'location', 'cache-control')})
    context.route('http://shell.test/**', handle)
    return context


def _open_sidebar(page, width):
    if width < 700:
        page.get_by_role('button', name='Open navigation', exact=True).click()


@pytest.mark.parametrize('width', [1440, 390])
def test_studio_switcher_lists_every_studio_and_goes_there_directly(login, org_admin, org, width):
    Studio.objects.bulk_create([Studio(org=org, slug=f'enhanced-{i:03}', name=f'Enhanced {i:03}') for i in range(30)])
    client = login(org_admin)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = serve_browser(browser, client, width=width)
        page = context.new_page()
        page.goto(f'http://shell.test/orgs/{org.slug}/settings/members')
        page.set_viewport_size({'width': width, 'height': 360})
        _open_sidebar(page, width)
        switcher = page.locator('.tl-console-switcher').filter(has=page.locator('[data-scope-menu]'))
        menu = switcher.locator('[data-scope-menu]')
        # Same links as always: no form, no Go button, no pager, no browse page.
        assert page.locator('form.tl-console-scope-form, a:text("Browse all")').count() == 0
        switcher.locator('summary').click()
        expect(menu).to_be_visible()
        assert menu.evaluate('el => el.getBoundingClientRect().bottom <= innerHeight')
        assert menu.locator('a').count() == 30
        assert menu.locator('a[href="/s/%s/enhanced-029/"]' % org.slug).count() == 1
        menu.get_by_role('searchbox').fill('Enhanced 029')
        expect(menu.locator('a:visible')).to_have_count(1)
        menu.get_by_role('searchbox').fill('no such studio')
        expect(menu.locator('a:visible')).to_have_count(0)
        expect(menu.locator('.tl-console-scope-empty')).to_be_visible()
        page.keyboard.press('Escape')
        expect(switcher).not_to_have_attribute('open', '')
        expect(switcher.locator('summary')).to_be_focused()
        if width < 700:
            expect(page.locator('[data-console-toggle]')).to_have_attribute('aria-expanded', 'true')
            page.keyboard.press('Escape')
            expect(page.locator('[data-console-toggle]')).to_be_focused()
            _open_sidebar(page, width)
        switcher.locator('summary').click()
        menu.get_by_role('searchbox').fill('Enhanced 029')
        expect(menu.locator('a:visible')).to_have_count(1)
        menu.locator('a:visible').click()
        page.wait_for_url(f'**/s/{org.slug}/enhanced-029/**')
        context.close()
        browser.close()


def test_assistant_picker_lists_studios_as_links(login, org_admin, org, studio):
    client = login(org_admin)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = serve_browser(browser, client)
        page = context.new_page()
        page.goto(f'http://shell.test/orgs/{org.slug}/settings/members')
        page.locator('.tl-console-assistant-picker summary').click()
        link = page.locator(f'.tl-console-assistant-popover a[href="/s/{org.slug}/{studio.slug}/?assistant=open"]')
        expect(link).to_contain_text('Open or resume chat')
        assert page.locator('.tl-console-assistant-popover form, .tl-console-assistant-popover button').count() == 0
        link.focus()
        page.keyboard.press('Escape')
        expect(page.locator('.tl-console-assistant-picker summary')).to_be_focused()
        account = page.locator('.tl-console-account')
        account.locator('summary').click()
        account.locator('a').first.focus()
        page.keyboard.press('Escape')
        expect(account.locator('summary')).to_be_focused()
        context.close()
        browser.close()


def _huge_org(org, count=520):
    Studio.objects.bulk_create([Studio(org=org, slug=f'huge-{i:03}', name=f'Huge {i:03}') for i in range(count)])


def test_huge_studio_list_searches_as_you_type_without_pages(login, org_admin, org):
    _huge_org(org)
    client = login(org_admin)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = serve_browser(browser, client)
        page = context.new_page()
        page.goto(f'http://shell.test/orgs/{org.slug}/settings/members')
        switcher = page.locator('.tl-console-switcher').filter(has=page.locator('[data-scope-source]'))
        menu = switcher.locator('[data-scope-menu]')
        switcher.locator('summary').click()
        expect(menu.locator('[data-scope-hint]')).to_contain_text('Keep typing')
        assert menu.locator('a').count() <= 26
        menu.get_by_role('searchbox').fill('Huge 519')
        result = menu.locator('a[data-scope-result]')
        expect(result).to_have_count(1)
        expect(result).to_have_attribute('href', f'/s/{org.slug}/huge-519/')
        assert page.get_by_role('button', name='Next').count() == 0
        assert page.get_by_role('button', name='Previous').count() == 0
        result.click()
        page.wait_for_url(f'**/s/{org.slug}/huge-519/**')
        context.close()
        browser.close()


def test_huge_list_retries_quietly_and_ignores_obsolete_answers(login, org_admin, org):
    from playwright.sync_api import Error
    _huge_org(org)
    Studio.objects.bulk_create([
        Studio(org=org, slug='zz-slow-result', name='Slow result'),
        Studio(org=org, slug='zz-fresh-result', name='Fresh result'),
    ])
    client = login(org_admin)
    held, state = [], {'failed': False}
    def intercept(route):
        url = route.request.url
        if 'q=Slow' in url:
            held.append(route)
            return True
        if 'q=Fresh' in url and not state['failed']:
            state['failed'] = True
            route.fulfill(status=503, body='unavailable')
            return True
        return False
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = serve_browser(browser, client, failure=intercept)
        page = context.new_page()
        page.goto(f'http://shell.test/orgs/{org.slug}/settings/members')
        switcher = page.locator('.tl-console-switcher').filter(has=page.locator('[data-scope-source]'))
        menu = switcher.locator('[data-scope-menu]')
        switcher.locator('summary').click()
        with page.expect_request(lambda request: 'q=Slow' in request.url):
            menu.get_by_role('searchbox').fill('Slow')
        menu.get_by_role('searchbox').fill('Fresh')
        # The first Fresh answer fails; the picker asks again without a button.
        expect(menu.locator('a[data-scope-result]')).to_have_count(1, timeout=8000)
        assert state['failed']
        for route in held:
            try:
                route.fulfill(status=200, content_type='application/json', body='{"results":[{"value":"zz-slow-result","label":"Slow result"}],"selected":null,"pagination":{"page":1,"total":1,"has_previous":false,"has_next":false}}')
            except Error:
                pass
        expect(menu).not_to_contain_text('Slow result')
        expect(menu.locator('a[data-scope-result]')).to_have_text('Fresh result')
        assert page.get_by_role('button', name='Retry').count() == 0
        context.close()
        browser.close()


@pytest.mark.heavy
def test_phone_layout_keeps_full_headings_and_stat_captions(login, org_admin, org, studio):
    client = login(org_admin)
    client.get(f'/s/{org.slug}/{studio.slug}/')
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = serve_browser(browser, client, width=390)
        page = context.new_page()
        page.goto(f'http://shell.test/orgs/{org.slug}/settings/deliveries')
        title = page.locator('[data-console-page-title]')
        expect(title).to_have_text('Delivery settings')
        # Constrain the header as it is when additional utility icons are present.
        title.evaluate("el => el.style.maxWidth = '86px'")
        assert title.evaluate('el => el.scrollHeight <= el.clientHeight + 1')
        title.evaluate("el => el.style.maxWidth = '48px'")
        expect(page.locator('main h1')).to_be_visible()
        title.evaluate("el => el.style.maxWidth = ''")
        expect(page.locator('main h1')).to_be_hidden()

        page.goto(f'http://shell.test/orgs/{org.slug}/settings/audit')
        captions = page.locator('.ui-stat .sub')
        expect(captions.first).to_be_visible()
        assert captions.evaluate_all('els => els.every(el => el.scrollHeight <= el.clientHeight + 1)')
        assert page.locator('.ui-pill').first.bounding_box()['height'] >= 44
        context.close()
        browser.close()


@pytest.mark.heavy
def test_phone_settings_keep_labels_controls_and_actions_together(login, org_admin, org, studio):
    client = login(org_admin)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = serve_browser(browser, client, width=360)
        page = context.new_page()
        page.goto('http://shell.test/account')
        page.get_by_text('Display name', exact=True).click()
        expect(page.get_by_label('Display name', exact=True)).to_be_focused()
        expect(page.get_by_label('Repeat new password')).to_be_visible()

        settings_url = f'http://shell.test/orgs/{org.slug}/settings/'
        page.goto(settings_url + 'studios')
        editor = page.locator(f'#studio-name-{studio.pk}')
        expect(editor.get_by_label('Studio name')).to_have_value(studio.name)
        name = editor.get_by_label('Studio name').bounding_box()
        description = editor.get_by_label('Description').bounding_box()
        assert description['y'] >= name['y'] + name['height'] + 8
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')

        page.goto(settings_url + 'sso')
        source = page.get_by_label('Identity source')
        source.select_option('ldap')
        expect(page.locator('#sso-ldap-title')).to_be_visible()
        expect(page.locator('#sso-oidc-title')).to_be_hidden()
        page.locator('#orgSsoForm [data-recipient-picker] > label').click()
        expect(page.locator('#orgSsoForm .ui-picker-trigger')).to_have_attribute('aria-expanded', 'true')

        page.goto(settings_url + 'assistant')
        save = page.get_by_role('button', name='Save storage settings').bounding_box()
        chats = page.locator('#chatStorageForm a').bounding_box()
        assert chats['y'] >= save['y'] + save['height'] + 8
        assert page.locator('#orgAssistantForm label.ui-check-row').first.bounding_box()['height'] >= 44
        context.close()
        browser.close()


def test_sidebar_stays_in_place_before_destination_scripts_load(login, org_admin, org, studio):
    client = login(org_admin)
    client.get(f'/s/{org.slug}/{studio.slug}/')
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = serve_browser(browser, client)
        page = context.new_page()
        page.set_viewport_size({'width': 1440, 'height': 640})
        page.goto(f'http://shell.test/orgs/{org.slug}/settings/members')
        link = page.locator('.tl-console-nav-link[href$="/settings/invites"]')
        link.evaluate("node => node.scrollIntoView({block: 'center'})")
        nav = page.locator('.tl-console-nav')
        saved = nav.evaluate('node => node.scrollTop')
        assert saved > 0
        # The destination can paint while the script at the end of the document
        # is still in flight. Inspect that state independently of shell init.
        held = []
        page.route('**/static/console-shell.js', lambda route: held.append(route))
        active = link.evaluate("""node => {
            node.click();
            return document.querySelector('.tl-console-areas .active')?.textContent.trim();
        }""")
        assert active == 'Portal'
        page.wait_for_url('**/settings/invites', wait_until='commit')
        page.locator('.invitation-studios').wait_for()
        page.evaluate('new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')
        assert held and nav.evaluate('node => node.scrollTop') == saved
        assert page.locator('[data-console-shell]').get_attribute('data-console-ready') == 'false'
        before = page.locator('.invitation-studios').bounding_box()['y']
        held.pop().fallback()
        page.locator('.recipient-picker .ui-picker-trigger').wait_for()
        assert nav.evaluate('node => node.scrollTop') == saved
        assert abs(page.locator('.invitation-studios').bounding_box()['y'] - before) <= 1
        context.close()
        browser.close()


@pytest.mark.parametrize('width', [1280, pytest.param(390, marks=pytest.mark.heavy)])
def test_manage_menu_never_resizes_the_table(login, org_admin, org, studio, width):
    client = login(org_admin)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = serve_browser(browser, client, width=width)
        page = context.new_page()
        for section in ('members', 'studios'):
            page.goto(f'http://shell.test/orgs/{org.slug}/settings/{section}')
            trigger = page.locator('.shell-dd > summary').last
            trigger.scroll_into_view_if_needed()
            # Native details opens before the queued toggle event. Measuring only
            # after that event misses a single frame of overflow and scrollbars.
            before, opening = trigger.evaluate("""button => {
                const scroller = button.closest('.ui-table-scroll');
                const measure = () => [scroller.scrollWidth, scroller.scrollHeight,
                    scroller.clientWidth, button.getBoundingClientRect().right,
                    document.documentElement.scrollHeight, window.scrollY];
                const before = measure();
                button.click();
                return [before, measure()];
            }""")
            assert opening == before
            menu = page.locator('.shell-dd[open] > .shell-menu')
            expect(menu).to_be_visible()
            # A queued scroll from bringing the button onscreen is harmless.
            page.evaluate("document.dispatchEvent(new Event('scroll'))")
            expect(menu).to_be_visible()
            assert menu.evaluate("""menu => {
                const box = menu.getBoundingClientRect();
                const anchor = menu.previousElementSibling.getBoundingClientRect();
                return box.left >= 0 && box.right <= innerWidth &&
                    box.top >= 0 && box.bottom <= innerHeight &&
                    (box.top >= anchor.bottom - 1 || box.bottom <= anchor.top + 1);
            }""")
            if section == 'studios':
                delete = menu.get_by_role('button', name='Delete')
                assert delete.evaluate("""button => {
                    const text = document.createRange();
                    text.selectNodeContents(button);
                    return text.getClientRects().length === 1;
                }""")
            page.keyboard.press('Escape')
            expect(trigger).to_be_focused()
            expect(menu).to_have_count(0)
        context.close()
        browser.close()
