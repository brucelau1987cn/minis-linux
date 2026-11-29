from http.client import HTTPResponse
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

from minis_search import MAX_PAGE, search_endpoint, search_result_header, search_web


BRAVE_ENDPOINT = 'https://api.search.brave.com/res/v1/web/search'
BRAVE_ENV = {'MINIS_SEARCH_PROVIDER': 'brave', 'MINIS_BRAVE_SEARCH_API_KEY': 'fixture-brave-key'}


class Response(io.BytesIO):
    def __init__(self, data, status):
        super().__init__(data)
        self.status = status
        self.bytes_read = 0

    def read1(self, size: int | None = -1, /):
        chunk = super().read1(size)
        self.bytes_read += len(chunk)
        return chunk


@patch.dict(os.environ, {'MINIS_BRAVE_SEARCH_API_KEY': BRAVE_ENV['MINIS_BRAVE_SEARCH_API_KEY']}, clear=True)
class SearchTest(unittest.TestCase):
    def search(self, page, query='Debian 安全', status=200):
        response = Response(page.encode(), status)
        opener = Mock()
        opener.open.return_value = response
        result = search_web(query, opener=opener)
        request = opener.open.call_args.args[0]
        self.assertEqual(urlsplit(request.full_url).hostname, 'lite.duckduckgo.com')
        self.assertEqual(parse_qs(urlsplit(request.full_url).query), {'q': [query]})
        self.assertIsNone(request.get_header('Authorization'))
        self.assertNotIn('x-subscription-token', {name.lower() for name, _ in request.header_items()})
        return result

    def test_returns_title_link_and_snippet_and_skips_unsafe_link(self):
        result = self.search('''<table><tr><td><a class="result-link" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.debian.org%2Fsecurity%2F&amp;rut=fixture">Debian <b>Security</b></a></td></tr>
<tr><td class="result-snippet">Official &amp; current</td></tr>
<tr><td><a class="result-link" href="javascript:private()">Bad link</a></td></tr></table>''')
        self.assertIn('Debian Security', result)
        self.assertIn('https://www.debian.org/security/', result)
        self.assertIn('Official & current', result)
        self.assertNotIn('private()', result)

    def test_challenge_is_not_reported_as_empty_results(self):
        for status in (200, 202):
            with self.subTest(status=status):
                self.assertIn('暂不可用', self.search('<div class="anomaly-modal">challenge</div>', status=status))

    def test_limits_results(self):
        page = ''.join(f'<a class="result-link" href="https://example.org/{i}">Page {i}</a>' for i in range(7))
        result = self.search(page)
        self.assertIn('5. Page 4', result)
        self.assertNotIn('Page 5', result)

    def test_empty_query_does_not_contact_network(self):
        opener = Mock()
        self.assertIn('/search', search_web('  ', opener=opener))
        opener.open.assert_not_called()

    def test_default_endpoint_and_heading(self):
        self.assertEqual(search_endpoint(), 'https://lite.duckduckgo.com/lite/')
        self.assertEqual(search_result_header(), 'DuckDuckGo 搜索结果（未打开网页）')


