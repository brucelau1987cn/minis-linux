"""Look up public web data only from the current, original owner prompt.

An empty result means ordinary chat; a result without sources is a local status.
For a successful lookup, use model_data only in an isolated user-role message;
source_footer is for local display, never for the model or conversation history.
"""
import codecs
from contextlib import contextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
import http.client
import io
import ipaddress
from queue import Empty, Queue
import re
import socket
import ssl
from threading import BoundedSemaphore, Thread
from time import monotonic
from urllib.parse import quote, unquote, urlsplit

_MAX_URL = 2048
_MAX_BODY = 512 * 1024
_MAX_WIRE = _MAX_BODY + 256 * 1024  # Includes headers and transfer framing.
_MAX_TEXT = 8000
_TIMEOUT = 8.0
_DNS_TIMEOUT = 3.0
_DNS_SLOTS = BoundedSemaphore(4)
_USER_AGENT = 'Minis-Linux (+https://github.com/brucelau1987cn/minis-linux)'
_URL = re.compile(r'''https?://[^\s<>"`“”‘’「」『』《》。，、；！？）】]+''',
                  re.IGNORECASE)
# The privacy scan also covers punctuation that the command grammar won't
# accept, so declining a read doesn't send a suspect link to normal chat.
_URL_TEXT = re.compile(r'''https?://[^\s<>"`“”‘’「」『』《》]+''', re.IGNORECASE)
_ZH_SEARCH = re.compile(
    r'^(?P<polite>请(?:你)?\s*(?:帮(?:我|忙)\s*)?|帮(?:我|忙)\s*)?'
    r'(?:(?:上网|联网|在网上|网上|网络|网页)\s*(?:搜索|搜(?:寻)?|查(?:找|询)?|检索)'
    r'|搜索|搜寻|搜)(?P<once>\s*(?:一下|一搜))?'
)
_EN_SEARCH = re.compile(
    r'^(?:(?:could|can|would|will) you\s+)?(?:please\s+)?'
    r'(?:search\s+(?:(?:the (?:web|internet)|online)(?:\s+for)?|for)'
    r'|(?P<lookup>look up)(?=\s+.+\s+(?:online|on the web)[?.!]*$)|web search|search(?=[:：]))(?=\s|[:：]|$)',
    re.IGNORECASE,
)
_SEARCH_COMMAND = re.compile(r'^/search(?:[ \t]+|$)')
# Shorthand is limited to a single location and a weather topic. Use an
# explicit search command for arbitrary topics; do not forward prose tails.
_ZH_WEATHER_LOOKUP = re.compile(
    r'^(?:麻烦\s*)?(?:请(?:你)?\s*)?(?:帮我\s*)?(?:查一下|查一查|查查|查询|查(?!找|看|阅))\s*[:：]?\s*'
    r'(?P<query>(?:今天|明天|后天|现在|本周|周末)?[\u3400-\u9fff]{2,12}?'
    r'(?:今天|明天|后天|现在|本周|周末)?的?(?:天气(?:预报)?|气温|空气质量))\s*[？?。！!]?$')
_LOCAL_TOPIC = re.compile(r'本地|工作区|文件|历史|记忆|内部|内网|日志|配置|客户|表中|表里|数据|里的|里面|私有|私密|不公开|'
                          r'\b(?:private|internal|confidential|intranet|localhost|workspace|our|my|company-only)\b', re.I)
_ZH_LOOKUP_PREFIX = re.compile(r'^(?:麻烦\s*)?(?:请(?:你)?\s*)?(?:帮我\s*)?'
                               r'(?:查一下|查一查|查查|查询)\s*[:：]?\s*')
_FRESH = re.compile(r'今天|明天|后天|今晚|本周|周末|现在|目前|最近|最新|实时|当前|刚刚|'
                    r'\b(?:today|tomorrow|tonight|latest|current|recent|right now|this week)\b', re.I)
