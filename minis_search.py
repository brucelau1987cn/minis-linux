"""Explicit web search. Never fetch result URLs."""
from html.parser import HTMLParser
import http.client
import json
import os
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from minis import NoRedirect, safe_display

SEARCH_URL = 'https://lite.duckduckgo.com/lite/'
BRAVE_SEARCH_URL = 'https://api.search.brave.com/res/v1/web/search'
_BRAVE_KEY_NAME = 'MINIS_BRAVE_SEARCH_API_KEY'
_PROVIDERS = {'duckduckgo': ('DuckDuckGo', SEARCH_URL), 'brave': ('Brave', BRAVE_SEARCH_URL)}
MAX_PAGE = 512 * 1024
MAX_RESULTS = 5


def _search_provider():
    return _PROVIDERS.get(os.environ.get('MINIS_SEARCH_PROVIDER') or 'duckduckgo')


def search_endpoint():
    """Return the selected fixed HTTPS endpoint, or None for invalid config."""
    provider = _search_provider()
    return provider[1] if provider else None


def _result_header(name):
    return f'{name} 搜索结果（未打开网页）'


def search_result_header():
    """Return the current backend's success heading, or None for invalid config."""
    provider = _search_provider()
    return _result_header(provider[0]) if provider else None


def _brave_key():
    value = os.environ.get(_BRAVE_KEY_NAME)
    directory = os.environ.get('CREDENTIALS_DIRECTORY')
    if value is None and directory:
        try:
            with (Path(directory) / _BRAVE_KEY_NAME).open(encoding='utf-8') as stream:
                value = stream.read(4098).removesuffix('\n')
        except (OSError, ValueError):
            return None
    if value and len(value) <= 4096 and all(33 <= ord(c) <= 126 for c in value):
        return value
    return None


def result_url(href, *, unwrap=True):
    try:
        u = urlsplit(href)
        if (unwrap and u.netloc in ('duckduckgo.com', 'lite.duckduckgo.com') and u.path == '/l/'
                and u.scheme in ('', 'https')):
            href = parse_qs(u.query, max_num_fields=16).get('uddg', [''])[0]
            u = urlsplit(href)
        if (u.scheme in ('http', 'https') and u.hostname and u.username is None and u.password is None
                and len(href) <= 1024 and all(c.isprintable() and not c.isspace() for c in href)):
            return href
    except ValueError:
        pass
    return ''


class LiteResults(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.seen = set()
        self.pending = ''
        self.active = ''
        self.parts = []
        self.attach_snippet = False
        self.challenge = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get('class') or '').split()
        if ('anomaly-modal' in ' '.join(classes)
                or attrs.get('id') in ('challenge-form', 'img-form')):
            self.challenge = True
        if tag == 'a' and 'result-link' in classes:
            self.pending = result_url(attrs.get('href') or '')
            self.active, self.parts = 'a', []
            self.attach_snippet = False
        elif tag == 'td' and 'result-snippet' in classes and self.attach_snippet:
            self.active, self.parts = 'td', []

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if not self.active or tag != self.active:
            return
        text = safe_display(' '.join(''.join(self.parts).split()))
        if tag == 'a':
            if self.pending and text and self.pending not in self.seen and len(self.rows) < MAX_RESULTS:
                self.rows.append([text[:180], self.pending, ''])
                self.seen.add(self.pending)
                self.attach_snippet = True
        else:
            self.rows[-1][2] = text[:280]
            self.attach_snippet = False
        self.active, self.parts = '', []


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def _plain_text(value):
    if not isinstance(value, str):
        return ''
    parser = _PlainText()
    parser.feed(value)
    parser.close()
    return safe_display(' '.join(''.join(parser.parts).split()))