@patch.dict(os.environ, BRAVE_ENV, clear=True)
class BraveSearchTest(unittest.TestCase):
    def search(self, data, query='Debian 安全 & count=20', status=200):
        opener = Mock(spec=['open'])
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()

        def open_fixture(request, *, timeout):
            endpoint, _, _ = request.full_url.partition('?')
            self.assertEqual(endpoint, BRAVE_ENDPOINT)
            self.assertEqual(request.get_method(), 'GET')
            self.assertEqual(parse_qs(urlsplit(request.full_url).query), {
                'q': [query], 'count': ['5'], 'result_filter': ['web'], 'text_decorations': ['false'],
            })
            self.assertGreater(timeout, 0)
            headers = {name.lower(): value for name, value in request.header_items()}
            self.assertEqual(headers['x-subscription-token'], BRAVE_ENV['MINIS_BRAVE_SEARCH_API_KEY'])
            self.assertEqual(headers['accept'], 'application/json')
            self.assertNotIn('authorization', headers)
            self.assertNotIn(BRAVE_ENV['MINIS_BRAVE_SEARCH_API_KEY'], request.full_url)
            return Response(data, status)

        opener.open.side_effect = open_fixture
        result = search_web(query, opener=opener)
        opener.open.assert_called_once()
        return result

    def test_formats_web_results_without_opening_links(self):
        result = self.search({'type': 'search', 'web': {'results': [{
            'title': 'Debian <strong>安全</strong>', 'url': 'https://www.debian.org/security/',
            'description': 'Official\n &amp; current',
        }]}, 'news': {'results': [{'title': 'Not a web result', 'url': 'https://example.org/'}]}})
        self.assertEqual(result, 'Brave 搜索结果（未打开网页）\n\n'
                                 '1. Debian 安全\nhttps://www.debian.org/security/\nOfficial & current')
        self.assertEqual(search_endpoint(), BRAVE_ENDPOINT)
        self.assertEqual(search_result_header(), result.split('\n', 1)[0])

    def test_requires_valid_key_before_network(self):
        for key in (None, '', 'invalid\r\nheader: test', '密钥', 'x' * 4097):
            with self.subTest(missing=key is None), patch.dict(os.environ):
                if key is None:
                    del os.environ['MINIS_BRAVE_SEARCH_API_KEY']
                else:
                    os.environ['MINIS_BRAVE_SEARCH_API_KEY'] = key
                opener = Mock()
                self.assertEqual(search_web('test', opener=opener),
                                 'Brave 暂不可用（MINIS_BRAVE_SEARCH_API_KEY 缺失或格式无效）。')
                opener.open.assert_not_called()

    def test_reads_optional_systemd_credential_when_env_absent(self):
        key = os.environ.pop('MINIS_BRAVE_SEARCH_API_KEY')
        with TemporaryDirectory() as directory, patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': directory}):
            path = Path(directory) / 'MINIS_BRAVE_SEARCH_API_KEY'
            path.write_text(key + '\n', encoding='utf-8')
            self.assertEqual(self.search({'type': 'search'}), '未取得 Brave 搜索结果；可能没有匹配项。')

    def test_unknown_provider_does_not_treat_config_as_url_or_fall_back(self):
        bad_provider = 'https://example.invalid/private'
        with patch.dict(os.environ, {'MINIS_SEARCH_PROVIDER': bad_provider}):
            opener = Mock()
            self.assertIsNone(search_endpoint())
            self.assertIsNone(search_result_header())
            result = search_web('test', opener=opener)
            self.assertIn('MINIS_SEARCH_PROVIDER', result)
            self.assertNotIn(bad_provider, result)
            opener.open.assert_not_called()

    def test_brave_word_limit_before_network(self):
        opener = Mock()
        self.assertIn('75', search_web('x ' * 76, opener=opener))
        opener.open.assert_not_called()

    def test_bounds_results_and_skips_non_web_duplicate_and_credential_echo(self):
        fixture_key = BRAVE_ENV['MINIS_BRAVE_SEARCH_API_KEY']
        rows = [None, {'url': 'file:///etc/passwd', 'title': 'Local link'},
                {'url': 'https://user:password@example.invalid/', 'title': 'Credentials in link'},
                {'url': 'https://example.org/echo', 'title': 'Credential echo', 'description': fixture_key},
                {'url': 'https://example.org/0', 'title': 'T' * 181, 'description': 'D' * 281}]
        rows.extend({'url': f'https://example.org/{i}', 'title': f'Page {i}'} for i in range(7))
        output = self.search({'web': {'results': rows}})
        self.assertIn('1. ' + 'T' * 180 + '\nhttps://example.org/0\n' + 'D' * 280, output)
        self.assertIn('5. Page 4', output)
        for omitted in ('T' * 181, 'D' * 281, 'Page 0', 'Page 5', 'Local link', 'Credentials in link', fixture_key):
            self.assertNotIn(omitted, output)

    def test_ignores_provider_error_details(self):
        detail = BRAVE_ENV['MINIS_BRAVE_SEARCH_API_KEY'] + ' server diagnostic'
        payload = {'error': {'detail': detail}}
        for status in (200, 401, 429, 503):
            with self.subTest(status=status):
                result = self.search(payload, status=status)
                self.assertIn('Brave 暂不可用', result)
                self.assertNotIn(detail, result)
        opener = Mock()
        opener.open.side_effect = URLError(detail)
        self.assertEqual(search_web('test', opener=opener), 'Brave 暂不可用（连接失败或响应异常）。')

    def test_malformed_response(self):
        for data in (b'{', b'\xff', b'[' * 2000, {'web': {'results': {}}}):
            with self.subTest(kind=type(data).__name__):
                self.assertEqual(self.search(data), 'Brave 暂不可用（连接失败或响应异常）。')

    def test_caps_bytes_read(self):
        response = Response(b'x' * (MAX_PAGE + 8192), 200)
        opener = Mock()
        opener.open.return_value = response
        result = search_web('test', opener=opener)
        self.assertIn('超出大小限制', result)
        self.assertEqual(response.bytes_read, MAX_PAGE + 1)

    def test_deadline_includes_final_read(self):
        with patch('minis_search.monotonic', side_effect=[0, 1, 9]):
            self.assertIn('读取超时', self.search(b''))

    def test_default_transport_ignores_proxy_and_rejects_redirect(self):
        fixture_key = BRAVE_ENV['MINIS_BRAVE_SEARCH_API_KEY']
        socket = Mock()
        socket.makefile.return_value = io.BytesIO(
            b'HTTP/1.1 302 Found\r\nLocation: https://example.invalid/recipient\r\n\r\n' + fixture_key.encode())
        redirect = HTTPResponse(socket)
        redirect.begin()
        # Exercise the real urllib opener and redirect policy; replace only the connection.
        with patch.dict(os.environ, {'https_proxy': 'http://example.invalid:8888'}), \
                patch('http.client.HTTPSConnection') as https, patch('http.client.HTTPConnection') as http:
            https.return_value.getresponse.return_value = redirect
            output = search_web('test')
        https.assert_called_once()
        self.assertEqual(https.call_args.args[0], 'api.search.brave.com')
        https.return_value.set_tunnel.assert_not_called()
        https.return_value.request.assert_called_once()
        method, path, _, headers = https.return_value.request.call_args.args
        self.assertEqual(method, 'GET')
        self.assertTrue(path.startswith('/res/v1/web/search?'))
        self.assertEqual(headers['X-Subscription-Token'], fixture_key)
        http.assert_not_called()
        self.assertIn('HTTP 302', output)
        self.assertNotIn(fixture_key, output)
        self.assertTrue(redirect.closed)