_PUBLIC_TOPIC = re.compile(r'天气|气温|下雨|降雨|台风|空气质量|汇率|股价|油价|金价|'
                           r'新闻|安全公告|漏洞公告|版本|比赛|比分|赛程|积分榜|总统|首相|总理|开放时间|营业时间|几点开(?:门|放)|'
                           r'\b(?:weather|rain|forecast|exchange rate|stock price|news|advisories|version|release|scores?|'
                           r'standings|league table|president|prime minister|opening hours|open(?:s|ing)? today|clos(?:e|es|ing) today)\b', re.I)
_QUESTION = re.compile(r'[？?]\s*$|吗$|多少$|怎么样$|如何$|是什么$|有哪些$')
_NO_WEB = re.compile(
    r'(?:不要|别|不必|不用|无需|无需再|禁止|不准|请勿|不能)\s*(?:再\s*)?'
    r'(?:(?:在)?(?:网上|互联网上|网络上|在线|线上)\s*(?:查|搜|找|检索|浏览)|'
    r'上网|联网|搜索|查(?:询|阅)?网页|查网|用网)|'
    r'(?:do\s+not|don[’\']t|never|no\s+need\s+to|without)\s+(?:\w+\s+){0,2}'
    r'(?:brows(?:e|ing)|go(?:ing)?\s+online|search(?:ing)?\s+(?:the\s+web|online|the\s+internet)|'
    r'us(?:e|ing)\s+(?:the\s+)?(?:web|internet|online\s+sources)|'
    r'look(?:ing)?\s+(?:(?:it|this|that|anything)\s+)?up\s+(?:online|on\s+the\s+(?:web|internet)))\b|'
    r'\b(?:offline only|no (?:web|internet|online lookup))\b|仅离线|只离线', re.I)
_ZH_READ = re.compile(r'^(?:请(?:你)?\s*)?(?:帮我\s*)?(?:打开|读取|阅读|读|总结|摘要|概括)(?:一下)?\s*[:：]?\s*')
_EN_READ = re.compile(r'^(?:(?:could|can|would|will) you\s+)?(?:please\s+)?'
                      r'(?:open|read|summari[sz]e)(?:\s+(?:this|the)\s+(?:page|link|url))?'
                      r'(?:\s+|[:：]\s*)', re.IGNORECASE)
_MARKDOWN_LINK = re.compile(r'\[[^\[\]\r\n]*\]\((.+)\)')
# Small allowlist for ordinary public URL options; unknown parameters are not
# presumed public, even if they do not look like known signing parameters.
_PUBLIC_OPTIONS = {'q', 'page', 'view', 'lang', 'hl', 'id', 'v', 'format', 'sort', 'tab'}
_PUBLIC_SLUG = re.compile(r'[\w.\-]{1,48}')
_CREDENTIAL_WORD = (r'(?:tokens?|auth(?:orization)?|oauth2?|api[-_ ]?key|secrets?|pass(?:word|wd)|'
                    r'credentials?|signed|sig|signatures?|invite|invitation|magic[_-]?link|session(?:id)?|'
                    r'reset[_-]?password|password[_-]?reset)')
_CREDENTIAL_SEGMENT = re.compile(rf'(?:^|[/;:=._-]){_CREDENTIAL_WORD}(?:$|[/;:=._-])', re.IGNORECASE)
_CREDENTIAL_QUERY = re.compile(rf'\b{_CREDENTIAL_WORD}\s*(?:[:：=]|\bis\s+\S)|\bbearer\s+\S|'
                               r'(?:密钥|口令|密码|凭据)\s*(?:是|为|[:：=])\s*\S', re.IGNORECASE)
_IMPLICIT_CREDENTIAL = re.compile(r'\b(?:api[-_ ]?key|access[-_ ]?token|authorization|password|passwd|credential)\b|'
                                  r'密钥|口令|密码|凭据', re.I)
