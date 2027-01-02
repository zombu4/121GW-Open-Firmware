"""What the page shows (GitHub issue 35: the meter settings were cut to a few letters and named "item N").

The real page (ui/index.html) from the real server, opened in headless Chromium (Playwright); the program's /state is
answered by the test with a connected state that holds every meter setting, each at the value with its widest text.
For every window size (the smallest the program allows, the reporter's, the page's base size, two wide screens) and
both themes the test fails on:
- any element of a settings row whose text does not fit (cut off with "..." or wider than its box), a row wider than
  its column;
- a row tag that still reads "item N" (the v2.05 pages without letters are "page N");
- a value whose text differs from the program's (settings.item: `texts`, or the number x scale with its unit).
The other views (idle state) are checked for text cut off with "...".
Without Playwright and its Chromium the test is skipped, except in CI (GITHUB_ACTIONS), where it must run.
"""
import json
import os
import re
import shutil
import tempfile
import unittest

from support import card  # noqa: F401  (sets the import path)
from meter121 import app as app_mod, server, settings

SIZES = [(860, 560), (921, 1007), (1180, 732), (1920, 1080), (2560, 1080)]
THEMES = ['dark', 'light']
OTHER_VIEWS = ['live', 'scope', 'log', 'card', 'meter', 'prefs']

CUT_JS = """(sel) => {
  const out = [];
  for (const root of document.querySelectorAll(sel)) {
    for (const e of [root, ...root.querySelectorAll('*')]) {
      const cs = getComputedStyle(e);
      if (cs.display === 'inline' || cs.display === 'none' || e.offsetParent === null && e !== root) continue;
      const text = (e.value !== undefined && e.tagName === 'INPUT' ? e.value : e.textContent || '').trim();
      const wide = e.scrollWidth > e.clientWidth + 1, tall = e.scrollHeight > e.clientHeight + 1;
      if (cs.textOverflow === 'ellipsis' && wide) out.push('cut with ...: ' + e.tagName + '.' + e.className + ' "' + text.slice(0, 40) + '"');
      else if (sel === '#setlist .srow' && text && (wide || (tall && cs.overflowY !== 'visible')))
        out.push('does not fit: ' + e.tagName + '.' + e.className + ' "' + text.slice(0, 40) + '" ' + e.scrollWidth + '/' + e.clientWidth);
    }
  }
  return out;
}"""

ROWS_JS = """() => [...document.querySelectorAll('#setlist .srow')].map(r => ({
  id: r.dataset.id, tag: r.querySelector('.code').textContent, name: r.querySelector('.name').textContent,
  choice: r.querySelector('.choice') ? r.querySelector('.choice').textContent : null,
  input: r.querySelector('input') ? r.querySelector('input').value : null,
  unit: r.querySelector('.unit') ? r.querySelector('.unit').textContent : null}))"""


def widest_items():
    """state.settings.items: every setting of the newest firmware, each at the value with its widest text."""
    out = []
    for s in settings.Settings(None).rows():
        it = settings.item(s, 0 if s.wide else (s.min << s.shift))
        if it['texts']:
            v = s.min + max(range(len(it['texts'])), key=lambda i: len(it['texts'][i]))
        else:
            v = s.max
        raw = v if s.wide else (v << s.shift)
        out.append(settings.item(s, raw))
    return out


def expected(it):
    """(choice text, input text, unit) the row must show for the item."""
    if it['texts']:
        return it['texts'][it['value'] - it['min']], None, None
    if it['choices']:
        return it['choices'][it['value']], None, None
    scale = it['scale']
    shown = ('%.1f' % (it['value'] * scale)) if scale < 1 else '%d' % it['value']
    return None, shown, ('Ω' if it['unit'] == 'ohm' else it['unit'] or None)


class PageLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
            cls.pw = sync_playwright().start()
            cls.browser = cls.pw.chromium.launch()
        except Exception as e:                               # noqa: BLE001 - no Playwright or no browser here
            if os.environ.get('GITHUB_ACTIONS'):
                raise
            raise unittest.SkipTest('Playwright with Chromium is not available here: %s' % e)
        cls.tmp = tempfile.mkdtemp()
        cls._cfg = app_mod.config_path
        app_mod.config_path = lambda: os.path.join(cls.tmp, 'cfg', 'settings.json')
        cls.app = app_mod.Companion(os.path.join(cls.tmp, 'docs'))
        cls.httpd = server.serve(cls.app, 0)
        cls.base = 'http://127.0.0.1:%d' % cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.browser.close()
        cls.pw.stop()
        app_mod.config_path = cls._cfg
        shutil.rmtree(cls.tmp, True)

    def open_page(self, size, theme, connected, offline=False, prefs=None):
        page = self.browser.new_page(viewport={'width': size[0], 'height': size[1]})
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        st = self.app.state()
        if connected:
            st['link'] = dict(st['link'], state='connected')
            st['settings'] = {'items': self.items, 'error': None, 'locked_reason': None}
        if offline:
            st['offline'] = True
        if prefs:
            st['prefs'] = dict(st['prefs'], **prefs)
        body = json.dumps(st, default=str)
        page.route(re.compile(r'/state(\?|$)'), lambda r: r.fulfill(status=200, content_type='application/json', body=body))
        page.route(re.compile(r'/api$'), lambda r: r.fulfill(status=200, content_type='application/json', body='{"ok": true}'))
        page.goto(self.base + '/')
        page.wait_for_selector('#v-live.on')
        page.evaluate("(t) => document.documentElement.setAttribute('data-theme', t)", theme)
        return page, errors

    def test_meter_settings_fit_and_read_right(self):
        self.items = widest_items()
        by_id = {str(it['id']): it for it in self.items}
        for size in SIZES:
            for theme in THEMES:
                with self.subTest(size=size, theme=theme):
                    page, errors = self.open_page(size, theme, True)
                    page.click('nav button[data-v=msettings]')
                    page.wait_for_timeout(500)
                    rows = page.evaluate(ROWS_JS)
                    self.assertEqual(len(rows), len(self.items))
                    self.assertEqual(page.evaluate(CUT_JS, '#setlist .srow'), [])
                    self.assertEqual(page.evaluate(CUT_JS, '#setlist'), [])
                    for r in rows:
                        it = by_id[r['id']]
                        self.assertFalse(r['tag'].startswith('item '), r)
                        self.assertEqual(r['name'], it['name'])
                        choice, shown, unit = expected(it)
                        self.assertEqual((r['choice'], r['input'], r['unit']), (choice, shown, unit), it['code'])
                    self.assertEqual(errors, [])
                    page.close()

    def test_offline_window_follows_the_setting(self):
        # GitHub issue 23 (Josh): with the setting off the window does not show; "Don't show again" switches it off
        self.items = []
        for on in (True, False):
            with self.subTest(offline_window=on):
                page, errors = self.open_page((1180, 732), 'dark', False, offline=True, prefs={'offline_window': on})
                page.wait_for_timeout(500)
                shown = page.evaluate("() => document.getElementById('oconfirm').classList.contains('show')")
                self.assertEqual(shown, on)
                if on:
                    posts = []
                    page.on('request', lambda r: posts.append(r.post_data) if r.method == 'POST' else None)
                    page.click('#oc-never')
                    page.wait_for_timeout(500)
                    self.assertFalse(page.evaluate("() => document.getElementById('oconfirm').classList.contains('show')"))
                    sent = [json.loads(x) for x in posts if x]
                    self.assertIn({'prefs_set': {'key': 'offline_window', 'value': False}}, sent)
                self.assertEqual(errors, [])
                page.close()

    def test_settings_read_when_page_ld_appears(self):
        # GitHub issue 37 (Mike4U): with the METER SETTINGS page open, page Ld shown on the meter reads the settings by
        # itself (before: only READ did, the check looked for the old page name); opening the page reads them again
        st = self.app.state()
        st['link'] = dict(st['link'], state='connected')
        st['settings'] = {'items': widest_items(), 'error': None, 'locked_reason': 'show the SETUP page Ld on the meter'}
        st['desk'] = False
        box = {'body': json.dumps(st, default=str)}
        page = self.browser.new_page(viewport={'width': 1180, 'height': 732})
        errors, posts = [], []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.on('request', lambda r: posts.append(r.post_data) if r.method == 'POST' else None)
        page.route(re.compile(r'/state(\?|$)'), lambda r: r.fulfill(status=200, content_type='application/json', body=box['body']))
        page.route(re.compile(r'/api$'), lambda r: r.fulfill(status=200, content_type='application/json', body='{"ok": true}'))
        page.goto(self.base + '/')
        page.wait_for_selector('#v-live.on')
        page.click('nav button[data-v=msettings]')
        page.wait_for_timeout(500)
        reads = lambda: [x for x in posts if x and 'settings_get' in json.loads(x)]
        self.assertEqual(reads(), [])                        # locked (no page Ld): nothing is asked
        st['settings']['locked_reason'] = None
        st['desk'] = True                                    # the meter now shows page Ld
        box['body'] = json.dumps(st, default=str)
        page.wait_for_timeout(800)
        self.assertEqual(len(reads()), 1)                    # read once by itself, the list was not empty
        page.click('nav button[data-v=live]')
        page.click('nav button[data-v=msettings]')
        page.wait_for_timeout(500)
        self.assertEqual(len(reads()), 2)                    # opening the page reads again
        hidden = "() => document.getElementById('set-read').hidden"
        self.assertTrue(page.evaluate(hidden))               # no button while the reads work
        st['settings']['error'] = 'no answer from the meter'
        box['body'] = json.dumps(st, default=str)
        page.wait_for_timeout(800)
        self.assertFalse(page.evaluate(hidden))              # a failed read: "Read again" to retry
        self.assertEqual(errors, [])
        page.close()

    def test_log_trigger_controls(self):
        # GitHub issue 40: the LOG view has the log trigger (mode, interval, change threshold) of the program's settings;
        # it shows what the state holds, says what the chosen rule does, fits at every size and sends the changes
        self.items = []
        look = """() => ({mode: document.querySelector('#lt-mode button.on').dataset.v,
            interval: document.getElementById('lt-int').value, change: document.getElementById('lt-chg').value,
            interval_off: document.getElementById('lt-int').disabled, change_off: document.getElementById('lt-chg').disabled,
            note: document.getElementById('lt-note').textContent,
            wide: [document.getElementById('lt-mode').closest('.card')].filter(c => c.scrollWidth > c.clientWidth + 1).length})"""
        cases = [({'log_trigger': 'all', 'log_interval': 1, 'log_change': 10}, ('all', '1', '10', True, True), 'Every reading'),
                 ({'log_trigger': 'interval', 'log_interval': 5, 'log_change': 10}, ('interval', '5', '10', False, True), 'every 5 s'),
                 ({'log_trigger': 'interval', 'log_interval': 0, 'log_change': 10}, ('interval', '0', '10', False, True), 'every reading'),
                 ({'log_trigger': 'change', 'log_interval': 0, 'log_change': 20}, ('change', '0', '20', False, False), 'changed by 20 counts'),
                 ({'log_trigger': 'limit', 'log_interval': 999, 'log_change': 255,
                   'log_from_meter': {'interval': 999, 'change': 255}}, ('limit', '999', '255', False, True), 'No limit is set')]
        for prefs, want, text in cases:
            with self.subTest(prefs=prefs):
                page, errors = self.open_page((1180, 732), 'dark', False, prefs=prefs)
                page.click('nav button[data-v=log]')
                page.wait_for_timeout(400)
                got = page.evaluate(look)
                self.assertEqual((got['mode'], got['interval'], got['change'], got['interval_off'], got['change_off']), want)
                self.assertIn(text, got['note'])
                self.assertEqual(errors, [])
                page.close()
        longest = cases[-1][0]
        for size in SIZES:
            for theme in THEMES:
                with self.subTest(size=size, theme=theme):
                    page, errors = self.open_page(size, theme, False, prefs=longest)
                    page.click('nav button[data-v=log]')
                    page.wait_for_timeout(300)
                    self.assertEqual(page.evaluate(CUT_JS, '#v-log'), [])
                    self.assertEqual(page.evaluate(look)['wide'], 0)
                    self.assertEqual(errors, [])
                    page.close()
        page, errors = self.open_page((1180, 732), 'dark', False, prefs=cases[1][0])
        posts = []
        page.on('request', lambda r: posts.append(json.loads(r.post_data)) if r.method == 'POST' and r.post_data else None)
        page.click('nav button[data-v=log]')
        page.wait_for_timeout(300)
        page.fill('#lt-int', '1000')                         # not a value of the meter's page In: nothing is sent
        page.press('#lt-int', 'Tab')
        page.wait_for_timeout(300)
        self.assertTrue(page.evaluate("() => document.getElementById('msg').classList.contains('bad')"))
        page.fill('#lt-int', '12')
        page.press('#lt-int', 'Tab')
        page.wait_for_timeout(300)
        page.click('#lt-mode button[data-v=change]')
        page.wait_for_timeout(300)
        sent = [p for p in posts if 'prefs_set' in p]
        self.assertEqual(sent, [{'prefs_set': {'key': 'log_interval', 'value': 12}},
                                {'prefs_set': {'key': 'log_trigger', 'value': 'change'}}])
        self.assertEqual(errors, [])
        page.close()

    def test_reading_styles(self):
        # GitHub issue 55: the reading as seven-segment LCD (default), in a font, or in a font with a slashed zero
        self.items = []
        st = self.app.state()
        st['link'] = dict(st['link'], state='connected')
        box = {}

        def put(text, digits):
            st['prefs'] = dict(st['prefs'], digits=digits)
            st['session'] = dict(st['session'], last={'t': st['now'], 'text': text, 'value': 1.0, 'overload': False,
                                                      'mode_name': 'DC V', 'unit': 'V', 'sub_label': '', 'sub_text': '',
                                                      'sub_unit': '', 'symbols': [], 'bar': {'shown': False, 'lit': 0}})
            box['body'] = json.dumps(st, default=str)

        put('1.234', 'lcd')
        page = self.browser.new_page(viewport={'width': 1180, 'height': 732})
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.route(re.compile(r'/state(\?|$)'), lambda r: r.fulfill(status=200, content_type='application/json', body=box['body']))
        page.goto(self.base + '/')
        page.wait_for_selector('#v-live.on')

        def look(text, digits):
            put(text, digits)
            page.wait_for_timeout(800)
            return page.evaluate("""() => { const s = document.getElementById('digits'), n = q => s.querySelectorAll(q).length;
                return {html: s.innerHTML, polygons: n('polygon'), lit: n('polygon.on'), off: n('.off'), zeros: n('[data-zero]'),
                        chars: [...s.querySelectorAll('text')].map(t => t.textContent).join('')}; }""")

        lcd = look('1.234', 'lcd')
        self.assertEqual((lcd['polygons'], lcd['lit'], lcd['chars'], lcd['zeros']), (35, 16, '', 0))   # 5 cells of 7
        plain = look('1.234', 'plain')                       # the same reading, another style: drawn again
        self.assertNotEqual(plain['html'], lcd['html'])
        self.assertEqual((plain['polygons'], plain['off'], plain['chars']), (0, 0, '1234'))
        self.assertEqual(look('1.234', 'lcd')['html'], lcd['html'])
        for text, zeros in (('1.0 OFL', 1), ('OPEN', 0), ('-0.000', 4)):
            with self.subTest(text=text):
                got = look(text, 'plain')
                self.assertEqual((got['off'], got['zeros']), (0, 0))
                got = look(text, 'plain0')
                self.assertEqual((got['off'], got['zeros']), (0, zeros))
                self.assertNotIn('0', got['chars'])
        self.assertEqual(errors, [])
        page.close()

    def test_reading_color_and_point(self):
        # GitHub issue 57: the reading's colour per theme (the LCD panel's CSS variables) and the bigger decimal point
        self.items = []
        st = self.app.state()
        st['link'] = dict(st['link'], state='connected')
        st['session'] = dict(st['session'], last={'t': st['now'], 'text': '1.234', 'value': 1.0, 'overload': False,
                                                  'mode_name': 'DC V', 'unit': 'V', 'sub_label': '', 'sub_text': '',
                                                  'sub_unit': '', 'symbols': [], 'bar': {'shown': False, 'lit': 0}})
        box = {}

        def put(**prefs):
            st['prefs'] = dict(st['prefs'], **prefs)
            box['body'] = json.dumps(st, default=str)

        put(theme='dark', digits='lcd', reading_color_dark='#3d8bff', reading_color_light='#0b4f9c')
        page = self.browser.new_page(viewport={'width': 1180, 'height': 732})
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.route(re.compile(r'/state(\?|$)'), lambda r: r.fulfill(status=200, content_type='application/json', body=box['body']))
        page.goto(self.base + '/')
        page.wait_for_selector('#v-live.on')
        page.wait_for_timeout(800)

        points = """() => [...document.querySelectorAll('#digits rect[width="12"]')].map(r =>
            ['x', 'y', 'width', 'height'].map(a => +r.getAttribute(a)))"""
        self.assertEqual(page.evaluate(points), [[46 + 72 * i + 58, 87, 12, 12] for i in range(5)])
        put(digits='plain')
        page.wait_for_timeout(800)
        self.assertEqual(page.evaluate(points), [[46 + 72 + 58, 87, 12, 12]])

        root = """() => ['--seg', '--seg-off', '--lcd-glow'].map(n => document.documentElement.style.getPropertyValue(n).trim())"""
        for theme, colour, alpha, glow in (('dark', '#3d8bff', .06, True), ('light', '#0b4f9c', .035, False),
                                           ('dark', '#3d8bff', .06, True)):
            with self.subTest(theme=theme):
                put(theme=theme)
                page.wait_for_timeout(800)
                seg, off, shine = page.evaluate(root)
                self.assertEqual(seg, colour)
                self.assertAlmostEqual(float(off.rstrip(')').split(',')[-1]), alpha, places=3)
                if glow:
                    self.assertIn('0 0 16px rgba(61, 139, 255', shine)
                else:
                    self.assertEqual(shine, 'none')
        put(reading_color_dark='auto', reading_color_light='auto')
        page.wait_for_timeout(800)
        self.assertEqual(page.evaluate(root), ['', '', ''])

        look = """() => ({on: [...document.querySelectorAll('#p-color button.on')].map(b => b.dataset.v),
            hex: document.getElementById('p-color-hex').value, pick: document.getElementById('p-color-pick').value,
            low: !document.getElementById('p-color-low').hidden})"""
        page.click('nav button[data-v=prefs]')
        for prefs, on, hexv, low in (({'theme': 'dark'}, ['auto'], '#f0b93a', False),
                                     ({'reading_color_dark': '#ff3b30'}, ['Red'], '#ff3b30', False),
                                     ({'reading_color_dark': '#202020'}, [], '#202020', True),
                                     ({'theme': 'light'}, ['auto'], '#15171a', False)):
            with self.subTest(prefs=prefs):
                put(**prefs)
                page.wait_for_timeout(800)
                self.assertEqual(page.evaluate(look), {'on': on, 'hex': hexv, 'pick': hexv, 'low': low})

        posts = []

        def api(r):                                          # the program: stores what is set, answers with the prefs
            c = json.loads(r.request.post_data)
            k, v = c.get('prefs_set', {}).get('key'), c.get('prefs_set', {}).get('value')
            if k == 'reading_color':
                put(reading_color_dark=v['dark'], reading_color_light=v['light'])
            elif k:
                put(**{k: v})
            posts.append(c.get('prefs_set'))
            r.fulfill(status=200, content_type='application/json', body=json.dumps({'ok': True, 'prefs': st['prefs']}, default=str))
        page.route(re.compile(r'/api$'), api)
        seg = "() => document.documentElement.style.getPropertyValue('--seg').trim()"
        page.click('#p-color button[data-v=Blue]')           # a preset: both themes in one write (light shown now)
        page.wait_for_timeout(500)
        self.assertEqual(page.evaluate(seg), '#0b4f9c')
        page.fill('#p-color-hex', '#123456')                 # an own colour: the theme shown now only
        page.press('#p-color-hex', 'Enter')
        page.wait_for_timeout(500)
        self.assertEqual(page.evaluate(seg), '#123456')
        self.assertEqual(posts, [{'key': 'reading_color', 'value': {'dark': '#3d8bff', 'light': '#0b4f9c'}},
                                 {'key': 'reading_color_light', 'value': '#123456'}])
        # the theme changes while an own colour is typed: the edit is dropped, not stored for the other theme
        page.focus('#p-color-hex')
        page.fill('#p-color-hex', '#654321')
        put(theme='dark')
        page.wait_for_timeout(800)
        page.click('#p-color-hex')                           # a click inside the field keeps the theme of the edit
        page.press('#p-color-hex', 'Enter')
        page.wait_for_timeout(500)
        self.assertEqual(len(posts), 2)
        self.assertEqual((st['prefs']['reading_color_dark'], st['prefs']['reading_color_light']), ('#3d8bff', '#123456'))
        self.assertEqual(page.evaluate(seg), '#3d8bff')
        self.assertEqual(page.evaluate("() => document.getElementById('p-color-hex').value"), '#3d8bff')
        # an own colour still typed when a preset is clicked: stored first, the preset after it
        page.fill('#p-color-hex', '#abcdef')
        page.click('#p-color button[data-v=Green]')
        page.wait_for_timeout(800)
        self.assertEqual(posts[-2:], [{'key': 'reading_color_dark', 'value': '#abcdef'},
                                      {'key': 'reading_color', 'value': {'dark': '#34d399', 'light': '#0b6b2e'}}])
        self.assertEqual((st['prefs']['reading_color_dark'], st['prefs']['reading_color_light']), ('#34d399', '#0b6b2e'))
        self.assertEqual(page.evaluate(seg), '#34d399')
        self.assertEqual(errors, [])
        page.close()

    def test_other_views_cut_no_text(self):
        self.items = []
        for size in SIZES:
            for theme in THEMES:
                with self.subTest(size=size, theme=theme):
                    page, errors = self.open_page(size, theme, False)
                    for v in OTHER_VIEWS:
                        page.click('nav button[data-v=%s]' % v)
                        page.wait_for_timeout(250)
                        self.assertEqual(page.evaluate(CUT_JS, '#v-' + v), [], v)
                    self.assertEqual(errors, [])
                    page.close()


    def test_card_sync_sends_a_folder_only_when_edited(self):
        # an untouched folder field sends no folder, so the program takes the folder set when the sync
        # starts and not the one the page showed before its last state; an edited folder is sent
        st = self.app.state()
        st['link'] = dict(st['link'], state='connected')
        st['meter_api'] = True
        box = {'body': json.dumps(st, default=str)}
        page = self.browser.new_page(viewport={'width': 1180, 'height': 732})
        try:
            errors, posts, tags, lost = [], [], [], []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.route(re.compile(r'/state(\?|$)'), lambda r: r.fulfill(status=200, content_type='application/json', body=box['body']))

            def api(r):
                c = json.loads(r.request.post_data)
                if 'card_sync' in c:
                    tags.append(c.pop('tag', None))
                    posts.append(c)
                    if lost:
                        return r.abort()
                r.fulfill(status=200, content_type='application/json', body=json.dumps({'ok': True, 'job': 1}))
            page.route(re.compile(r'/api$'), api)
            page.goto(self.base + '/')
            page.wait_for_selector('#v-live.on')
            page.click('nav button[data-v=card]')
            page.wait_for_selector('#v-card.on')
            page.wait_for_timeout(500)
            page.click('#c-sync')
            page.wait_for_timeout(500)
            page.fill('#c-folder', '/tmp/chosen')
            page.click('#c-sync')
            page.wait_for_timeout(500)
            page.click('#c-sync')                             # still typed and marked: the program has not taken it yet
            page.wait_for_timeout(500)
            self.assertEqual(posts, [{'card_sync': True}, {'card_sync': True, 'folder': '/tmp/chosen'},
                                     {'card_sync': True, 'folder': '/tmp/chosen'}])
            def program(**sync):                            # the program's next state: set folder, last good sync
                st['prefs'] = dict(st['prefs'], card_sync_folder=sync['folder'])
                st['card'] = dict(st['card'], sync=dict(st['card']['sync'], **sync))
                box['body'] = json.dumps(st, default=str)
                page.wait_for_timeout(900)

            def sync_click():
                page.click('#c-sync')
                page.wait_for_timeout(500)
                return tags[-1]                             # the tag the page made for this sync

            # a sync to "~/archive" ended well: the program holds it in full, nothing typed is sent any more
            full = os.path.expanduser('~/archive')
            page.fill('#c-folder', '~/archive')
            program(folder=full, tags=[sync_click()])
            self.assertEqual(page.input_value('#c-folder'), full)
            sync_click()
            self.assertEqual(posts[-2:], [{'card_sync': True, 'folder': '~/archive'}, {'card_sync': True}])

            # a folder typed while a sync to another one copies stays when that sync ends
            page.fill('#c-folder', '/tmp/b')
            tag = sync_click()
            page.fill('#c-folder', '/tmp/c')
            page.click('#sy-info')                          # the field loses the focus
            program(folder='/tmp/b', tags=[tag])
            self.assertEqual(page.input_value('#c-folder'), '/tmp/c')

            # the sync to C fails, another folder is saved in Settings: C stays typed and is sent
            sync_click()
            page.focus('#c-folder')
            program(folder='/tmp/d', tags=[])                # the program was restarted, its job numbers too
            self.assertEqual(page.input_value('#c-folder'), '/tmp/c')
            tag = sync_click()                              # the retry ends well, then another page syncs to F
            program(folder='/tmp/f', tags=[tag, 'other'])
            self.assertEqual(page.input_value('#c-folder'), '/tmp/f')
            self.assertEqual(posts[-3:], [{'card_sync': True, 'folder': '/tmp/b'}] + [{'card_sync': True, 'folder': '/tmp/c'}] * 2)

            page.focus('#c-folder')                         # not typed in: the field follows the program, focus or not
            program(folder='/tmp/e')
            self.assertEqual(page.input_value('#c-folder'), '/tmp/e')
            # the answer to a sync gets lost, the sync ends well, another folder is saved
            lost.append(True)
            page.fill('#c-folder', '/tmp/g')
            program(folder='/tmp/h', tags=[sync_click()])
            lost.clear()
            self.assertEqual(page.input_value('#c-folder'), '/tmp/h')
            sync_click()
            self.assertEqual(posts[-2:], [{'card_sync': True, 'folder': '/tmp/g'}, {'card_sync': True}])
            self.assertEqual(len(set(tags) - {None}), len([x for x in tags if x]))   # no tag twice
            self.assertEqual(errors, [])
        finally:
            page.close()


if __name__ == '__main__':
    unittest.main()