def _brave_rows(data, key):
    payload = json.loads(data.decode('utf-8'))
    if not isinstance(payload, dict) or 'error' in payload:
        raise ValueError('Invalid Brave response')
    # The API omits the web section when no web results are available.
    web = payload.get('web', {})
    results = web.get('results', []) if isinstance(web, dict) else None
    if not isinstance(results, list):
        raise ValueError('Invalid Brave results')
    rows, seen = [], set()
    for entry in results:
        if not isinstance(entry, dict) or not isinstance(entry.get('url'), str):
            continue
        url = result_url(entry['url'], unwrap=False)
        if not url or url in seen:
            continue
        title = _plain_text(entry.get('title'))
        description = _plain_text(entry.get('description'))
        if not title or any(key in field for field in (title, url, description)):
            continue
        rows.append((title[:180], url, description[:280]))
        seen.add(url)
        if len(rows) == MAX_RESULTS:
            break
    return rows


def search_web(query, *, opener=None):
    """Search with the default transport or a trusted fixed-endpoint opener."""
    query = query.strip()
    if not query or len(query) > 240 or not query.isprintable():
        return '用法：/search 关键词（最多 240 个字符，不带控制字符）。'
    provider = _search_provider()
    if provider is None:
        return 'MINIS_SEARCH_PROVIDER 无效；请选择 duckduckgo 或 brave。'
    name, endpoint = provider
    brave = endpoint == BRAVE_SEARCH_URL
    params = {'q': query}
    headers = {'User-Agent': 'Minis-Linux (+https://github.com/brucelau1987cn/minis-linux)',
               'Accept': 'application/json' if brave else 'text/html'}
    key = None
    if brave:
        if len(query.split()) > 75:
            return '用法：/search 关键词（Brave 最多 75 个词）。'
        key = _brave_key()
        if key is None:
            return 'Brave 暂不可用（MINIS_BRAVE_SEARCH_API_KEY 缺失或格式无效）。'
        params.update(count=MAX_RESULTS, result_filter='web', text_decorations='false')
        headers['Accept-Encoding'] = 'identity'
    request = Request(endpoint + '?' + urlencode(params), headers=headers)
    if key is not None:
        request.add_unredirected_header('X-Subscription-Token', key)
    if opener is None:
        opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        deadline = monotonic() + 8
        with opener.open(request, timeout=5) as response:
            if response.status != 200:
                return _http_failure(name, response.status)
            data = bytearray()
            while len(data) <= MAX_PAGE:
                if monotonic() >= deadline:
                    return f'{name} 暂不可用（读取超时）。'
                chunk = response.read1(min(32768, MAX_PAGE + 1 - len(data)))
                if monotonic() >= deadline:
                    return f'{name} 暂不可用（读取超时）。'
                if not chunk:
                    break
                data.extend(chunk)
        if len(data) > MAX_PAGE:
            return f'{name} 暂不可用（返回内容超出大小限制）。'
        if key is not None:
            rows = _brave_rows(data, key)
        else:
            page = LiteResults()
            page.feed(data.decode('utf-8', errors='replace'))
            page.close()
            if page.challenge:
                return 'DuckDuckGo 暂不可用（返回了验证页），本次未返回搜索结果。'
            rows = page.rows
    except HTTPError as exc:
        exc.close()
        return _http_failure(name, exc.code)
    except (OSError, ValueError, http.client.HTTPException, RecursionError, AssertionError):
        return f'{name} 暂不可用（连接失败或响应异常）。'
    if not rows:
        if brave:
            return '未取得 Brave 搜索结果；可能没有匹配项。'
        return '未取得 DuckDuckGo 搜索结果；可能没有匹配项，或返回页面不受支持。'
    entries = [f'{i}. {title}\n{url}' + (f'\n{snippet}' if snippet else '')
               for i, (title, url, snippet) in enumerate(rows, 1)]
    return _result_header(name) + '\n\n' + '\n\n'.join(entries)


def _http_failure(name, status):
    if type(status) is int and 100 <= status <= 599:
        return f'{name} 暂不可用（HTTP {status}），本次未返回搜索结果。'
    return f'{name} 暂不可用（响应异常）。'