_MIXED_QUERY = re.compile(r'[？！?!。；;“”"`]|(?<!\w)[.:](?:\s|$)|\S[.:]\s|\S@\S')
_OPAQUE_SEGMENT = re.compile(r'(?:[a-fA-F0-9]{24,}|[a-zA-Z0-9_-]{32,})')
_DNS_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
_INTERNAL = {'alt', 'arpa', 'corp', 'example', 'home', 'internal', 'intranet', 'invalid',
             'lan', 'local', 'localdomain', 'localhost', 'onion', 'test'}
_SPECIAL_V4 = tuple(map(ipaddress.ip_network, ('192.0.0.0/24', '192.88.99.0/24', '168.63.129.16/32')))
_SPECIAL_V6 = tuple(map(ipaddress.ip_network, ('2001::/23', '2002::/16', '3fff::/20')))
_V6_UNICAST = ipaddress.ip_network('2000::/3')
_MEDIA = {'text/plain', 'text/html', 'application/xhtml+xml'}
_CHARSETS = {'utf-8', 'utf-8-sig', 'utf-16', 'utf-16-be', 'utf-16-le', 'ascii', 'iso8859-1', 'cp1252',
             'gb18030', 'gbk', 'gb2312', 'big5', 'big5hkscs', 'shift_jis', 'euc_jp', 'euc_kr'}


class _WebContext(str):
    source_footer: str
    model_data: dict

    def __new__(cls, text, sources=(), *, kind='read', documents=()):
        value = super().__new__(cls, text)
        value.model_data = {'operation': kind, 'untrusted_web_data': list(documents) or [{'text': text}]}
        value.source_footer = ('来源：\n' + '\n'.join(f'{n}. {url}' for n, url in sources)
                               if sources else '')
        return value


class _WebError(ValueError):
    pass


@dataclass(frozen=True)
class _Target:
    host: str
    authority: str
    port: int
    tls: bool
    path: str
    literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None


def _search_query(prompt):
    match = _SEARCH_COMMAND.match(prompt)
    if match:
        return prompt[match.end():].strip()
    match = _ZH_SEARCH.match(prompt)
    if match:
        rest = prompt[match.end():]
        if (not (match['polite'] or match['once'])
                and rest and not (rest[0].isspace() or rest[0] in ':：')):
            return None
        return rest.lstrip(' :：\t').strip()
    match = _EN_SEARCH.match(prompt)
    if match:
        rest = prompt[match.end():].lstrip(' :：\t').strip()
        if match['lookup']:
            rest = re.sub(r'\s+(?:online|on the web)[?.!]*$', '', rest, flags=re.IGNORECASE)
        return rest.rstrip('?').rstrip()
    match = _ZH_WEATHER_LOOKUP.fullmatch(prompt)
    if match and not _LOCAL_TOPIC.search(match['query']):
        return match['query']
    if len(prompt) > 160 or any(not ch.isprintable() for ch in prompt):
        return None
    lookup = _ZH_LOOKUP_PREFIX.match(prompt)
    query = prompt[lookup.end() if lookup else 0:].rstrip('？?。！!').strip()
    # An automatic lookup may send one short question, not notes, pasted
    # context, or multiple sentences. Explicit /search remains available.
    if (_LOCAL_TOPIC.search(query) or _IMPLICIT_CREDENTIAL.search(query)
            or _URL_TEXT.search(query) or _MIXED_QUERY.search(query) or prompt.startswith('/')):
        return None
    if (lookup or _QUESTION.search(prompt)) and _FRESH.search(prompt) and _PUBLIC_TOPIC.search(prompt):
        return query
    return None


def is_search_command(text):
    return bool(_SEARCH_COMMAND.match(text.strip()))


