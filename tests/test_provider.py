"""Offline provider tests: every fetch and subprocess is intercepted."""
import asyncio
import io
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest.mock import Mock, patch

# Hermes supplies this path during plugin loading, but not during unittest CLI.
sys.path.insert(0, '/opt/hermes')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import provider as p

REAL_MONOTONIC = time.monotonic
URL = 'https://example.org/article'
CONTENT = '# Article\n\n' + 'Readable main content. ' * 20


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.provider = p.LogiosProvider()
        self.requests = self.enterContext(patch.object(p, 'requests', Mock()))
        self.traf = self.enterContext(patch.object(p, 'trafilatura', Mock()))
        self.get = self.requests.get
        self.get.return_value = types.SimpleNamespace(
            status_code=200, headers={'content-type': 'text/html; charset=utf-8'},
            text='<html><title>Article</title><body>Article</body></html>',
            url='https://example.org/final')
        self.traf.extract.return_value = CONTENT
        self.traf.extract_metadata.return_value = types.SimpleNamespace(title='Article')
        self.chromium = self.enterContext(patch.object(p, 'chromium_exe', return_value=None))
        self.run = self.enterContext(patch.object(p.subprocess, 'run'))

    def extract(self):
        result = self.provider.extract([URL])[0]
        self.assertEqual(result['raw_content'], result['content'])
        self.assertEqual(result['url'], URL)
        self.assertEqual(result['metadata']['sourceURL'], URL)
        return result

    def assert_failed(self, reason):
        result = self.extract()
        self.assertEqual(result['content'], '')
        self.assertEqual(result['title'], '')
        self.assertEqual(result['metadata'], {'sourceURL': URL})
        self.assertIn(reason, result['error'])
        self.run.assert_not_called()

    def test_static_success_and_title(self):
        result = self.extract()
        self.assertEqual(result['content'], CONTENT.strip())
        self.assertEqual(result['title'], 'Article')
        self.assertNotIn('error', result)
        self.get.assert_called_once_with(URL, impersonate='chrome', timeout=15, allow_redirects=True)
        self.traf.extract.assert_called_once_with(
            self.get.return_value.text, url='https://example.org/final',
            output_format='markdown', include_links=True, include_formatting=True)
        self.traf.extract_metadata.assert_called_once_with(
            self.get.return_value.text, default_url='https://example.org/final')
        self.run.assert_not_called()

    def test_non_2xx_failure(self):
        self.get.return_value.status_code = 403
        self.assert_failed('fetch HTTP 403')
        self.traf.extract.assert_not_called()

    def test_short_failure(self):
        self.traf.extract.return_value = ' short '
        self.assert_failed('too short (5 chars)')

    def test_large_html_thin_extraction_failure(self):
        for html_chars, content_chars in ((386428, 296), (50_000, 499)):
            with self.subTest(html_chars=html_chars, content_chars=content_chars):
                self.run.reset_mock()
                self.get.return_value.text = 'h' * html_chars
                self.traf.extract.return_value = '  ' + 'm' * content_chars + '  '
                self.assert_failed(
                    f'thin extraction ({content_chars} chars from {html_chars} HTML)')
        self.traf.extract_metadata.assert_not_called()

    def test_large_html_sufficient_extraction_success(self):
        for html_chars, content_chars in ((50_000, 500), (386428, 15000)):
            with self.subTest(html_chars=html_chars, content_chars=content_chars):
                self.get.return_value.text = 'h' * html_chars
                content = 'm' * content_chars
                self.traf.extract.return_value = content
                result = self.extract()
                self.assertEqual(result['content'], content)
                self.assertNotIn('error', result)
                self.assertNotIn('backend_error', result['metadata'])
        self.run.assert_not_called()

    def test_below_large_html_threshold_keeps_minimum_behavior(self):
        self.get.return_value.text = 'h' * 49_999
        self.traf.extract.return_value = 'm' * 200
        result = self.extract()
        self.assertEqual(result['content'], 'm' * 200)
        self.assertNotIn('error', result)
        self.run.assert_not_called()
        self.traf.extract.return_value = 'm' * 199
        self.assert_failed('too short (199 chars)')

    def test_empty_failure(self):
        for content in (None, '', ' \n\t '):
            with self.subTest(content=content):
                self.run.reset_mock()
                self.traf.extract.return_value = content
                self.assert_failed('empty extraction')

    def test_fetch_exception_failure(self):
        self.get.side_effect = TimeoutError('request expired')
        self.assert_failed('fetch TimeoutError: request expired')

    def test_extract_exception_failure(self):
        self.traf.extract.side_effect = ValueError('bad document')
        self.assert_failed('extract ValueError: bad document')

    def test_all_local_tiers_fail_chains_errors(self):
        self.get.return_value.status_code = 502
        result = self.extract()
        self.assertEqual(result['content'], '')
        self.assertEqual(result['error'],
                         'static: fetch HTTP 502; render: chromium not found; '
                         'raw: no rendered HTML')
        self.assertEqual(result, {**p._empty_result(URL), 'error': result['error']})
        self.run.assert_not_called()

    def test_invalid_urls_keep_slots(self):
        urls = ['', None, 42, '/relative', 'ftp://example.org', 'https://',
                'https://example.org:0', 'https://example.org:bad', 'https://a b', '\ud800']
        results = self.provider.extract(urls)
        self.assertEqual([r['url'] for r in results], urls)
        for result in results:
            self.assertEqual(result['error'], 'Invalid URL: expected an absolute HTTP(S) URL')
            self.assertEqual(result['content'], result['raw_content'])
        self.get.assert_not_called()
        self.run.assert_not_called()

    def test_order_duplicates_and_worker_limit(self):
        first_started, second_done = threading.Event(), threading.Event()
        lock = threading.Lock()
        active = peak = 0

        def fetch(url, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            if url.endswith('/slow'):
                first_started.set()
                self.assertTrue(second_done.wait(3))
            else:
                self.assertTrue(first_started.wait(3))
                second_done.set()
            with lock:
                active -= 1
            return types.SimpleNamespace(status_code=200, headers={}, text=url, url=url)

        self.get.side_effect = fetch
        self.traf.extract.side_effect = lambda html, **kwargs: html + CONTENT
        urls = [URL + '/slow', URL, URL, 'invalid'] + [URL + str(i) for i in range(8)]
        results = self.provider.extract(urls)
        self.assertEqual([r['url'] for r in results], urls)
        for url, result in zip(urls, results):
            if url != 'invalid':
                self.assertEqual(result['content'], (url + CONTENT).strip())
        self.assertLessEqual(peak, 4)
        self.assertIsNot(results[1], results[2])
        self.run.assert_not_called()

    def test_non_html_failure(self):
        self.get.return_value.headers = {'content-type': 'application/pdf'}
        self.assert_failed('unsupported content-type: application/pdf')

    def test_xml_and_missing_content_type_accepted(self):
        for headers in ({}, {'content-type': 'application/xhtml+xml'}):
            self.get.return_value.headers = headers
            self.assertNotIn('error', self.extract())
        self.run.assert_not_called()

    def test_title_failure_is_optional(self):
        self.traf.extract_metadata.side_effect = ValueError('no metadata')
        self.assertEqual(self.extract()['title'], '')
        self.run.assert_not_called()

    def test_missing_dependency_failure(self):
        with patch.object(p, 'requests', None):
            self.assert_failed('missing extraction dependency: curl_cffi')

    def enable_render(self, html='<html>Rendered</html>'):
        self.get.return_value.status_code = 403
        self.chromium.return_value = '/mock/chromium'
        if not hasattr(self, 'render'):
            self.render = self.enterContext(patch.object(p, '_render_html'))
        self.render.side_effect = None
        self.render.return_value = (html, '')

    def test_render_success(self):
        self.enable_render()
        result = self.extract()
        self.assertEqual(result['content'], CONTENT.strip())
        self.assertEqual(result['title'], 'Article')
        self.assertEqual(result['metadata']['rescued_from'], 'local-render')
        self.assertEqual(result['metadata']['backend_error'], 'fetch HTTP 403')
        self.render.assert_called_once_with(URL)
        self.run.assert_not_called()
        self.traf.extract.assert_called_once_with(
            '<html>Rendered</html>', url=URL, output_format='markdown',
            include_links=True, include_formatting=True)

    def test_render_thin_and_raw_blocked_chains_errors(self):
        self.enable_render('<h1>Prove your humanity</h1>' + 'h' * 50_000)
        self.traf.extract.return_value = 'm' * 499
        result = self.extract()
        self.assertEqual(result['content'], '')
        self.assertEqual(result['error'],
                         'static: fetch HTTP 403; render: thin extraction (499 chars from 50028 HTML); '
                         'raw: block marker: prove your humanity')
        self.run.assert_not_called()

    def test_render_exceptions_fail_and_release_semaphore(self):
        for exc in (subprocess.TimeoutExpired('chromium', 30), OSError('cannot start')):
            with self.subTest(exception=type(exc).__name__):
                self.enable_render()
                self.render.side_effect = exc
                result = self.extract()
                self.assertEqual(result['content'], '')
                self.assertIn('render:', result['error'])
                acquired = []
                try:
                    for _ in range(p.RENDER_MAX_CONCURRENCY):
                        acquired.append(p._render_semaphore.acquire(blocking=False))
                    self.assertTrue(all(acquired))
                finally:
                    for success in acquired:
                        if success:
                            p._render_semaphore.release()

    def test_missing_chromium_skips_render_subprocess(self):
        self.get.return_value.status_code = 403
        self.assert_failed('render: chromium not found')

    def test_render_nonzero_and_empty_output_failure(self):
        for code, html, reason in ((1, 'HTML', 'exited with status 1'),
                                   (0, '  ', 'empty HTML')):
            with self.subTest(code=code):
                self.enable_render()
                self.render.return_value = ('', reason)
                result = self.extract()
                self.assertEqual(result['content'], '')
                self.assertIn(reason, result['error'])

    def test_render_missing_dependency_allows_raw_rescue(self):
        self.enable_render('<p>' + CONTENT + '</p>')
        with patch.object(p, 'trafilatura', None):
            result = self.extract()
        self.assertEqual(result['metadata']['rescued_from'], 'local-render-raw')
        self.assertIn('render: missing extraction dependency: trafilatura',
                      result['metadata']['backend_error'])
        self.run.assert_not_called()

    def test_static_and_render_thin_raw_success(self):
        html = '<h1>Article</h1><p>' + 'Readable content. ' * 3000 + '</p>'
        self.enable_render(html)
        self.get.return_value.status_code = 200
        self.get.return_value.text = html
        self.traf.extract.return_value = 'm' * 200
        result = self.extract()
        self.assertEqual(result['metadata']['rescued_from'], 'local-render-raw')
        self.assertTrue(result['content'].startswith('# Article'))
        self.assertGreater(len(result['content']), p.MIN_CONTENT_CHARS)
        self.assertIn('static: thin extraction', result['metadata']['backend_error'])
        self.assertIn('render: thin extraction', result['metadata']['backend_error'])
        self.assertEqual(self.traf.extract.call_count, 2)
        self.run.assert_not_called()

    def test_raw_head_config_ignored(self):
        for body_tag in ('body', 'BoDy'):
            with self.subTest(body_tag=body_tag):
                self.run.reset_mock()
                self.enable_render(
                    '<html><head><script>{"captchaApiKey": "config"}</script></head>'
                    '<' + body_tag + ' class="page"><h1>Article</h1><p>'
                    + 'Readable content. ' * 30 + '</p></' + body_tag + '></html>')
                self.traf.extract.return_value = 'short'
                result = self.extract()
                self.assertNotIn('error', result)
                self.assertEqual(result['metadata']['rescued_from'], 'local-render-raw')
                self.assertTrue(result['content'].startswith('# Article'))
                self.assertNotIn('captcha', result['content'].lower())
                self.assertNotIn('block marker', result['metadata']['backend_error'])
                self.run.assert_not_called()

    def test_raw_element_blocks_removed(self):
        real_text = 'Readable main content. ' * 20
        for tag in ('script', 'style', 'noscript', 'svg', 'iframe'):
            for casing in (str.lower, str.upper):
                with self.subTest(tag=tag, casing=casing.__name__):
                    element = casing(tag)
                    secret = 'secret' + tag.title()
                    html = ('<html><body><p>Before block</p>'
                            f'<{element} class="inline">\nvar {secret}=1\n</{element}>'
                            '<p>' + real_text + '</p>'
                            f'<{element}>{secret}</{element}>'
                            '<p>After block</p></body></html>')
                    content, reason = p._raw_markdown(html)
                    self.assertEqual(reason, '')
                    self.assertIn(real_text.strip(), content)
                    self.assertIn('Before block', content)
                    self.assertIn('After block', content)
                    self.assertNotIn(secret, content)

    def test_raw_block_markers_fail(self):
        for marker in p.BLOCK_MARKERS:
            with self.subTest(marker=marker):
                self.run.reset_mock()
                self.enable_render('<html><head><title>Challenge</title></head><body><h1>'
                                   + marker.title() + '</h1><p>' + CONTENT + '</p></body></html>')
                self.traf.extract.return_value = 'short'
                result = self.extract()
                self.assertEqual(result['content'], '')
                self.assertIn('raw: block marker: ' + marker,
                              result['error'])
                self.run.assert_not_called()

    def test_raw_data_image_challenge_fails(self):
        self.enable_render(
            '<body><a href="https://www.reddit.com"><img src="data:image/svg+xml;base64,'
            + 'AAAA' * 1000 + '"></a><h1>Prove your humanity</h1><p>'
            + CONTENT + '</p></body>')
        self.traf.extract.return_value = 'short'
        result = self.extract()
        self.assertEqual(result['content'], '')
        self.assertEqual(result['metadata'], {'sourceURL': URL})
        self.assertIn('raw: block marker: prove your humanity',
                      result['error'])
        self.run.assert_not_called()

    def test_raw_data_images_cleaned_and_http_images_preserved(self):
        images = ('<a href="https://example.org"><img alt="inline" '
                  'src="data:image/svg+xml;base64,' + 'AAAA' * 1000 + '"></a>'
                  '<img src="data:image/png;base64,' + 'AAAA' * 1000 + '">')
        links = ('<p><img alt="secure" src="https://example.org/secure.png">'
                 '<img alt="plain" src="http://example.org/plain.png"></p>')
        content, reason = p._raw_markdown(images + links + '<p>' + CONTENT + '</p>')
        self.assertEqual(reason, '')
        self.assertNotIn('data:image', content)
        self.assertNotIn('AAAA', content)
        self.assertEqual(content.count('[image]'), 2)
        self.assertIn('[![inline]([image])](https://example.org)', content)
        self.assertIn('![secure](https://example.org/secure.png)', content)
        self.assertIn('![plain](http://example.org/plain.png)', content)
        content, reason = p._raw_markdown(images)
        self.assertEqual(content, '')
        self.assertTrue(reason.startswith('too short ('), reason)

    def test_raw_short_fails(self):
        self.enable_render('<p>short</p>')
        self.traf.extract.return_value = 'short'
        result = self.extract()
        self.assertEqual(result['content'], '')
        self.assertIn('raw: too short (5 chars)', result['error'])
        self.run.assert_not_called()

    def test_raw_optional_dependency_and_conversion_failure(self):
        for converter, reason in ((None, 'missing extraction dependency: markdownify'),
                                  (Mock(side_effect=ValueError('bad HTML')),
                                   'raw ValueError: bad HTML')):
            with self.subTest(reason=reason), patch.object(p, 'markdownify', converter):
                self.enable_render()
                self.traf.extract.return_value = 'short'
                result = self.extract()
                self.assertEqual(result['content'], '')
                self.assertIn('raw: ' + reason, result['error'])

    def test_raw_conversion_options_and_minimum(self):
        with patch.object(p, 'markdownify', return_value='  ' + 'x' * p.MIN_CONTENT_CHARS + '  ') as convert:
            self.assertEqual(p._raw_markdown('<p>content</p>'),
                             ('x' * p.MIN_CONTENT_CHARS, ''))
            convert.assert_called_once_with(
                '<p>content</p>', heading_style='ATX',
                strip=['script', 'style', 'noscript', 'svg', 'iframe'])
        self.assertEqual(p._raw_markdown('<p>' + 'x' * 2000 + ' captcha</p>')[1], '')

    def test_registration_and_contract(self):
        spec = importlib.util.spec_from_file_location('logios_plugin', Path(p.__file__).with_name('__init__.py'))
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)
        ctx = Mock()
        plugin.register(ctx)
        self.assertIsInstance(ctx.register_web_search_provider.call_args.args[0], p.LogiosProvider)
        self.assertEqual(self.provider.name, 'logios')
        self.assertEqual(self.provider.display_name, 'Logios (local extract)')
        self.assertTrue(self.provider.is_available())
        self.assertFalse(self.provider.is_keyless_available())
        self.assertFalse(self.provider.supports_search())
        self.assertTrue(self.provider.supports_extract())
        self.assertEqual(self.provider.extract([]), [])