def _read_url(prompt, links):
    # Deliberately a narrow grammar: the entire message (after an optional
    # read verb) is a single raw, angle-bracketed, or Markdown link.
    if len(links) != 1 or len(prompt.splitlines()) > 1:
        return ''
    verb = _ZH_READ.match(prompt) or _EN_READ.match(prompt)
    value = prompt[verb.end():] if verb else prompt
    if value.startswith('<') and value.endswith('>'):
        value = value[1:-1]
    elif link := _MARKDOWN_LINK.fullmatch(value):
        value = link[1]
        if value.startswith('<') and value.endswith('>'):
            value = value[1:-1]
    return value if _URL.fullmatch(value) else ''


def _public_slug(value):
    return (bool(_PUBLIC_SLUG.fullmatch(value)) and not _CREDENTIAL_SEGMENT.search(value)
            and not _OPAQUE_SEGMENT.fullmatch(value))


def _potentially_sensitive(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return True
    path = unquote(parts.path)
    if ('@' in parts.netloc or '%' in parts.netloc or '%' in path
            or _CREDENTIAL_SEGMENT.search(path)
            or any(_OPAQUE_SEGMENT.fullmatch(segment) for segment in path.split('/'))):
        return True
    if parts.fragment and not _public_slug(unquote(parts.fragment)):
        return True
    keys = set()
    for option in parts.query.split('&') if parts.query else ():
        key, sep, value = option.partition('=')
        key = unquote(key).lower()
        if not sep or key not in _PUBLIC_OPTIONS or key in keys or not _public_slug(unquote(value)):
            return True
        keys.add(key)
    return False


def without_urls(text):
    # URLs shown to the owner come only from the checked source ledger. Text
    # in titles/snippets/pages may itself contain arbitrary URL strings.
    return _URL_TEXT.sub('[链接省略]', text)


def _global(ip):
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        return False
    if ip.version == 4:
        return not any(ip in net for net in _SPECIAL_V4)
    # Public unicast only; exclude mapped, translation and transition ranges.
    return ip in _V6_UNICAST and not any(ip in net for net in _SPECIAL_V6)


def _target(url):
    if (not 0 < len(url) <= _MAX_URL or '\\' in url
            or any(c.isspace() or not c.isprintable() for c in url)
            or len(url.encode('utf-16-le')) // 2 > _MAX_URL):
        raise _WebError('网址格式不受支持')
    parts = urlsplit(url)
    tls = parts.scheme == 'https'
    port = 443 if tls else 80
    if (parts.scheme not in ('http', 'https') or not parts.hostname
            or any(c in parts.netloc for c in '@%')
            or parts.port not in (None, port)):
        raise _WebError('仅支持无凭据的标准端口 HTTP(S) 网址')
    host = parts.hostname
    # Match the entire authority (urlsplit alone accepts some trailing junk).
    authority = f'[{host}]' if ':' in host else host
    if parts.netloc.lower() not in (authority, f'{authority}:{port}'):
        raise _WebError('网址格式不受支持')
    host = host.removesuffix('.')
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _global(literal):
            raise _WebError('目标不是公网地址')
    else:
        host = host.encode('idna').decode('ascii').lower()
        labels = host.split('.')
        if (len(host) > 253 or len(labels) < 2 or labels[-1] in _INTERNAL
                or any(label == 'localhost' for label in labels)
                or re.fullmatch(r'(?:[0-9]+|0x[0-9a-f]+)', labels[-1])
                or any(not _DNS_LABEL.fullmatch(label) for label in labels)):
            raise _WebError('目标不是公网域名')
    authority = f'[{host}]' if ':' in host else host
    if parts.port is not None:
        authority += f':{port}'
    path = quote(parts.path or '/', safe="/%:@!$&'()*+,;=")
    if parts.query:
        path += '?' + quote(parts.query, safe="/%?:@!$&'()*+,;=")
    return _Target(host, authority, port, tls, path, literal)


def _remaining(deadline):
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError('web deadline expired')
    return left


def _addresses(target, deadline):
    if target.literal is not None:
        return [target.literal]
    if not _DNS_SLOTS.acquire(blocking=False):
        raise TimeoutError('web resolver busy')
    result = Queue(1)

    def resolve():
        try:
            # Absolute DNS name avoids resolver suffix expansion into local domains.
            result.put(socket.getaddrinfo(target.host + '.', target.port, type=socket.SOCK_STREAM,
                                          proto=socket.IPPROTO_TCP))
        except OSError as exc:
            result.put(exc)
        finally:
            _DNS_SLOTS.release()

    try:
        Thread(target=resolve, daemon=True).start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise _WebError('无法启动域名解析') from None
    # libc DNS is not cancellable; only the bounded resolver workers may outlive the turn.
    try:
        rows = result.get(timeout=min(_DNS_TIMEOUT, _remaining(deadline)))
    except Empty:
        raise TimeoutError('web DNS timed out') from None
    if isinstance(rows, OSError):
        raise rows
    if not 1 <= len(rows) <= 64:
        raise _WebError('域名解析结果为空或过多')
    ips = []
    for family, _, _, _, address in rows:
        ip = ipaddress.ip_address(address[0])
        if (family != (socket.AF_INET6 if ip.version == 6 else socket.AF_INET)
                or address[1] != target.port
                or (isinstance(ip, ipaddress.IPv6Address) and (ip.scope_id or address[3]))
                or not _global(ip)):
            raise _WebError('域名解析中含有非公网地址')
        if ip not in ips:
            ips.append(ip)
    return ips


def _connect(target, deadline):
    for ip in _addresses(target, deadline)[:4]:
        family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        endpoint = (str(ip), target.port, 0, 0) if ip.version == 6 else (str(ip), target.port)
        sock = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        try:
            sock.settimeout(min(2, _remaining(deadline)))
            sock.connect(endpoint)  # Numeric, already validated; no second hostname lookup.
        except OSError:
            sock.close()
            continue
        return sock
    raise OSError('no validated address accepted the connection')


class _BoundedReader(io.RawIOBase):
    """Put the total deadline and wire bound below HTTP header/chunk parsing."""
    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline
        self.budget = _MAX_WIRE

    def readable(self):
        return True

    def readinto(self, buf):
        if self.budget <= 0:
            raise _WebError('响应超出大小限制')
        self.sock.settimeout(_remaining(self.deadline))
        size = self.sock.recv_into(memoryview(buf)[:self.budget])
        self.budget -= size
        return size

    def makefile(self, mode):
        return io.BufferedReader(self)


def _check_headers(response, media=_MEDIA):
    headers = response.headers
    if len(headers.get_all('Content-Type', [])) != 1 or headers.get_content_type() not in media:
        raise _WebError('不支持的网页内容类型')
    if any(item.strip().lower() != 'identity' for item in headers.get_all('Content-Encoding', [])):
        raise _WebError('不支持压缩响应')
    transfer = [value.strip().lower() for value in headers.get_all('Transfer-Encoding', [])]
    lengths = headers.get_all('Content-Length', [])
    if transfer not in ([], ['chunked']) or (transfer and lengths) or len(lengths) > 1:
        raise _WebError('不支持的响应格式')
    if lengths and (response.length is None or not re.fullmatch(r'[0-9]+', lengths[0].strip())):
        raise _WebError('不支持的响应格式')
    if response.length is not None and response.length > _MAX_BODY:
        raise _WebError('响应超出大小限制')


@contextmanager
def _get(target, *, brave_token=None):
    accept = 'text/html, text/plain, application/xhtml+xml'
    auth = ''
    if brave_token is not None:
        if (not target.tls or target.authority != 'api.search.brave.com'
                or not target.path.startswith('/res/v1/web/search?')
                or not re.fullmatch(r'[!-~]{1,4096}', brave_token)):
            raise _WebError('不支持的认证搜索端点或凭据格式')
        accept = 'application/json'
        auth = f'X-Subscription-Token: {brave_token}\r\n'
    deadline = monotonic() + _TIMEOUT
    sock = _connect(target, deadline)
    try:
        sock.settimeout(_remaining(deadline))
        if target.tls:
            # Unlike create_default_context(), this never honors SSLKEYLOGFILE.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            sock.settimeout(_remaining(deadline))
            sock = context.wrap_socket(sock, server_hostname=target.host)
        sock.settimeout(_remaining(deadline))
        sock.sendall((f'GET {target.path} HTTP/1.1\r\nHost: {target.authority}\r\n'
                      f'User-Agent: {_USER_AGENT}\r\nAccept: {accept}\r\n{auth}'
                      'Accept-Encoding: identity\r\nConnection: close\r\n\r\n').encode('ascii'))
        # HTTPResponse uses only the socket-like makefile() API.
        reader = _BoundedReader(sock, deadline)
        with http.client.HTTPResponse(reader, method='GET') as response:  # type: ignore[arg-type]
            response.begin()
            if response.status == 200:
                _check_headers(response, {'application/json'} if brave_token is not None else _MEDIA)
            yield response
            if response.status == 200 and response.length not in (None, 0):
                raise _WebError('响应不完整')
    finally:
        sock.close()


class _SearchOpener:
    def __init__(self, endpoint):
        self.endpoint = endpoint

    def open(self, request, *, timeout):
        # Only minis_search may construct the outbound search target.
        if not request.full_url.startswith(self.endpoint + '?'):
            raise _WebError('不支持的搜索端点')
        target = _target(request.full_url)
        from minis_search import BRAVE_SEARCH_URL
        if self.endpoint == BRAVE_SEARCH_URL:
            token = request.get_header('X-subscription-token')
            if not token:
                raise _WebError('缺少搜索凭据')
            return _get(target, brave_token=token)
        return _get(target)


def _search(query):
    # Lazy import: minis_search imports minis, which may in turn import this module.
    import minis_search

    # Use the existing search implementation and its stable result-line format.
    endpoint = minis_search.search_endpoint()
    text = minis_search.search_web(query, opener=_SearchOpener(endpoint) if endpoint else None)
    header = minis_search.search_result_header()
    if not header or not text.startswith(header + '\n\n'):
        return _WebContext(text, kind='search')
    sources, documents = [], []
    for block in text.split('\n\n')[1:]:
        title_line, url, *snippet = block.split('\n')
        number, _, title = title_line.partition('. ')
        try:
            _target(url)  # Syntax and literals only: never resolve or open result links.
        except ValueError:
            continue
        if _potentially_sensitive(url):
            continue
        number = int(number)
        sources.append((number, url))
        documents.append({'source': number, 'title': without_urls(title),
                          'snippet': without_urls(' '.join(snippet))})
    if not documents:
        return _WebContext('未取得可引用的公开搜索结果；未打开结果网页。', kind='search')
    return _WebContext(header + '\n\n' + '\n'.join(row['snippet'] for row in documents),
                       sources, kind='search', documents=documents)


class _PageText(HTMLParser):
    _SKIP = {'head', 'script', 'style', 'template', 'noscript', 'nav', 'footer', 'aside', 'svg', 'form', 'iframe'}
    _BLOCK = {'article', 'blockquote', 'br', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr', 'li', 'main',
              'p', 'pre', 'section', 'table', 'td', 'th', 'tr', 'ul', 'ol'}
    _VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}

    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip_tag = None
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if self.skip_tag:
            if tag == self.skip_tag:
                self.skip_depth += 1
            return
        if tag not in self._VOID and (tag in self._SKIP or any(
                key == 'hidden' or (key == 'aria-hidden' and (value or '').lower() == 'true')
                for key, value in attrs)):
            self.skip_tag, self.skip_depth = tag, 1
        elif tag in self._BLOCK:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if self.skip_tag:
            if tag == self.skip_tag:
                self.skip_depth -= 1
                if not self.skip_depth:
                    self.skip_tag = None
        elif tag in self._BLOCK:
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.skip_tag:
            self.parts.append(re.sub(r'\s+', ' ', data))


def _extract(target, url):
    from minis import safe_display

    try:
        with _get(target) as response:
            if response.status != 200:
                return _WebContext(f'未读取网页（HTTP {response.status}；不跟随重定向）。')
            media = response.headers.get_content_type()
            charset = response.headers.get_content_charset() or 'utf-8-sig'
            body = response.read(_MAX_BODY + 1)
        if len(body) > _MAX_BODY:
            raise _WebError('响应超出大小限制')
        try:
            charset = codecs.lookup(charset).name
        except LookupError:
            charset = 'utf-8-sig'
        text = body.decode(charset if charset in _CHARSETS else 'utf-8-sig', errors='replace')
        if media != 'text/plain':
            page = _PageText()
            page.feed(text)
            page.close()
            text = ''.join(page.parts)
        text = safe_display('\n'.join(line for raw in text.splitlines() if (line := ' '.join(raw.split()))))
        if not text:
            return _WebContext('未读取到网页正文；不执行脚本。')
    except _WebError as exc:
        return _WebContext(f'未读取网页（{exc}）。')
    except (OSError, ValueError, AssertionError, http.client.HTTPException):
        return _WebContext('未读取网页（连接失败、超时或响应异常）。')
    text = without_urls(text)
    tail = '\n（正文已截断。）' if len(text) > _MAX_TEXT else ''
    text = text[:_MAX_TEXT] + tail
    return _WebContext(text, [(1, url)], documents=[{'source': 1, 'text': text}])


def prepare_web(prompt: str) -> _WebContext:
    """At most one lookup for a public query or deliberately supplied link."""
    prompt = prompt.strip()
    if _NO_WEB.search(prompt):
        if is_search_command(prompt):
            return _WebContext('未搜索：已按你的要求跳过网页查询。', kind='search')
        # Still scan URLs for credentials before falling back to model chat.
        if any(_potentially_sensitive(match[0]) for match in _URL_TEXT.finditer(prompt)):
            return _WebContext('未联网：链接可能包含私密信息，请提供公开、无凭据的链接。')
        return _WebContext('')
    # Reject suspect URLs even in prose so the caller cannot leak them by
    # falling through to ordinary model chat. This is not a general DLP filter.
    links = [match[0] for match in _URL_TEXT.finditer(prompt)]
    query = _search_query(prompt)
    url = _read_url(prompt, links) if query is None else ''
    if any(_potentially_sensitive(link) for link in ([url] if url else links)):
        return _WebContext('未联网：链接可能包含私密信息，请提供公开、无凭据的链接。')
    if query is not None:
        if len(prompt.splitlines()) > 1:
            return _WebContext('未搜索：关键词必须在同一行。')
        if _CREDENTIAL_QUERY.search(query):
            return _WebContext('未搜索：关键词可能包含凭据，请仅输入公开关键词。', kind='search')
        try:
            for link in links:
                _target(link)  # Don't send obviously nonpublic URLs to search.
        except ValueError:
            return _WebContext('未搜索：关键词中仅允许公开的 HTTP(S) 链接。', kind='search')
        return _search(query)
    if not url:
        return _WebContext('')
    try:
        target = _target(url)
    except ValueError:
        return _WebContext('未读取网页（仅支持无凭据的公网 HTTP(S) 链接）。')
    return _extract(target, url)


def search_without_model(query: str) -> str:
    # Use exactly the same privacy checks and pinned search transport as
    # Telegram. Construct a search command, never a direct page-read intent.
    result = prepare_web('/search ' + query)
    if not result.source_footer:
        return str(result) or '未搜索：请提供公开关键词，并确认需要联网。'
    documents = result.model_data['untrusted_web_data']
    entries = '\n\n'.join(f"{doc['source']}. {doc['title']}\n{doc['snippet']}" for doc in documents)
    return str(result).split('\n', 1)[0] + '\n\n' + entries + '\n\n' + result.source_footer