class ChromiumDiscoveryTests(unittest.TestCase):
    def test_discovery_priority_and_missing_binary(self):
        with patch.dict(p.os.environ, {'LOGIOS_CHROMIUM': '/override',
                                       'CHROMIUM_BIN': '/secondary'}, clear=True), \
                patch.object(p.shutil, 'which', return_value='/path/chromium'), \
                patch.object(p.Path, 'is_file', autospec=True) as is_file:
            candidates = ['/override', '/secondary', '/path/chromium', '/usr/bin/chromium']
            for index, expected in enumerate(candidates):
                available = candidates[index:]
                is_file.side_effect = lambda path: str(path) in available
                self.assertEqual(p.chromium_exe(), expected)
            is_file.return_value = False
            is_file.side_effect = None
            self.assertIsNone(p.chromium_exe())


class CDPRenderTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(p, '_chromium_identity_cache', None))
        self.enterContext(patch.object(p, 'chromium_exe', return_value='/mock/chromium'))
        self.version = self.enterContext(patch.object(p.subprocess, 'run', return_value=
            subprocess.CompletedProcess([], 0, 'Chromium 156.0.8078.149', '')))
        self.proc = Mock(pid=12345, returncode=None)
        self.proc.poll.return_value = None
        self.launch = self.enterContext(patch.object(p.subprocess, 'Popen', return_value=self.proc))
        self.killpg = self.enterContext(patch.object(p.os, 'killpg'))
        self.profile = self.enterContext(patch.object(p.tempfile, 'TemporaryDirectory'))
        self.profile.return_value.__enter__.return_value = '/mock/profile'
        self.sock = self.enterContext(patch.object(p.socket, 'socket'))
        self.sock.return_value.__enter__.return_value.getsockname.return_value = ('127.0.0.1', 1234)
        self.urlopen = self.enterContext(patch.object(p.urllib.request, 'urlopen'))
        self.urlopen.return_value.__enter__.side_effect = lambda: io.StringIO(
            '{"webSocketDebuggerUrl":"ws://127.0.0.1:1234/devtools/browser/mock"}')
        self.now = 0
        self.enterContext(patch.object(p.time, 'monotonic', side_effect=lambda: self.now))
        async def sleep(delay):
            self.now += delay
        self.enterContext(patch.object(p.asyncio, 'sleep', side_effect=sleep))
        self.messages = []
        self.states = ['complete|Article|400']
        self.visible = ['Article text']
        self.state_polls = 0
        self.html = '<html><body>Real article</body></html>'
        self.stall = False
        self.protocol_error = False
        owner = self
        class WebSocket:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                owner.ws_closed = True
            async def send(self, message):
                owner.messages.append(json.loads(message))
                self.event = True
            async def recv(self):
                if owner.stall:
                    await asyncio.Future()
                if self.event:
                    self.event = False
                    return json.dumps({'method': 'Page.loadEventFired', 'params': {}})
                message = owner.messages[-1]
                method = message['method']
                result = {}
                if method == 'Target.createTarget':
                    result = {'targetId': 'target'}
                elif method == 'Target.attachToTarget':
                    result = {'sessionId': 'session'}
                elif method == 'Runtime.evaluate':
                    expression = message['params']['expression']
                    if expression.startswith('document.readyState'):
                        owner.state_polls += 1
                        value = owner.states[min(owner.state_polls - 1, len(owner.states) - 1)]
                    elif expression == 'document.documentElement.outerHTML':
                        value = owner.html
                    else:
                        value = owner.visible[min(owner.state_polls - 1, len(owner.visible) - 1)]
                    result = {'result': {'value': value}}
                if owner.protocol_error and method == 'Page.enable':
                    return json.dumps({'id': message['id'], 'error': {'message': 'failed'}})
                return json.dumps({'id': message['id'], 'result': result})
        self.ws_closed = False
        self.connect = self.enterContext(patch.object(p.websockets, 'connect', return_value=WebSocket()))

    def assert_cleaned(self):
        self.proc.terminate.assert_called_once()
        self.proc.wait.assert_any_call(timeout=5)
        self.proc.wait.assert_any_call()
        self.killpg.assert_called_once_with(12345, p.signal.SIGKILL)
        self.profile.return_value.__exit__.assert_called_once()
        acquired = [p._render_semaphore.acquire(blocking=False) for _ in range(2)]
        for success in acquired:
            if success:
                p._render_semaphore.release()
        self.assertTrue(all(acquired))

    def test_identity_protocol_and_stable_html(self):
        self.assertEqual(p._render_html(URL), (self.html, ''))
        methods = {m['method']: m for m in self.messages}
        identity = methods['Emulation.setUserAgentOverride']['params']
        self.assertNotIn('HeadlessChrome', json.dumps(identity))
        self.assertIn('Chrome/156.0.0.0', identity['userAgent'])
        meta = identity['userAgentMetadata']
        self.assertEqual(meta['brands'][:2], [
            {'brand': b, 'version': '156'} for b in ('Chromium', 'Google Chrome')])
        self.assertEqual(meta['fullVersionList'], [
            {'brand': b, 'version': '156.0.8078.149'} for b in ('Chromium', 'Google Chrome')])
        self.assertEqual(methods['Page.addScriptToEvaluateOnNewDocument']['params']['source'],
                         "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
        self.assertEqual(methods['Page.navigate']['params'], {'url': URL})
        self.assertEqual(methods['Target.attachToTarget']['params'],
                         {'targetId': 'target', 'flatten': True})
        self.assertEqual(methods['Target.closeTarget']['params'], {'targetId': 'target'})
        self.assertGreaterEqual(self.state_polls, 3)
        self.assertTrue(self.ws_closed)
        args = self.launch.call_args.args[0]
        self.assertIn('--remote-debugging-address=127.0.0.1', args)
        self.assertFalse(any(arg.startswith('--user-agent') for arg in args))
        self.assertNotIn('--dump-dom', args)
        p._chromium_identity('/mock/chromium', 30)
        self.version.assert_called_once()
        self.assert_cleaned()

    def test_block_marker_waits_for_replacement(self):
        self.visible = ['PROVE YOUR HUMANITY'] * 6 + ['Article text']
        self.assertEqual(p._render_html(URL), (self.html, ''))
        self.assertEqual(self.state_polls, 7)
        self.assert_cleaned()

    def test_persistent_wall_polls_until_deadline(self):
        self.visible = ['Just a moment']
        self.assertEqual(p._render_html(URL), (self.html, ''))
        self.assertGreaterEqual(self.now, 10)
        self.assertGreaterEqual(self.state_polls, 24)
        self.assert_cleaned()

    def test_timeout_cleans_up_and_kills_after_terminate_timeout(self):
        self.stall = True
        self.proc.wait.side_effect = [subprocess.TimeoutExpired('chromium', 5), 0]
        with patch.object(p, 'RENDER_TIMEOUT_S', 0.02), \
                patch.object(p.time, 'monotonic', REAL_MONOTONIC):
            html, error = p._render_html(URL)
        self.assertEqual(html, '')
        self.assertIn('timed out', error)
        self.assertTrue(self.ws_closed)
        self.assert_cleaned()

    def test_startup_timeout_cleans_up(self):
        self.urlopen.side_effect = OSError('not listening')
        html, error = p._render_html(URL)
        self.assertEqual(html, '')
        self.assertIn('timed out', error)
        self.connect.assert_not_called()
        self.assert_cleaned()

    def test_chromium_exits_during_startup(self):
        self.proc.poll.return_value = 1
        self.proc.returncode = 1
        self.assertIn('exited with status 1', p._render_html(URL)[1])
        self.connect.assert_not_called()
        self.assert_cleaned()

    def test_protocol_failure_closes_target(self):
        self.protocol_error = True
        html, error = p._render_html(URL)
        self.assertEqual(html, '')
        self.assertIn('Page.enable', error)
        self.assertEqual(self.messages[-1]['method'], 'Target.closeTarget')
        self.assert_cleaned()

    def test_empty_html(self):
        self.html = '  '
        self.assertEqual(p._render_html(URL), ('', 'Chromium returned empty HTML'))
        self.assert_cleaned()

    def test_bad_version_and_launch_failure(self):
        self.version.return_value.stdout = 'unknown'
        self.assertIn('unrecognized Chromium version', p._render_html(URL)[1])
        self.launch.assert_not_called()
        self.version.return_value.stdout = 'Chromium 156.0.8078.149'
        self.launch.side_effect = OSError('cannot start')
        self.assertIn('cannot start', p._render_html(URL)[1])
        self.profile.return_value.__exit__.assert_called_once()


if __name__ == '__main__':
    unittest.main()
