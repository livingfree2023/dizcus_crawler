#!/usr/bin/env python3
"""Discuz first-copy archiver and local reader. Python 3.11+, standard library only."""
from __future__ import annotations

import argparse
import base64
import codecs
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import html
from html.parser import HTMLParser
from http.cookiejar import MozillaCookieJar, CookieJar
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import struct
import sys
import tempfile
import threading
import time
import tomllib
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit, quote
from urllib.request import Request, build_opener, HTTPCookieProcessor, HTTPRedirectHandler
from urllib.robotparser import RobotFileParser

VERSION = '1.9.0'
LOG = logging.getLogger('discuz-archive')
TRACE = secrets.token_hex(6)
VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}


class ArchiveError(RuntimeError):
    pass


class ThreadUnavailable(ArchiveError):
    pass


class FetchError(ArchiveError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f'HTTP request failed: status={status}')


class InsufficientImages(ArchiveError):
    def __init__(self, available: int, required: int, reason: str = 'below_min_images'):
        self.available, self.required, self.reason = available, required, reason
        super().__init__(f'Available images {available} below threshold {required}: {reason}')


class JsonLog(logging.Formatter):
    def format(self, record):
        return json.dumps({'time': datetime.now(timezone.utc).isoformat(),
                           'level': record.levelname, 'trace': TRACE,
                           'event': record.getMessage()}, ensure_ascii=False)


class Progress:
    def __init__(self, config):
        self.path = config.db_path.parent / 'progress.json'
        self.state = dict(status='running', pid=os.getpid(), trace=TRACE,
                          started_at=datetime.now(timezone.utc).isoformat())
        self.lock = threading.Lock()

    def update(self, **fields):
        with self.lock:
            self._update(**fields)

    def _update(self, **fields):
        allowed = {'status', 'phase', 'fid', 'tid', 'image_attempts', 'image_available',
                   'image_failed', 'stats', 'request_kind', 'request_attempt', 'wait_seconds',
                   'download_total', 'download_completed', 'download_failed'}
        self.state.update({k: v for k, v in fields.items() if k in allowed})
        self.state['updated_at'] = datetime.now(timezone.utc).isoformat()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix='.progress-', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as file:
                json.dump(self.state, file)
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)


def read_progress(config):
    try:
        state = json.loads((config.db_path.parent / 'progress.json').read_text('utf-8'))
        if not isinstance(state, dict):
            return None
        pid = state.get('pid')
        if type(pid) is not int or pid <= 0:
            return None
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        except PermissionError:
            alive = True
        state['process_alive'] = alive
        if not alive and state.get('status') == 'running':
            state['status'] = 'interrupted'
        return state
    except (OSError, ValueError, TypeError):
        return None


def http_url(url: str) -> str:
    p = urlsplit(html.unescape(url.strip()))
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise ArchiveError('Only HTTP(S) URLs without embedded credentials are accepted')
    return urlunsplit((p.scheme, p.netloc, p.path or '/', p.query, ''))


@dataclass
class Config:
    forum_key: str
    url: str
    output_dir: Path
    db_path: Path
    fids: list[str] = field(default_factory=list)
    exclude_fids: list[str] = field(default_factory=list)
    style: str = 'auto'
    cookie_file: Path | None = None
    drop_selectors: list[str] = field(default_factory=list)
    ad_hosts: list[str] = field(default_factory=list)
    interval: float = 2.0
    timeout: float = 25.0
    retries: int = 2
    max_pages: int = 10000
    max_image_bytes: int = 32 * 1024 * 1024
    max_post_bytes: int = 256 * 1024 * 1024
    min_images: int = 0
    image_workers: int = 4
    image_interval: float = 0.25
    respect_robots: bool = True
    web_enabled: bool = True
    web_host: str = '127.0.0.1'
    web_port: int = 8080
    web_token_file: Path | None = None
    web_base_path: str = ''
    schedule: str = '*-*-* 03:00:00'
    log_level: str = 'INFO'

    @classmethod
    def from_file(cls, path: Path) -> Config:
        path = path.resolve()
        with path.open('rb') as file:
            data = tomllib.load(file)
        forum, archive = data.get('forum', {}), data.get('archive', {})
        request, web = data.get('request', {}), data.get('web', {})

        def local(value):
            p = Path(value).expanduser()
            return (path.parent / p).resolve() if not p.is_absolute() else p.resolve()

        key = str(forum.get('key', '')).strip()
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', key):
            raise ArchiveError('forum.key must be a stable 1–80 character identifier')
        minimum = archive.get('min_images', 0)
        if type(minimum) is not int or minimum < 0:
            raise ArchiveError('archive.min_images must be a nonnegative integer')
        config = cls(
            forum_key=key, url=http_url(str(forum.get('url', ''))),
            output_dir=local(archive.get('output_dir', 'output')),
            db_path=local(archive.get('database', 'data/archive.sqlite3')),
            fids=[str(x) for x in forum.get('fids', [])],
            exclude_fids=[str(x) for x in forum.get('exclude_fids', [])],
            style=forum.get('style', 'auto'),
            cookie_file=local(forum['cookie_file']) if forum.get('cookie_file') else None,
            drop_selectors=list(forum.get('drop_selectors', [])),
            ad_hosts=list(forum.get('ad_hosts', [])),
            interval=float(request.get('interval', 2)), timeout=float(request.get('timeout', 25)),
            retries=int(request.get('retries', 2)), max_pages=int(request.get('max_pages', 10000)),
            max_image_bytes=int(request.get('max_image_mb', 32)) * 1024 * 1024,
            max_post_bytes=int(request.get('max_post_mb', 256)) * 1024 * 1024,
            min_images=minimum,
            image_workers=request.get('image_workers', 4),
            image_interval=float(request.get('image_interval', 0 if request.get('interval') == 0 else 0.25)),
            respect_robots=bool(request.get('respect_robots', True)),
            web_enabled=bool(web.get('enabled', True)),
            web_host=str(web.get('host', '127.0.0.1')), web_port=int(web.get('port', 8080)),
            web_token_file=local(web['token_file']) if web.get('token_file') else None,
            web_base_path=web.get('base_path', ''),
            schedule=str(data.get('schedule', {}).get('on_calendar', '*-*-* 03:00:00')),
            log_level=str(data.get('logging', {}).get('level', 'INFO')).upper())
        if config.style not in {'auto', 'classic', 'x'}:
            raise ArchiveError('forum.style must be auto, classic, or x')
        if type(config.image_workers) is not int or not 1 <= config.image_workers <= 8:
            raise ArchiveError('request.image_workers must be an integer from 1 to 8')
        if not math.isfinite(config.image_interval) or config.image_interval < 0:
            raise ArchiveError('request.image_interval must be finite and nonnegative')
        if any(not x.isdecimal() or int(x) < 1 for x in config.fids + config.exclude_fids):
            raise ArchiveError('Board IDs must be positive integers')
        if not (math.isfinite(config.interval) and math.isfinite(config.timeout)
                and config.interval >= 0 and 0 < config.timeout <= 120
                and 0 <= config.retries <= 5 and config.max_pages > 0
                and config.max_image_bytes > 0 and config.max_post_bytes > 0):
            raise ArchiveError('Invalid request limits')
        if not 0 < config.web_port < 65536:
            raise ArchiveError('web.port must be between 1 and 65535')
        config.web_base_path = normalize_base_path(config.web_base_path)
        if config.log_level not in {'DEBUG', 'INFO', 'WARN', 'WARNING', 'ERROR'}:
            raise ArchiveError('Unsupported logging level')
        if config.output_dir == config.db_path.parent:
            raise ArchiveError('Use separate output and database directories')
        for selector in config.drop_selectors:
            if not re.fullmatch(r'[.#]?[A-Za-z_][\w-]*', selector):
                raise ArchiveError('drop_selectors accepts simple #id, .class, or tag selectors')
        return config


@dataclass
class Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list = field(default_factory=list)
    parent: Node | None = field(default=None, repr=False)

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, Node):
                yield from child.walk()

    def text(self):
        if self.tag in {'script', 'style'}:
            return ''
        return ''.join(x.text() if isinstance(x, Node) else x for x in self.children)

    def classes(self):
        return set(self.attrs.get('class', '').split())

    def ancestors(self):
        node = self.parent
        while node:
            yield node
            node = node.parent


class Document(HTMLParser):
    def __init__(self, text: str):
        super().__init__(convert_charrefs=True)
        self.root = Node('root')
        self.stack = [self.root]
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        if len(self.stack) > 160:
            raise ArchiveError('HTML nesting limit exceeded')
        if tag in {'p', 'li'} and self.stack[-1].tag == tag:
            self.stack.pop()
        node = Node(tag, dict((k, v or '') for k, v in attrs), parent=self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, http_url(newurl))


class Client:
    agent = f'DiscuzArchive/{VERSION}'

    def __init__(self, config: Config):
        self.config = config
        jar = CookieJar()
        if config.cookie_file:
            jar = MozillaCookieJar(str(config.cookie_file))
            jar.load(ignore_discard=True)
        self.opener = build_opener(SafeRedirect(), HTTPCookieProcessor(jar))
        self.jar = jar
        self.owner_thread = threading.get_ident()
        self.thread_local = threading.local()
        self.rate_lock = threading.Lock()
        self.robots_lock = threading.Lock()
        self.last_request = 0.0
        self.robots = {}
        self.progress = None
        self.request_kind = 'page'

    def _get(self, url: str, limit: int, referer: str = ''):
        url = http_url(url)
        headers = {'User-Agent': self.agent, 'Accept-Encoding': 'identity'}
        if referer:
            headers['Referer'] = referer
        for attempt in range(self.config.retries + 1):
            kind = 'robots' if urlsplit(url).path.endswith('/robots.txt') else self.request_kind
            interval = self.config.image_interval if kind == 'image' else self.config.interval
            with self.rate_lock:
                wait = interval - (time.monotonic() - self.last_request)
                if wait > 0:
                    time.sleep(wait)
                self.last_request = time.monotonic()
            if self.progress:
                self.progress.update(request_kind=kind, request_attempt=attempt+1, wait_seconds=round(max(0, wait), 2))
            LOG.debug('http_start kind=%s attempt=%d wait_seconds=%.2f', kind, attempt+1, max(0, wait))
            started = time.monotonic()
            try:
                opener = self.opener
                if threading.get_ident() != self.owner_thread:
                    if not hasattr(self.thread_local, 'opener'):
                        self.thread_local.opener = build_opener(SafeRedirect(), HTTPCookieProcessor(self.jar))
                    opener = self.thread_local.opener
                with opener.open(Request(url, headers=headers), timeout=self.config.timeout) as response:
                    if response.headers.get('Content-Encoding', 'identity').lower() not in ('identity', ''):
                        raise ArchiveError('Unexpected compressed response')
                    body = response.read(limit + 1)
                    if len(body) > limit:
                        raise ArchiveError('Response exceeds configured size limit')
                    declared_length = response.headers.get('Content-Length', '')
                    if declared_length.isdecimal() and int(declared_length) != len(body):
                        raise ArchiveError('Incomplete HTTP response body')
                    LOG.debug('http kind=%s status=%d bytes=%d elapsed_ms=%d', kind, response.status, len(body),
                              int((time.monotonic()-started)*1000))
                    return body, response.headers, http_url(response.url)
            except HTTPError as error:
                status = error.code
                LOG.debug('http_error kind=%s status=%d attempt=%d', kind, status, attempt+1)
                retry_after = error.headers.get('Retry-After', '')
                error.close()
                if status not in {429, 500, 502, 503, 504} or attempt == self.config.retries:
                    raise FetchError(status) from None
                if retry_after.isdecimal() and int(retry_after) > 30:
                    raise ArchiveError('Server requested a longer pause; retry on a later run') from None
                time.sleep(max(2 ** attempt, int(retry_after) if retry_after.isdecimal() else 0))
            except (URLError, TimeoutError, OSError, HTTPException):
                LOG.debug('http_network_error kind=%s attempt=%d', kind, attempt+1)
                if attempt == self.config.retries:
                    raise ArchiveError('Network request failed or timed out') from None
                time.sleep(2 ** attempt)
        raise ArchiveError('Request failed')

    def fetch(self, url: str, limit: int, referer: str = ''):
        url = http_url(url)
        origin = urlunsplit((*urlsplit(url)[:2], '', '', ''))
        if self.config.respect_robots:
            with self.robots_lock:
                self._check_robots(origin, url)
        return self._get(url, limit, referer)

    def _check_robots(self, origin, url):
        if origin not in self.robots:
            parser = RobotFileParser()
            try:
                body, _, _ = self._get(origin + '/robots.txt', 512 * 1024)
                parser.parse(body.decode('utf-8', errors='replace').splitlines())
            except ArchiveError as error:
                if 'status=404' in str(error) or 'status=410' in str(error):
                    parser.parse(['User-agent: *', 'Allow: /'])
                elif 'status=401' in str(error) or 'status=403' in str(error):
                    parser.parse(['User-agent: *', 'Disallow: /'])
                else:
                    raise ArchiveError('Cannot verify robots.txt; request skipped') from None
            self.robots[origin] = parser
        if not self.robots[origin].can_fetch(self.agent, url):
            raise ArchiveError('robots.txt disallows this request')

    def page(self, url: str, referer: str = ''):
        raw, headers, final = self.fetch(url, 8 * 1024 * 1024, referer)
        # A mirror redirect must be explicitly configured rather than silently changing identities.
        if urlsplit(final).hostname != urlsplit(self.config.url).hostname:
            raise ArchiveError('Forum redirected to a different host; update forum.url explicitly')
        encoding = headers.get_content_charset()
        if not encoding:
            match = re.search(rb'charset\s*=\s*["\x27]?\s*([\w-]+)', raw[:8192], re.I)
            encoding = match.group(1).decode('ascii') if match else 'utf-8'
        if encoding.lower() in {'gb2312', 'gbk', 'gb18030'}:
            encoding = 'gb18030'
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            # Some UTF-8 forums embed GBK comments in legacy ad scripts. These
            # executable/non-content blocks are discarded anyway; never replace
            # undecodable bytes in the actual post with lossy placeholder text.
            cleaned = re.sub(rb'<(script|style)\b[^>]*>.*?</\1\s*>', b'', raw, flags=re.I | re.S)
            cleaned = re.sub(rb'<!--.*?-->', b'', cleaned, flags=re.S)
            try:
                text = cleaned.decode(encoding)
            except (UnicodeError, LookupError):
                raise ArchiveError('Unsupported or invalid forum content encoding') from None
            LOG.debug('discarded non-content blocks with invalid text encoding')
        except LookupError:
            raise ArchiveError('Unsupported or invalid forum text encoding') from None
        return Document(text).root, final


def link_identity(url: str):
    p = urlsplit(html.unescape(url))
    q = parse_qs(p.query)
    if p.path.endswith('forumdisplay.php') or q.get('mod') == ['forumdisplay']:
        value = q.get('fid', [''])[0]
        return ('board', value) if value.isdecimal() else None
    if p.path.endswith('viewthread.php') or q.get('mod') == ['viewthread']:
        value = q.get('tid', [''])[0]
        return ('thread', value) if value.isdecimal() else None
    match = re.search(r'/(forum|thread)-(\d+)-\d+(?:-\d+)?\.html$', p.path)
    if match:
        return ('board' if match[1] == 'forum' else 'thread', match[2])
    return None


def forum_style(root: Node, url: str, configured: str):
    if configured != 'auto':
        return configured
    if urlsplit(url).path.endswith('forum.php'):
        return 'x'
    for node in root.walk():
        href = node.attrs.get('href', '')
        if 'forumdisplay.php' in href:
            return 'classic'
        if 'mod=forumdisplay' in href or re.search(r'forum-\d+-\d+\.html', href):
            return 'x'
    return 'classic'


def board_ids(root: Node, base: str):
    result = []
    for node in root.walk():
        if node.tag != 'a':
            continue
        url = urljoin(base, node.attrs.get('href', ''))
        identity = link_identity(url)
        if identity and identity[0] == 'board' and urlsplit(url).netloc == urlsplit(base).netloc:
            if identity[1] not in result:
                result.append(identity[1])
    return result


def board_url(base: str, style: str, fid: str, page: int, *, digest=True):
    params = {'fid': fid, 'page': str(page)}
    if digest:
        params['filter'] = 'digest'
    if style == 'x':
        params['mod'] = 'forumdisplay'
        if digest:
            params['digest'] = '1'
    return urljoin(base, ('forum.php' if style == 'x' else 'forumdisplay.php') + '?' + urlencode(params))


def thread_url(base: str, style: str, tid: str):
    params = {'tid': tid, 'page': '1', 'ordertype': '2'}
    if style == 'x':
        params['mod'] = 'viewthread'
    return urljoin(base, ('forum.php' if style == 'x' else 'viewthread.php') + '?' + urlencode(params))


def digest_filter_active(root: Node, base: str, fid: str):
    """Confirm server-rendered filter state; a requested URL alone is not proof."""
    for node in root.walk():
        if node.tag == 'a':
            url = urljoin(base, node.attrs.get('href', ''))
            if (link_identity(url) == ('board', fid) and
                    urlsplit(url).netloc == urlsplit(base).netloc and
                    parse_qs(urlsplit(url).query).get('filter') == ['digest'] and
                    node.classes() & {'xw1', 'current', 'active', 'a'}):
                return True
        if node.tag == 'input' and node.attrs.get('name') == 'listextra':
            value = node.attrs.get('value', '')
            # listextra is URL-encoded by stock templates; decoding it through
            # parse_qs also preserves query separators contained in its value.
            from urllib.parse import unquote
            if parse_qs(unquote(value)).get('filter') == ['digest']:
                return True
    return False


def sticky_ids(root: Node):
    return {match[1] for node in root.walk()
            if (match := re.fullmatch(r'stickthread_(\d+)', node.attrs.get('id', '')))}


def digest_threads(root: Node, base: str, digest_confirmed=False, verified_stickies=None):
    verified_stickies = verified_stickies or set()
    found = set()
    for link in root.walk():
        if link.tag != 'a':
            continue
        url = urljoin(base, link.attrs.get('href', ''))
        identity = link_identity(url)
        if not identity or identity[0] != 'thread' or urlsplit(url).netloc != urlsplit(base).netloc:
            continue
        row = None
        for ancestor in link.ancestors():
            if re.match(r'(?:normal|stick)thread_\d+', ancestor.attrs.get('id', '')):
                row = ancestor
                break
            if ancestor.tag in {'tr', 'li'} and row is None:
                row = ancestor
        if row is None:
            continue
        marked = any(
            ('digest' in node.classes()) or
            (node.tag == 'img' and (re.search(r'(?:^|/)digest(?:[_-][123])?\.', node.attrs.get('src', ''), re.I)
                                   or '精华' in node.attrs.get('alt', '') or '精华' in node.attrs.get('title', '')))
            for node in row.walk())
        # Stock Discuz deliberately suppresses digest icons while this filter
        # is active. Accept ordinary rows only after confirming the response's
        # active filter; unmarked sticky rows need a separate ordinary-list check.
        ordinary = bool(re.fullmatch(r'normalthread_\d+', row.attrs.get('id', '')))
        if row.tag == 'li' and any(n.attrs.get('id') == 'waterfall' for n in row.ancestors()):
            ordinary = True
        accepted = marked or (digest_confirmed and ordinary) or identity[1] in verified_stickies
        if accepted and identity[1] not in found:
            found.add(identity[1])
            yield identity[1]


def last_page(root: Node, fid: str, base: str, current: int):
    maximum = current
    for node in root.walk():
        if node.tag != 'a':
            continue
        url = urljoin(base, node.attrs.get('href', ''))
        identity = link_identity(url)
        if identity != ('board', fid) or urlsplit(url).netloc != urlsplit(base).netloc:
            continue
        q = parse_qs(urlsplit(url).query)
        page = q.get('page', [''])[0]
        if not page:
            m = re.search(r'/forum-\d+-(\d+)\.html$', urlsplit(url).path)
            page = m[1] if m else ''
        if page.isdecimal():
            maximum = max(maximum, int(page))
    return maximum


DROP_TAGS = {'script', 'style', 'iframe', 'object', 'embed', 'form', 'input', 'button',
             'textarea', 'select', 'option', 'link', 'meta', 'base', 'svg', 'canvas',
             'video', 'audio', 'source', 'noscript'}
SAFE_TAGS = {'p', 'br', 'div', 'span', 'strong', 'b', 'em', 'i', 'u', 's', 'del', 'sup',
             'sub', 'ul', 'ol', 'li', 'blockquote', 'pre', 'code', 'h2', 'h3', 'h4',
             'h5', 'h6', 'hr', 'table', 'thead', 'tbody', 'tr', 'td', 'th', 'a', 'img'}
UI_CLASSES = {'sign', 'signatures', 'signature', 'pob', 'postactions', 'a_pr', 'a_pt',
              'a_pb', 'a_p', 'ad', 'ads', 'advertisement', 'banner', 'share', 'favorite',
              'recommend', 'pstatus', 't_attach', 'tip', 'rate', 'ratl', 'attachinfo'}
UI_ID = re.compile(r'^(?:ad(?:_|-)|adv_|recommend_|favorite|share|rate_|ratelog|postaction)', re.I)


def discard(node: Node, config: Config):
    attrs = node.attrs
    if node.tag in DROP_TAGS or node.classes() & UI_CLASSES or UI_ID.match(attrs.get('id', '')):
        return True
    if attrs.get('hidden') is not None or re.search(r'display\s*:\s*none|visibility\s*:\s*hidden', attrs.get('style', ''), re.I):
        return True
    if re.match(r'aimg_.*_menu$', attrs.get('id', '')):
        return True
    for selector in config.drop_selectors:
        if (selector.startswith('#') and attrs.get('id') == selector[1:]
                or selector.startswith('.') and selector[1:] in node.classes()
                or selector == node.tag):
            return True
    return False


def image_type(data: bytes):
    if data[:6] in (b'GIF87a', b'GIF89a') and len(data) > 13 and data.endswith(b';'):
        return 'image/gif'
    if data.startswith(b'\x89PNG\r\n\x1a\n') and len(data) > 32 and b'IEND' in data[-16:]:
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff') and data.endswith(b'\xff\xd9'):
        return 'image/jpeg'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP' and len(data) >= 20:
        return 'image/webp'
    if len(data) > 24 and data[4:8] == b'ftyp' and data[8:12] in {b'avif', b'avis'}:
        return 'image/avif'
    raise ArchiveError('Image is incomplete or has an unsupported/invalid format')


class ImageWindow:
    """At most N queued/results at once; preserve article order without bulk buffering."""
    def __init__(self, client, page, urls):
        self.client, self.page = client, page
        self.remaining = deque(urls)
        self.pending = {}
        self.total, self.completed, self.failed = len(urls), 0, 0
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=client.config.image_workers,
                                       thread_name_prefix='discuz-image')
        client.request_kind = 'image'
        if client.progress:
            client.progress.update(phase='images', download_total=self.total,
                                   download_completed=0, download_failed=0)
        LOG.info('image_batch_started total=%d workers=%d', self.total, client.config.image_workers)
        for _ in range(client.config.image_workers):
            self.submit_next()

    def submit_next(self):
        url = self.remaining.popleft() if self.remaining else None
        if url is not None:
            self.pending[url] = self.pool.submit(self.download, url)

    def download(self, url):
        failed = False
        try:
            result = self.client.fetch(url, self.client.config.max_image_bytes, self.page)
            image_type(result[0])
            return result
        except BaseException:
            failed = True
            raise
        finally:
            with self.lock:
                self.completed += 1
                self.failed += int(failed)
                LOG.info('image_download_progress completed=%d total=%d failed=%d',
                         self.completed, self.total, self.failed)
                if self.client.progress:
                    self.client.progress.update(download_completed=self.completed, download_failed=self.failed)

    def get(self, url):
        future = self.pending.pop(url, None)
        if future is None:
            if url in self.remaining:
                self.remaining.remove(url)
            return self.pool.submit(self.download, url).result()
        try:
            return future.result()
        finally:
            self.submit_next()

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)


def image_candidates(body, container, config, page):
    included = {id(n) for n in body.walk()}
    urls = []
    nodes = list(body.walk()) + [n for n in container.walk() if id(n) not in included]
    for node in nodes:
        if node.tag != 'img' or not (id(node) in included or node.attrs.get('id', '').startswith('aimg_') or node.attrs.get('aid')):
            continue
        scope = [node]
        for ancestor in node.ancestors():
            scope.append(ancestor)
            if ancestor is container:
                break
        if any(discard(n, config) or needs_access(n) for n in scope):
            continue
        a = node.attrs
        source = next((a.get(k) for k in ('zoomfile','file','data-original','data-src','src') if a.get(k)), '')
        if (not source or source.startswith('data:') or '/smiley/' in source or '/smilies/' in source
                or a.get('width') == '1' and a.get('height') == '1'):
            continue
        try:
            url = http_url(urljoin(page, source))
            if re.search(r'(?:^|/)(?:static/image/common|images/default)/(?:none|loading|imgloading|placeholder)\.(?:gif|png)$', urlsplit(url).path, re.I):
                continue
            host = urlsplit(url).hostname or ''
            if any(host == h or host.endswith('.'+h) for h in config.ad_hosts):
                continue
            if url not in urls:
                urls.append(url)
        except (ArchiveError, ValueError):
            continue
    return urls


class Cleaner:
    def __init__(self, client: Client, page: str):
        self.client, self.config, self.page = client, client.config, page
        self.images = {}
        self.failed_sources = set()
        self.failures = {}
        self.total_bytes = 0
        self.attempts = 0
        self.window = None

    def prepare(self, body, container):
        if self.config.image_workers == 1:
            return
        urls = image_candidates(body,container,self.config,self.page)
        if urls:
            self.window = ImageWindow(self.client, self.page, urls[:1000])

    def close(self):
        if self.window:
            self.window.close()

    def image(self, node: Node):
        # Failed sources are cached too: repeated broken tags must not multiply
        # network attempts or count as additional images.
        source = next((node.attrs.get(key) for key in
                       ('zoomfile', 'file', 'data-original', 'data-src', 'src') if node.attrs.get(key)), '')
        attempt_key = source
        self.attempts += 1
        identity = link_identity(self.page)
        tid = identity[1] if identity else 'unknown'
        progress = getattr(self.client, 'progress', None)
        self.client.request_kind = 'image'
        LOG.info('image_started tid=%s index=%d', tid, self.attempts)
        if progress:
            progress.update(phase='images', image_attempts=self.attempts)
        try:
            if not source.startswith('data:'):
                attempt_key = http_url(urljoin(self.page, source))
            if self.config.min_images and attempt_key in self.failed_sources:
                return self.failures[attempt_key]['marker']
            return self._image(node)
        except (ArchiveError, ValueError) as error:
            self.failed_sources.add(attempt_key)
            if not self.config.min_images:
                raise
            identity = link_identity(self.page)
            marker = '<!--discuz-missing:'+hashlib.sha256(attempt_key.encode()).hexdigest()+'-->'
            self.failures[attempt_key] = dict(url=attempt_key, marker=marker, reason=str(error)[:300])
            LOG.warning('image_unavailable tid=%s status=%s reason_type=%s available=%d reason=%s',
                        identity[1] if identity else 'unknown', getattr(error, 'status', None),
                        type(error).__name__, len(self.images), str(error)[:300])
            return marker
        finally:
            LOG.info('image_progress tid=%s processed=%d available=%d failed=%d bytes=%d',
                     tid, self.attempts, len(self.images), len(self.failed_sources), self.total_bytes)
            if progress:
                progress.update(image_attempts=self.attempts, image_available=len(self.images),
                                image_failed=len(self.failed_sources))

    def _image(self, node: Node):
        a = node.attrs
        source = next((a.get(key) for key in ('zoomfile', 'file', 'data-original', 'data-src', 'src') if a.get(key)), '')
        if not source:
            raise ArchiveError('An inline image has no usable source')
        if ('/smiley/' in source or '/smilies/' in source):
            return html.escape(a.get('alt', ''))
        if re.search(r'(?:^|/)(?:static/image/common|images/default)/(?:none|loading|imgloading|placeholder)\.(?:gif|png)$',
                     urlsplit(source).path, re.I):
            return ''
        if a.get('width') == '1' and a.get('height') == '1':
            return ''
        if source.startswith('data:'):
            match = re.fullmatch(r'data:image/[\w.+-]+;base64,([A-Za-z0-9+/=\s]+)', source)
            if not match:
                raise ArchiveError('Unsupported inline image data')
            data = base64.b64decode(re.sub(r'\s+', '', match[1]), validate=True)
            if len(data) > self.config.max_image_bytes:
                raise ArchiveError('Inline image exceeds size limit')
            key = hashlib.sha256(data).hexdigest()
        else:
            source = http_url(urljoin(self.page, source))
            host = urlsplit(source).hostname or ''
            if any(host == h or host.endswith('.'+h) for h in self.config.ad_hosts):
                return ''
            key = source
            data = None
        if key not in self.images:
            if len(self.images) >= 1000:
                raise ArchiveError('Image count limit exceeded')
            if data is None:
                data, _, _ = (self.window.get(source) if self.window else
                              self.client.fetch(source, self.config.max_image_bytes, self.page))
            mime = image_type(data)
            if (self.total_bytes + len(data)) * 4 // 3 > self.config.max_post_bytes:
                raise ArchiveError('Post exceeds configured archive size limit')
            self.total_bytes += len(data)
            self.images[key] = 'data:' + mime + ';base64,' + base64.b64encode(data).decode('ascii')
        return '<img loading="lazy" src="' + self.images[key] + '" alt="' + html.escape(a.get('alt', ''), quote=True) + '">'

    def render(self, node):
        if not isinstance(node, Node):
            return html.escape(node)
        if discard(node, self.config):
            return ''
        if needs_access(node):
            if self.config.min_images:
                return ''
            raise ArchiveError('Main post contains content requiring additional access')
        if node.tag == 'img':
            return self.image(node)
        content = ''.join(self.render(child) for child in node.children)
        if node.tag not in SAFE_TAGS:
            return content
        attrs = ''
        if node.tag == 'a':
            if not content.strip():
                return ''
            href = urljoin(self.page, node.attrs.get('href', ''))
            p = urlsplit(href)
            if p.scheme not in ('http', 'https') or p.username or p.password:
                return content
            if re.search(r'(?:mod=spacecp|action=(?:recommend|rate)|ac=favorite)', p.query):
                return ''
            attrs = ' href="' + html.escape(href, quote=True) + '" rel="noreferrer noopener" target="_blank"'
        if node.tag in {'td', 'th'}:
            for key in ('colspan', 'rowspan'):
                value = node.attrs.get(key, '')
                if value.isdecimal() and 0 < int(value) <= 100:
                    attrs += f' {key}="{value}"'
        if node.tag in VOID:
            return f'<{node.tag}{attrs}>'
        return f'<{node.tag}{attrs}>{content}</{node.tag}>'


STYLE = '''
:root{color-scheme:light;--ink:#29342e;--muted:#7c857f;--line:#e6e9e5}*{box-sizing:border-box}
html{background:#f7f8f5}body{margin:0;color:var(--ink);font:16px/1.9 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
main{max-width:900px;margin:48px auto;background:#fff;padding:48px 64px;border:1px solid var(--line);border-radius:3px}
h1{font-size:30px;line-height:1.5;margin:0 0 16px;overflow-wrap:anywhere}h2{font-size:22px}a{color:#39634d;text-underline-offset:4px}
.meta,.muted,footer{color:var(--muted);font-size:13px}.meta{padding-bottom:24px;border-bottom:1px solid var(--line);margin-bottom:28px}
p{margin:0 0 20px}article{overflow-wrap:anywhere}article img{display:block;max-width:100%;height:auto;margin:20px auto}
blockquote{margin:24px 0;padding:8px 20px;border-left:3px solid #8ca794;background:#f7f9f6}blockquote p{margin:0}
pre{overflow:auto;padding:16px;background:#f6f8f5}table{border-collapse:collapse;max-width:100%;display:block;overflow:auto}td,th{padding:8px;border:1px solid var(--line)}
.posts{list-style:none;padding:0;margin:28px 0}.posts li{border-top:1px solid var(--line)}.posts a{display:flex;justify-content:space-between;gap:20px;padding:18px 0;text-decoration:none}.posts a:hover{color:#172e20}.posts time{color:var(--muted);font-size:12px;white-space:nowrap}
nav{display:flex;gap:24px;margin-top:24px;font-size:14px}footer{margin-top:36px;padding-top:18px;border-top:1px solid var(--line)}summary{cursor:pointer}details p{margin:12px 0 0}.label{font-size:12px;color:#527461;letter-spacing:.1em}
@media(max-width:650px){html{background:#fff}main{margin:0;padding:28px 22px;border:0}h1{font-size:25px}.posts a{display:block}.posts time{display:block;margin-top:4px}}
@media print{html{background:#fff}main{border:0;margin:0;padding:0;max-width:none}footer{display:none}}
'''
STYLE += '.post-body{min-width:0;overflow-wrap:anywhere}.post-body img{display:block;max-width:100%;height:auto;margin:20px auto}.post-actions~form button{font:inherit;padding:8px 14px;background:#39634d;color:#fff;border:0;border-radius:6px}.post-actions~form button:disabled{opacity:.5}.post-actions{display:flex;gap:18px;flex-wrap:wrap;align-items:center}.post-body table{max-width:100%;display:block;overflow-x:auto}.danger{color:#a73535}.danger-button{background:#a73535;color:#fff;padding:10px 16px;border:0;border-radius:6px}dialog{border:0;border-radius:12px;max-width:90vw;width:850px;max-height:80vh;overflow:auto;padding:24px;color:#26362c}dialog::backdrop{background:#0006}dialog form{margin:8px 0}dialog .archive-list td{white-space:normal}'
CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
STYLE += '''
.toolbar{display:flex;gap:14px;align-items:end;flex-wrap:wrap;margin:26px 0 22px}.toolbar label{display:flex;flex-direction:column;gap:4px;color:#657469;font-size:12px}.toolbar select,.toolbar button{font:inherit;font-size:14px;padding:8px 12px;border:1px solid #dbe2da;border-radius:4px;background:#fff;color:#29342e}.toolbar button{background:#39634d;color:#fff;border-color:#39634d;cursor:pointer}
.archive-list{display:table;width:100%;font-size:14px}.archive-list th,.archive-list td{border:0;border-bottom:1px solid #e6e9e5;text-align:left;padding:17px 8px 17px 0;vertical-align:top}.archive-list th{font-size:12px;color:#7c857f;font-weight:500}.archive-list th:nth-child(2){width:162px}.archive-list th:nth-child(3){width:100px}.archive-list td time{font-size:12px;color:#7c857f;white-space:nowrap}.archive-list td a{text-decoration:none}.archive-list td:first-child{overflow-wrap:anywhere}
@media(max-width:650px){.archive-list,.archive-list tbody{display:block}.archive-list thead{display:none}.archive-list tr{display:grid;grid-template-columns:1fr 1fr;border-bottom:1px solid #e6e9e5;padding:14px 0;gap:6px}.archive-list td{border:0;padding:0}.archive-list td:first-child{grid-column:1/-1}.archive-list td[data-label]::before{content:attr(data-label) ' ';font-size:11px;color:#7c857f}.toolbar{gap:10px}}
'''


def normalize_base_path(value):
    if not isinstance(value, str):
        raise ArchiveError('web.base_path must be a path string')
    if value in ('', '/'):
        return ''
    if not re.fullmatch(r'/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+/?', value):
        raise ArchiveError('web.base_path requires safe absolute path segments without query or dot segments')
    return value.rstrip('/')


def normalize_publication(value):
    if not isinstance(value, str):
        return None
    match = re.search(r'(?<!\d)(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})日?(?:[\sT]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?(?!\d)', value)
    if not match:
        return None
    year, month, day, hour, minute, second = match.groups()
    try:
        date = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0))
    except ValueError:
        return None
    return date.date().isoformat() if hour is None else date.isoformat(sep=' ', timespec='minutes' if second is None else 'seconds')


def publication_from_html(data):
    class Parser(HTMLParser):
        value = None

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'meta' and attrs.get('name') == 'discuz-published-at':
                self.value = normalize_publication(attrs.get('content'))

    parser = Parser()
    parser.feed(data[:65536].decode('utf-8', errors='ignore'))
    return parser.value


def shell(title: str, content: str, *, web=False, base_path='', published_at=None):
    extras = (f'<link rel="manifest" href="{base_path}/manifest.webmanifest"><link rel="icon" href="{base_path}/icon.svg">'
              f'<meta name="theme-color" content="#39634d"><script src="{base_path}/app.js" defer></script>') if web else ''
    if published_at:
        extras += '<meta name="discuz-published-at" content="' + html.escape(published_at, quote=True) + '">'
    policy = (CSP.replace("form-action 'none'", "form-action 'self'") if web else CSP) + ("; script-src 'self'; worker-src 'self'; manifest-src 'self'; connect-src 'self'; frame-src 'none'; img-src-elem 'self' data:" if web else '')
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta http-equiv="Content-Security-Policy" content="' + html.escape(policy, quote=True) + '">'
            '<title>' + html.escape(title) + '</title>' + extras + '<style>' + STYLE + '</style>'
            '</head><body><main>' + content + '</main></body></html>').encode('utf-8')


def needs_access(node: Node):
    return bool(node.classes() & {'attach_nopermission', 'locked', 'showhide'} or
                node.attrs.get('id', '').startswith('attach_nopermission'))


def extract_post(root: Node, client: Client, page: str):
    nodes = list(root.walk())
    bodies = [n for n in nodes if re.fullmatch(r'postmessage_\d+', n.attrs.get('id', ''))]
    if not bodies:
        if client.config.min_images and re.search(
                r'请先登录|需要登录|无权阅读|无权访问|没有权限|阅读权限不足|permission denied|access denied|login required',
                root.text(), re.I):
            raise InsufficientImages(0, client.config.min_images, 'access_restricted')
        raise ThreadUnavailable('No main post found; unsupported template, login, or access restriction')
    body = bodies[0]
    pid = body.attrs['id'].split('_')[-1]
    ancestors = list(body.ancestors())
    container = next((n for n in ancestors if n.attrs.get('id') == 'post_'+pid), None)
    if container is None:
        container = next((n for n in ancestors if n.attrs.get('id') == 'pid'+pid), body)
    restricted = any(needs_access(n) for n in container.walk())
    if restricted and not client.config.min_images:
        raise ArchiveError('Main post or attachments require additional access; not a complete archive')
    heading = next((n for n in nodes if n.attrs.get('id') == 'thread_subject'), None)
    if heading is None:
        heading = next((n for n in nodes if n.tag == 'h1'), None)
    if heading is None or not heading.text().strip():
        raise ArchiveError('Thread title not found')
    title = heading.text().strip()
    if len(title) > 2000:
        raise ArchiveError('Thread title is too long')
    # Reject explicitly numbered reply floors even if a server ignored ascending/page=1.
    for node in container.walk():
        if node.tag == 'strong':
            m = re.fullmatch(r'\s*(\d+)\s*#\s*', node.text())
            if m and int(m[1]) != 1:
                raise ThreadUnavailable('Server returned a reply instead of the first floor')
    author_node = next((n for n in container.walk() if n.tag == 'a' and
                        ('uid=' in n.attrs.get('href', '') or 'xw1' in n.classes()) and
                        '发短消息' not in n.text() and not re.search(r'(?:action=send|mod=spacecp.*ac=pm)',n.attrs.get('href',''))), None)
    author = author_node.text().strip() if author_node else ''
    publication_node = next((n for n in container.walk() if n.attrs.get('id', '').startswith('authorposton')), None)
    published = publication_node.text().strip() if publication_node else ''
    absolute = None
    if publication_node:
        absolute = next((date for n in publication_node.walk()
                         if (date := normalize_publication(n.attrs.get('title')))), None)
    absolute = absolute or normalize_publication(published)
    cleaner = Cleaner(client, page)
    body_scope = [body]
    if container is not body:
        for ancestor in ancestors:
            body_scope.append(ancestor)
            if ancestor is container:
                break
    protected_body = any(needs_access(n) for n in body_scope)
    try:
        cleaner.prepare(body, container)
        content = '' if client.config.min_images and protected_body else cleaner.render(body)
        included = {id(n) for n in body.walk()}
        # Discuz sometimes stores original image attachments beside postmessage, within the same floor.
        for node in container.walk():
            if node.tag == 'img' and id(node) not in included and (
                    node.attrs.get('id', '').startswith('aimg_') or node.attrs.get('aid')):
                if not any(discard(n, client.config) or needs_access(n) for n in [node, *node.ancestors()] if n is not container.parent):
                    content += cleaner.image(node)
    finally:
        cleaner.close()
    if len(cleaner.images) < client.config.min_images:
        reason = 'access_restricted' if restricted else 'below_min_images'
        raise InsufficientImages(len(cleaner.images), client.config.min_images, reason)
    if not re.sub(r'<[^>]+>|\s+', '', content) and not cleaner.images:
        raise ArchiveError('Main post is empty after cleaning')
    metadata = ' · '.join(html.escape(s) for s in (author, published) if s)
    about = ('<footer><details><summary>关于存档</summary><p>来源：<a rel="noreferrer" href="' +
             html.escape(page, quote=True) + '">原帖</a> · 内容版权归原作者所有。'
             '此文件保存首次接受归档时可获取的内容。作者：***。</p></details></footer>')
    result = shell(title, '<article><h1>' + html.escape(title) + '</h1><div class="meta">' +
                   metadata + '</div>' + content + '</article>' + about, published_at=absolute)
    result = with_image_manifest(result, dict(referer=page, total=len(cleaner.images)+len(cleaner.failures),
                                              failures=list(cleaner.failures.values())))
    if len(result) > client.config.max_post_bytes:
        raise ArchiveError('Final HTML exceeds configured size limit')
    return title, result


def safe_filename(title: str):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', '_', title).strip(' .')
    value = value.encode('utf-8')[:180].decode('utf-8', errors='ignore').rstrip(' .') or '未命名帖子'
    if value.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *('COM'+str(n) for n in range(1,10)), *('LPT'+str(n) for n in range(1,10))}:
        value = '_' + value
    return value + '.html'


def fsync_dir(path: Path):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def crawl_lock(config: Config):
    config.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(str(config.db_path)+'.lock', os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ArchiveError('Another crawl is already running') from None
        yield
    finally:
        os.close(descriptor)


SCHEMA = '''
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS archives(
 id INTEGER PRIMARY KEY, forum_key TEXT NOT NULL, tid TEXT NOT NULL,
 title TEXT NOT NULL, filename TEXT NOT NULL UNIQUE, sha256 TEXT NOT NULL,
 size INTEGER NOT NULL, archived_at TEXT NOT NULL,
 UNIQUE(forum_key,tid));
CREATE INDEX IF NOT EXISTS archive_date ON archives(archived_at DESC,id DESC);
CREATE TABLE IF NOT EXISTS archive_dates(
 forum_key TEXT NOT NULL, tid TEXT NOT NULL, published_at TEXT NOT NULL,
 PRIMARY KEY(forum_key,tid), FOREIGN KEY(forum_key,tid) REFERENCES archives(forum_key,tid));
CREATE INDEX IF NOT EXISTS publication_date ON archive_dates(published_at);
CREATE TRIGGER IF NOT EXISTS publication_immutable_update BEFORE UPDATE ON archive_dates
 BEGIN SELECT RAISE(ABORT,'first publication metadata is immutable'); END;
CREATE TRIGGER IF NOT EXISTS publication_immutable_delete BEFORE DELETE ON archive_dates
 BEGIN SELECT RAISE(ABORT,'first publication metadata is immutable'); END;
CREATE TRIGGER IF NOT EXISTS publication_requires_archive BEFORE INSERT ON archive_dates
 WHEN NOT EXISTS(SELECT 1 FROM archives WHERE forum_key=NEW.forum_key AND tid=NEW.tid)
 BEGIN SELECT RAISE(ABORT,'publication metadata requires a successful archive'); END;
CREATE TABLE IF NOT EXISTS pending(
 forum_key TEXT NOT NULL, tid TEXT NOT NULL, title TEXT NOT NULL,
 filename TEXT NOT NULL UNIQUE, tmp_name TEXT NOT NULL, sha256 TEXT NOT NULL,
 size INTEGER NOT NULL, archived_at TEXT NOT NULL, PRIMARY KEY(forum_key,tid));
CREATE TABLE IF NOT EXISTS rejected(
 forum_key TEXT NOT NULL, tid TEXT NOT NULL, available_images INTEGER NOT NULL,
 min_images INTEGER NOT NULL, reason TEXT NOT NULL, rejected_at TEXT NOT NULL,
 PRIMARY KEY(forum_key,tid), CHECK(available_images >= 0 AND min_images > available_images));
CREATE TRIGGER IF NOT EXISTS immutable_update BEFORE UPDATE ON archives
 BEGIN SELECT RAISE(ABORT,'successful archives are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_delete BEFORE DELETE ON archives
 BEGIN SELECT RAISE(ABORT,'successful archives are immutable'); END;
CREATE TRIGGER IF NOT EXISTS rejected_immutable_update BEFORE UPDATE ON rejected
 BEGIN SELECT RAISE(ABORT,'permanent rejections are immutable'); END;
CREATE TRIGGER IF NOT EXISTS rejected_immutable_delete BEFORE DELETE ON rejected
 BEGIN SELECT RAISE(ABORT,'permanent rejections are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_excludes_rejected BEFORE INSERT ON archives
 WHEN EXISTS(SELECT 1 FROM rejected WHERE forum_key=NEW.forum_key AND tid=NEW.tid)
 BEGIN SELECT RAISE(ABORT,'post was permanently rejected'); END;
CREATE TRIGGER IF NOT EXISTS rejected_excludes_archives_pending BEFORE INSERT ON rejected
 WHEN EXISTS(SELECT 1 FROM archives WHERE forum_key=NEW.forum_key AND tid=NEW.tid)
 OR EXISTS(SELECT 1 FROM pending WHERE forum_key=NEW.forum_key AND tid=NEW.tid)
 BEGIN SELECT RAISE(ABORT,'post is already archived or prepared'); END;
CREATE TRIGGER IF NOT EXISTS pending_excludes_terminal BEFORE INSERT ON pending
 WHEN EXISTS(SELECT 1 FROM archives WHERE forum_key=NEW.forum_key AND tid=NEW.tid)
 OR EXISTS(SELECT 1 FROM rejected WHERE forum_key=NEW.forum_key AND tid=NEW.tid)
 BEGIN SELECT RAISE(ABORT,'post has terminal history'); END;
CREATE TABLE IF NOT EXISTS image_manifests(archive_id INTEGER PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS image_versions(
 id INTEGER PRIMARY KEY, archive_id INTEGER NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
 repaired_at TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS image_version_immutable_update BEFORE UPDATE ON image_versions
 BEGIN SELECT RAISE(ABORT,'image versions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS image_version_immutable_delete BEFORE DELETE ON image_versions
 BEGIN SELECT RAISE(ABORT,'image versions are immutable'); END;
CREATE TABLE IF NOT EXISTS image_jobs(
 archive_id INTEGER PRIMARY KEY, tmp_name TEXT NOT NULL, old_sha256 TEXT NOT NULL,
 sha256 TEXT NOT NULL, size INTEGER NOT NULL, manifest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS crawl_failures(
 id INTEGER PRIMARY KEY, forum_key TEXT NOT NULL, tid TEXT NOT NULL, title TEXT NOT NULL,
 url TEXT NOT NULL, reason TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(forum_key,tid));
CREATE TABLE IF NOT EXISTS unavailable_threads(
 forum_key TEXT NOT NULL, tid TEXT NOT NULL, reason TEXT NOT NULL, marked_at TEXT NOT NULL,
 PRIMARY KEY(forum_key,tid));
CREATE TRIGGER IF NOT EXISTS unavailable_immutable_update BEFORE UPDATE ON unavailable_threads
 BEGIN SELECT RAISE(ABORT,'unavailable threads are immutable'); END;
CREATE TRIGGER IF NOT EXISTS unavailable_immutable_delete BEFORE DELETE ON unavailable_threads
 BEGIN SELECT RAISE(ABORT,'unavailable threads are immutable'); END;
CREATE TRIGGER IF NOT EXISTS unavailable_excludes_archive BEFORE INSERT ON archives
 WHEN EXISTS(SELECT 1 FROM unavailable_threads u WHERE u.forum_key=NEW.forum_key AND u.tid=NEW.tid)
 BEGIN SELECT RAISE(ABORT,'thread is permanently unavailable'); END;
CREATE TRIGGER IF NOT EXISTS unavailable_excludes_pending BEFORE INSERT ON pending
 WHEN EXISTS(SELECT 1 FROM unavailable_threads u WHERE u.forum_key=NEW.forum_key AND u.tid=NEW.tid)
 BEGIN SELECT RAISE(ABORT,'thread is permanently unavailable'); END;
INSERT OR IGNORE INTO unavailable_threads(forum_key,tid,reason,marked_at)
 SELECT forum_key,tid,reason,updated_at FROM crawl_failures
 WHERE reason IN ('Server returned a reply instead of the first floor',
 'No main post found; unsupported template, login, or access restriction');
DELETE FROM crawl_failures WHERE reason IN ('Server returned a reply instead of the first floor',
 'No main post found; unsupported template, login, or access restriction');
CREATE TABLE IF NOT EXISTS deleted_archives(
 archive_id INTEGER PRIMARY KEY, deleted_at TEXT NOT NULL, dev INTEGER, ino INTEGER,
 pending INTEGER NOT NULL CHECK(pending IN(0,1)));
CREATE TRIGGER IF NOT EXISTS deletion_history_immutable_delete BEFORE DELETE ON deleted_archives
 BEGIN SELECT RAISE(ABORT,'deleted archive history is immutable'); END;
CREATE TRIGGER IF NOT EXISTS deletion_history_immutable_update BEFORE UPDATE ON deleted_archives
 WHEN NEW.archive_id IS NOT OLD.archive_id OR NEW.deleted_at IS NOT OLD.deleted_at
 OR NEW.dev IS NOT OLD.dev OR NEW.ino IS NOT OLD.ino OR OLD.pending!=1 OR NEW.pending!=0
 BEGIN SELECT RAISE(ABORT,'deleted archive history is immutable'); END;
CREATE TRIGGER IF NOT EXISTS deletion_requires_archive BEFORE INSERT ON deleted_archives
 WHEN NOT EXISTS(SELECT 1 FROM archives WHERE id=NEW.archive_id)
 BEGIN SELECT RAISE(ABORT,'deletion requires an archive'); END;
PRAGMA user_version=7;
'''


MANIFEST_RE = re.compile(rb'<meta name="discuz-image-manifest" content="([A-Za-z0-9+/=]+)">')


def with_image_manifest(data, manifest):
    encoded = base64.b64encode(json.dumps(manifest, ensure_ascii=False).encode())
    tag = b'<meta name="discuz-image-manifest" content="'+encoded+b'">'
    if len(tag) > 2*1024*1024:
        raise ArchiveError('Image manifest is too large')
    if MANIFEST_RE.search(data):
        return MANIFEST_RE.sub(lambda match: tag, data, count=1)
    return data.replace(b'</head>', tag+b'</head>', 1)


def image_manifest(data):
    match = MANIFEST_RE.search(data)
    return json.loads(base64.b64decode(match[1])) if match else None


def effective_archive(db, row):
    result = dict(row)
    if db.execute('PRAGMA user_version').fetchone()[0] >= 4:
        latest = db.execute('SELECT sha256,size FROM image_versions WHERE archive_id=? ORDER BY id DESC LIMIT 1',
                            (row['id'],)).fetchone()
        if latest:
            result.update(sha256=latest['sha256'], size=latest['size'])
    return result


def archive_deleted(db, archive_id):
    return (db.execute('PRAGMA user_version').fetchone()[0]>=7 and
            bool(db.execute('SELECT 1 FROM deleted_archives WHERE archive_id=?',(archive_id,)).fetchone()))


def unavailable_thread(db, forum_key, tid):
    if db.execute('PRAGMA user_version').fetchone()[0] < 6:
        return False
    return bool(db.execute('SELECT 1 FROM unavailable_threads WHERE forum_key=? AND tid=?',(forum_key,tid)).fetchone())


def stored_manifest(db, archive_id):
    if db.execute('PRAGMA user_version').fetchone()[0] < 4:
        return None
    row = db.execute('SELECT data FROM image_manifests WHERE archive_id=?', (archive_id,)).fetchone()
    return json.loads(row[0]) if row else None


class Store:
    def __init__(self, config: Config):
        self.config = config
        output = config.output_dir
        marker = output / '.discuz-archive.json'
        existed = config.db_path.is_file()
        if not existed and (marker.exists() or any(output.glob('*.html'))):
            raise ArchiveError('History database is missing but archive files/identity exist; restore your backup')
        output.mkdir(parents=True, exist_ok=True, mode=0o700)
        config.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(config.db_path, timeout=15)
        try:
            self._initialize(existed, marker)
        except BaseException:
            self.db.close()
            raise

    def _initialize(self, existed, marker):
        config, output = self.config, self.config.output_dir
        os.chmod(config.db_path, 0o600)
        self.db.row_factory = sqlite3.Row
        if existed:
            tables = {x[0] for x in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            required = {'archives', 'pending', 'meta'} | ({'rejected'} if version >= 2 else set()) | ({'archive_dates'} if version >= 3 else set()) | ({'image_manifests','image_versions','image_jobs'} if version >= 4 else set()) | ({'crawl_failures'} if version >= 5 else set()) | ({'unavailable_threads'} if version >= 6 else set()) | ({'deleted_archives'} if version>=7 else set())
            if not required <= tables or version not in {1, 2, 3, 4, 5, 6, 7}:
                raise ArchiveError('Unknown or incomplete history schema; do not initialize over existing archives')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('BEGIN IMMEDIATE;\n' + SCHEMA + '\nCOMMIT;')
        identity = self.db.execute("SELECT value FROM meta WHERE key='identity'").fetchone()
        if identity is None:
            if marker.exists() or self.db.execute('SELECT count(*) FROM archives').fetchone()[0] or rejected_count(self.db):
                raise ArchiveError('Archive identity is missing; restore the history backup')
            identity = [secrets.token_hex(16)]
            with self.db:
                self.db.execute("INSERT INTO meta VALUES('identity',?)", (identity[0],))
        if marker.exists():
            if json.loads(marker.read_text('utf-8')).get('identity') != identity[0]:
                raise ArchiveError('Output directory belongs to a different history database')
        else:
            if self.db.execute('SELECT count(*) FROM archives').fetchone()[0] or rejected_count(self.db):
                raise ArchiveError('Output identity marker is missing; restore it from backup')
            with marker.open('x', encoding='utf-8') as file:
                json.dump({'identity': identity[0], 'version': 1}, file)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(marker, 0o600)
            fsync_dir(output)

    def close(self):
        self.db.close()

    def record_failure(self, tid, title, url, reason):
        if self.terminal(tid):
            return
        with self.db:
            self.db.execute('INSERT INTO crawl_failures(forum_key,tid,title,url,reason,updated_at) VALUES(?,?,?,?,?,?) '
                'ON CONFLICT(forum_key,tid) DO UPDATE SET title=excluded.title,url=excluded.url,'
                'reason=excluded.reason,updated_at=excluded.updated_at',
                (self.config.forum_key,tid,title,http_url(url),str(reason)[:300],datetime.now(timezone.utc).isoformat()))

    def clear_failure(self, tid):
        self.db.execute('DELETE FROM crawl_failures WHERE forum_key=? AND tid=?',(self.config.forum_key,tid))

    def known(self, tid):
        return self.db.execute('SELECT * FROM archives WHERE forum_key=? AND tid=?',
                               (self.config.forum_key, tid)).fetchone()

    def rejection(self, tid):
        return self.db.execute('SELECT * FROM rejected WHERE forum_key=? AND tid=?',
                               (self.config.forum_key, tid)).fetchone()

    def unavailable(self,tid):
        return unavailable_thread(self.db,self.config.forum_key,tid)

    def mark_unavailable(self,tid,error):
        with self.db:
            self.clear_failure(tid)
            cursor = self.db.execute('INSERT OR IGNORE INTO unavailable_threads VALUES(?,?,?,?)',
                (self.config.forum_key,tid,str(error),datetime.now(timezone.utc).isoformat()))
        LOG.info('thread_unavailable tid=%s reason=%s',tid,str(error))
        return bool(cursor.rowcount)

    def terminal(self, tid):
        return bool(self.known(tid) or self.rejection(tid) or self.unavailable(tid))

    def reject(self, tid: str, error: InsufficientImages):
        if self.terminal(tid):
            return False
        with self.db:
            self.clear_failure(tid)
            cursor = self.db.execute('INSERT INTO rejected VALUES(?,?,?,?,?,?)',
                                    (self.config.forum_key, tid, error.available, error.required,
                                     error.reason, datetime.now(timezone.utc).isoformat(timespec='seconds')))
        return cursor.rowcount == 1

    def path(self, filename: str):
        if Path(filename).name != filename or not filename or filename in {'.', '..'}:
            raise ArchiveError('Invalid archive filename in history')
        path = self.config.output_dir / filename
        if path.is_symlink():
            raise ArchiveError('Archive symlinks are not accepted')
        return path

    def finish(self, row):
        target, temporary = self.path(row['filename']), self.path(row['tmp_name'])
        source = target if target.exists() else temporary
        if not source.is_file():
            raise ArchiveError('Prepared archive file is missing; restore local state before retrying')
        with source.open('rb') as file:
            digest = hashlib.file_digest(file, 'sha256').hexdigest()
            file.seek(0)
            header = file.read(2*1024*1024+65536)
            publication = publication_from_html(header)
            manifest = image_manifest(header)
        if digest != row['sha256'] or source.stat().st_size != row['size']:
            raise ArchiveError('Prepared archive checksum mismatch; refusing to overwrite or refetch')
        if not target.exists():
            os.link(temporary, target)  # Same directory/filesystem; never replace an existing file.
            fsync_dir(self.config.output_dir)
        with self.db:
            self.db.execute('INSERT INTO archives(forum_key,tid,title,filename,sha256,size,archived_at) '
                            'VALUES(?,?,?,?,?,?,?)', tuple(row[k] for k in
                             ('forum_key','tid','title','filename','sha256','size','archived_at')))
            if manifest is not None:
                archive_id = self.db.execute('SELECT id FROM archives WHERE forum_key=? AND tid=?',
                                             (row['forum_key'], row['tid'])).fetchone()[0]
                self.db.execute('INSERT INTO image_manifests VALUES(?,?)', (archive_id,json.dumps(manifest)))
            if publication:
                self.db.execute('INSERT INTO archive_dates VALUES(?,?,?)',
                                (row['forum_key'], row['tid'], publication))
            self.db.execute('DELETE FROM pending WHERE forum_key=? AND tid=?', (row['forum_key'], row['tid']))
            self.clear_failure(row['tid'])
        temporary.unlink(missing_ok=True)
        fsync_dir(self.config.output_dir)

    def delete_archive(self, archive_id):
        row = self.db.execute('SELECT * FROM archives WHERE id=?',(archive_id,)).fetchone()
        if not row:
            raise ArchiveError('Archive not found')
        existing = self.db.execute('SELECT d.*,a.filename FROM deleted_archives d JOIN archives a ON a.id=d.archive_id WHERE archive_id=?',(archive_id,)).fetchone()
        if existing:
            if existing['pending']:
                self.finish_delete(existing)
                return True
            return False
        path = self.path(row['filename'])
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
        if info is not None and not stat.S_ISREG(info.st_mode):
            raise ArchiveError('Deletion target is not a regular archive')
        deletion = dict(archive_id=archive_id,deleted_at=datetime.now(timezone.utc).isoformat(),
                        dev=info.st_dev if info else None,ino=info.st_ino if info else None,
                        pending=1,filename=row['filename'])
        with self.db:
            self.db.execute('INSERT INTO deleted_archives VALUES(:archive_id,:deleted_at,:dev,:ino,:pending)',deletion)
        self.finish_delete(deletion)
        return True

    def finish_delete(self, row):
        name = row['filename']
        if Path(name).name != name or name in {'','.','..'}:
            raise ArchiveError('Unsafe deletion path')
        target = self.config.output_dir/name
        try:
            current = target.lstat()
        except FileNotFoundError:
            current = None
        if current is not None:
            if (not stat.S_ISREG(current.st_mode) or current.st_dev!=row['dev'] or current.st_ino!=row['ino']):
                raise ArchiveError('Deletion target changed; refusing to remove another file')
            target.unlink()
        fsync_dir(self.config.output_dir)
        with self.db:
            self.db.execute('UPDATE deleted_archives SET pending=0 WHERE archive_id=? AND pending=1',(row['archive_id'],))
        LOG.info('archive_deleted archive_id=%s',row['archive_id'])

    def recover_deletions(self):
        rows = self.db.execute('SELECT d.*,a.filename FROM deleted_archives d JOIN archives a ON a.id=d.archive_id WHERE d.pending=1').fetchall()
        for row in rows:
            try:
                self.finish_delete(row)
            except (ArchiveError,OSError) as error:
                LOG.error('archive_delete_pending archive_id=%s reason=%s',row['archive_id'],error)

    def recover(self):
        self.recover_deletions()
        for job in self.db.execute('SELECT * FROM image_jobs').fetchall():
            self.finish_images(job)
        for row in self.db.execute('SELECT * FROM pending').fetchall():
            self.finish(row)
            LOG.info('recovered tid=%s', row['tid'])

    def save(self, tid: str, title: str, data: bytes):
        if self.terminal(tid):
            return
        filename = safe_filename(title)
        reserved = lambda name: self.db.execute('SELECT 1 FROM archives WHERE filename=? UNION ALL '
                                                 'SELECT 1 FROM pending WHERE filename=?', (name,name)).fetchone()
        if self.path(filename).exists() or reserved(filename):
            suffix = hashlib.sha256(self.config.forum_key.encode()).hexdigest()[:8]
            filename = filename[:-5] + f' [{suffix}-{tid}].html'
        if self.path(filename).exists() or reserved(filename):
            raise ArchiveError('Archive filename collision; existing files will never be overwritten')
        descriptor, tmp = tempfile.mkstemp(prefix='.pending-', suffix='.tmp', dir=self.config.output_dir)
        try:
            with os.fdopen(descriptor, 'wb') as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            fsync_dir(self.config.output_dir)
            row = dict(forum_key=self.config.forum_key, tid=tid, title=title, filename=filename,
                       tmp_name=Path(tmp).name, sha256=hashlib.sha256(data).hexdigest(), size=len(data),
                       archived_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
            with self.db:
                self.db.execute('INSERT INTO pending VALUES(:forum_key,:tid,:title,:filename,:tmp_name,:sha256,:size,:archived_at)', row)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        # If commit fails, pending plus complete file remain for local-only recovery.
        self.finish(row)

    def finish_images(self, job):
        row = self.db.execute('SELECT * FROM archives WHERE id=?', (job['archive_id'],)).fetchone()
        if not row:
            raise ArchiveError('Repair archive history is missing')
        if archive_deleted(self.db,row['id']):
            self.path(job['tmp_name']).unlink(missing_ok=True)
            with self.db:
                self.db.execute('DELETE FROM image_jobs WHERE archive_id=?',(row['id'],))
            return
        target, temporary = self.path(row['filename']), self.path(job['tmp_name'])
        if not target.is_file():
            # Missing HTML is normal: never recreate it or block future crawls.
            with self.db:
                if not temporary.exists():
                    self.db.execute('INSERT INTO image_versions(archive_id,sha256,size,repaired_at) VALUES(?,?,?,?)',
                                    (row['id'],job['sha256'],job['size'],datetime.now(timezone.utc).isoformat()))
                    self.db.execute('INSERT OR REPLACE INTO image_manifests VALUES(?,?)', (row['id'],job['manifest']))
                self.db.execute('DELETE FROM image_jobs WHERE archive_id=?', (row['id'],))
            temporary.unlink(missing_ok=True)
            fsync_dir(self.config.output_dir)
            LOG.info('image_repair_archive_moved archive_id=%s',row['id'])
            return
        def digest(path):
            with path.open('rb') as file:
                return hashlib.file_digest(file,'sha256').hexdigest()
        current = digest(target)
        if current != job['sha256']:
            if current != job['old_sha256'] or not temporary.is_file() or digest(temporary) != job['sha256']:
                raise ArchiveError('Image repair checksum mismatch; restore local backup')
            os.replace(temporary, target)
            fsync_dir(self.config.output_dir)
        if target.stat().st_size != job['size']:
            raise ArchiveError('Image repair size mismatch')
        with self.db:
            self.db.execute('INSERT INTO image_versions(archive_id,sha256,size,repaired_at) VALUES(?,?,?,?)',
                            (row['id'],job['sha256'],job['size'],datetime.now(timezone.utc).isoformat()))
            self.db.execute('INSERT OR REPLACE INTO image_manifests VALUES(?,?)', (row['id'],job['manifest']))
            self.db.execute('DELETE FROM image_jobs WHERE archive_id=?', (row['id'],))
        temporary.unlink(missing_ok=True)
        fsync_dir(self.config.output_dir)

    def publish_images(self, row, data, manifest):
        old = effective_archive(self.db, row)
        target = self.path(row['filename'])
        # Recheck after network downloads: moved/changed files must never be recreated.
        with target.open('rb') as file:
            if hashlib.file_digest(file,'sha256').hexdigest() != old['sha256']:
                raise ArchiveError('Archive changed during image repair')
        descriptor, name = tempfile.mkstemp(prefix='.image-repair-',suffix='.tmp',dir=self.config.output_dir)
        try:
            with os.fdopen(descriptor,'wb') as file:
                file.write(data); file.flush(); os.fsync(file.fileno())
            fsync_dir(self.config.output_dir)
            job = dict(archive_id=row['id'],tmp_name=Path(name).name,old_sha256=old['sha256'],
                       sha256=hashlib.sha256(data).hexdigest(),size=len(data),manifest=json.dumps(manifest))
            with self.db:
                self.db.execute('INSERT INTO image_jobs VALUES(:archive_id,:tmp_name,:old_sha256,:sha256,:size,:manifest)',job)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise
        self.finish_images(job)


def legacy_candidates(root, config, page):
    body = next((n for n in root.walk() if re.fullmatch(r'postmessage_\d+',n.attrs.get('id',''))),None)
    if body is None:
        raise ThreadUnavailable('No main post found; unsupported template, login, or access restriction')
    pid = body.attrs['id'].split('_')[-1]
    container = next((n for n in body.ancestors() if n.attrs.get('id') in {'post_'+pid,'pid'+pid}),body)
    scope = [body]
    for ancestor in body.ancestors():
        scope.append(ancestor)
        if ancestor is container:
            break
    if any(needs_access(n) for n in scope):
        raise ArchiveError('Legacy main post requires additional access')
    for node in container.walk():
        if node.tag == 'strong':
            floor = re.fullmatch(r'\s*(\d+)\s*#\s*',node.text())
            if floor and int(floor[1]) != 1:
                raise ThreadUnavailable('Server returned a reply instead of the first floor')
    urls = image_candidates(body,container,config,page)
    if not urls or len(urls)>1000:
        raise ArchiveError('Legacy scan found no usable images or exceeded image count limit')
    return urls


def embedded_image_hashes(data):
    hashes = set()
    pattern = rb'<img\b[^>]*\bsrc=["\']data:image/[^;,"\']+;base64,([A-Za-z0-9+/=\s]+)["\']'
    for match in re.finditer(pattern,data,re.I):
        try:
            image = base64.b64decode(re.sub(rb'\s+',b'',match[1]),validate=True)
        except ValueError:
            raise ArchiveError('Invalid embedded image in legacy archive') from None
        hashes.add(hashlib.sha256(image).hexdigest())
    return hashes


def bootstrap_legacy_images(config, archive_id):
    progress = Progress(config)
    progress.update(phase='legacy_image_scan',stats=dict(archived=0,repaired=0,rejected=0,failed=0))
    store = Store(config)
    try:
        store.recover()
        row = store.db.execute('SELECT * FROM archives WHERE id=? AND forum_key=?',
                               (archive_id,config.forum_key)).fetchone()
        if row is not None and archive_deleted(store.db,row['id']):
            stats = dict(archived=0,repaired=0,rejected=0,failed=0,skipped=1,deleted=1)
            progress.update(status='finished',phase='deleted',stats=stats)
            return stats
        if row is not None and store.unavailable(row['tid']):
            stats = dict(archived=0,repaired=0,rejected=0,failed=0,skipped=1,unavailable=1)
            progress.update(status='finished',phase='unavailable',stats=stats)
            return stats
        if row is None or stored_manifest(store.db,archive_id) is not None:
            raise ArchiveError('Legacy archive missing or already has an image manifest')
        target = store.path(row['filename'])
        old = effective_archive(store.db,row)
        if not target.is_file() or target.stat().st_size>config.max_post_bytes:
            raise ArchiveError('Legacy archive missing or exceeds configured size')
        data = target.read_bytes()
        if hashlib.sha256(data).hexdigest()!=old['sha256']:
            raise ArchiveError('Legacy archive checksum mismatch')
        known = embedded_image_hashes(data)
        client = Client(config)
        client.progress = progress
        client.request_kind = 'legacy_scan'
        root,actual = client.page(original_post_url(config,row))
        if link_identity(actual) != ('thread',str(row['tid'])):
            raise ArchiveError('Legacy scan redirected to a different thread')
        urls = legacy_candidates(root,config,actual)
        failures = [dict(url=url,marker='<!--discuz-legacy:'+hashlib.sha256(url.encode()).hexdigest()+'-->',
                         reason='awaiting_content_comparison') for url in urls]
        manifest = dict(legacy=True,referer=actual,total=len(urls),known_hashes=sorted(known),failures=failures)
        section = ('<section id="discuz-legacy-supplement"><h2>补图</h2>'
                   '<p class="muted">来自重扫时的原帖图片集，原正文及已有图片保持不变。</p>'+
                   ''.join(item['marker'] for item in failures)+'</section>').encode()
        position = data.rfind(b'</article>')
        position = position+len(b'</article>') if position>=0 else data.rfind(b'</main>')
        if position<0:
            raise ArchiveError('Unsupported legacy HTML layout; unchanged')
        data = with_image_manifest(data[:position]+section+data[position:],manifest)
        if len(data)>config.max_post_bytes:
            raise ArchiveError('Legacy supplement exceeds configured archive size')
        # Persist discovery before downloads so later retries need no source-page request.
        store.publish_images(row,data,manifest)
        LOG.info('legacy_manifest_created archive_id=%s candidates=%d existing_images=%d',archive_id,len(urls),len(known))
    except ThreadUnavailable as error:
        store.mark_unavailable(row['tid'],error)
        stats = dict(archived=0,repaired=0,rejected=0,failed=0,skipped=1,unavailable=1)
        progress.update(status='finished',phase='unavailable',stats=stats)
        return stats
    except BaseException:
        progress.update(status='failed',phase='legacy_scan_failed')
        raise
    finally:
        store.close()
    return repair_images(config,archive_id)


def repair_images(config, archive_id):
    progress = Progress(config)
    stats = dict(archived=0,rejected=0,failed=0,repaired=0)
    progress.update(phase='image_repair', stats=stats)
    store = Store(config)
    try:
        store.recover()
        row = store.db.execute('SELECT * FROM archives WHERE id=? AND forum_key=?',
                               (archive_id,config.forum_key)).fetchone()
        if not row:
            raise ArchiveError('Archive not found')
        if archive_deleted(store.db,row['id']):
            stats.update(skipped=1,deleted=1)
            progress.update(status='finished',phase='deleted',stats=stats)
            return stats
        if store.unavailable(row['tid']):
            stats.update(skipped=1,unavailable=1)
            progress.update(status='finished',phase='unavailable',stats=stats)
            return stats
        manifest = stored_manifest(store.db,archive_id)
        if not manifest or not manifest['failures']:
            raise ArchiveError('No recorded failed images to retry')
        target = store.path(row['filename'])
        old = effective_archive(store.db,row)
        if not target.is_file() or target.stat().st_size > config.max_post_bytes:
            raise ArchiveError('Archive missing or exceeds configured size')
        data = target.read_bytes()
        if hashlib.sha256(data).hexdigest() != old['sha256']:
            raise ArchiveError('Archive checksum mismatch')
        client = Client(config)
        client.request_kind = 'image'
        failures = []
        known = set(manifest.get('known_hashes',[]))
        for item in manifest['failures']:
            marker = item['marker'].encode()
            try:
                if marker not in data:
                    raise ArchiveError('Original image placeholder missing')
                image, _, _ = client.fetch(item['url'],config.max_image_bytes,manifest['referer'])
                mime = image_type(image)
                digest = hashlib.sha256(image).hexdigest()
                duplicate = manifest.get('legacy') and digest in known
                tag = b'<img loading="lazy" src="data:'+mime.encode()+b';base64,'+base64.b64encode(image)+b'" alt="">'
                if duplicate:
                    tag = b''
                added = (len(tag)-len(marker))*data.count(marker)
                if len(data)+added > config.max_post_bytes:
                    raise ArchiveError('Repaired archive exceeds configured size')
                data = data.replace(marker,tag)
                if duplicate:
                    stats['matched'] = stats.get('matched',0)+1
                else:
                    stats['repaired'] += 1
                    known.add(digest)
                LOG.info('image_repaired archive_id=%s count=%d',archive_id,stats['repaired'])
            except (ArchiveError,ValueError) as error:
                failures.append(dict(item,reason=str(error)[:300]))
                stats['failed'] += 1
                LOG.warning('image_repair_unavailable archive_id=%s reason=%s',archive_id,str(error)[:300])
            progress.update(stats=stats)
        manifest['failures'] = failures
        if manifest.get('legacy'):
            manifest['known_hashes'] = sorted(known)
        data = with_image_manifest(data,manifest)
        if len(data) > config.max_post_bytes:
            raise ArchiveError('Repaired archive exceeds configured size')
        store.publish_images(row,data,manifest)
        progress.update(status='finished',phase='finished',stats=stats)
        return stats
    except BaseException:
        progress.update(status='failed',phase='failed',stats=stats)
        raise
    finally:
        store.close()


def crawl(config: Config, *, _lock_held=False):
    stats = dict(boards=0, pages=0, archived=0, rejected=0, skipped=0, failed=0)
    started = time.monotonic()
    with (nullcontext() if _lock_held else crawl_lock(config)):
        progress = Progress(config)
        progress.update(phase='initializing', stats=stats)
        LOG.info('crawl_started min_images=%d interval=%.2f timeout=%.2f retries=%d',
                 config.min_images, config.interval, config.timeout, config.retries)
        try:
            store = Store(config)
        except BaseException:
            progress.update(status='failed', phase='initializing_failed')
            raise
        try:
            LOG.info('recovery_started')
            progress.update(phase='recovery')
            store.recover()
            client = Client(config)
            client.progress = progress
            client.request_kind = 'home'
            progress.update(phase='home')
            LOG.info('home_started')
            root, base = client.page(config.url)
            style = forum_style(root, base, config.style)
            queue = deque(config.fids or board_ids(root, base))
            if not queue:
                raise ArchiveError('No boards discovered; check login, template, or configure forum.fids')
            LOG.info('boards_discovered count=%d style=%s', len(queue), style)
            seen_boards, seen_threads = set(), set()
            while queue:
                fid = queue.popleft()
                if fid in seen_boards or fid in config.exclude_fids:
                    continue
                seen_boards.add(fid)
                stats['boards'] += 1
                page, maximum = 1, 1
                sticky_proof = None
                reported_stickies = set()
                try:
                    while page <= maximum:
                        if page > config.max_pages:
                            raise ArchiveError('Board page limit reached; this scan is incomplete')
                        listing = board_url(base, style, fid, page)
                        client.request_kind = 'listing'
                        progress.update(phase='listing', fid=fid, tid=None, stats=stats)
                        LOG.info('board_page_started fid=%s page=%d known_last_page=%d', fid, page, maximum)
                        document, actual = client.page(listing, base)
                        stats['pages'] += 1
                        board_summaries = {n.attrs['summary'] for n in document.walk()
                                           if n.attrs.get('id') == 'threadlisttableid' and
                                           re.fullmatch(r'forum_\d+', n.attrs.get('summary', ''))}
                        if board_summaries and 'forum_'+fid not in board_summaries:
                            raise ArchiveError('Server returned a different board; refusing an incomplete/misdirected scan')
                        if not config.fids:
                            queue.extend(x for x in board_ids(document, actual) if x not in seen_boards)
                        maximum = max(maximum, last_page(document, fid, actual, page))
                        confirmed = digest_filter_active(document, actual, fid)
                        explicit = set(digest_threads(document, actual))
                        verified = set()
                        if confirmed:
                            uncertain = sticky_ids(document) - explicit
                            verified.update(tid for tid in uncertain if store.terminal(tid))
                            uncertain -= verified
                            if uncertain and sticky_proof is None:
                                client.request_kind = 'sticky_verification'
                                progress.update(phase='sticky_verification')
                                ordinary, ordinary_url = client.page(board_url(base, style, fid, 1, digest=False), actual)
                                sticky_proof = set(digest_threads(ordinary, ordinary_url))
                            verified.update(uncertain & (sticky_proof or set()))
                            unresolved = uncertain - verified
                            newly_unresolved = unresolved - reported_stickies
                            if newly_unresolved:
                                stats['failed'] += len(newly_unresolved)
                                LOG.error('unverified_digest_stickies fid=%s count=%d; not archived', fid, len(newly_unresolved))
                                reported_stickies.update(newly_unresolved)
                        tids = list(digest_threads(document, actual, confirmed, verified))
                        LOG.info('board_page_parsed fid=%s page=%d candidates=%d last_page=%d',
                                 fid, page, len(tids), maximum)
                        if not confirmed and not explicit:
                            raise ArchiveError('Server did not confirm digest filtering and no digest markers were found')
                        if not tids and not any(n.attrs.get('id') == 'threadlisttableid' or
                                                n.tag == 'table' and 'threadlist' in n.classes() or
                                                re.match(r'(?:normal|stick)thread_', n.attrs.get('id',''))
                                                for n in document.walk()):
                            raise ArchiveError('Cannot verify digest listing; login or unsupported template')
                        for tid in tids:
                            if tid in seen_threads:
                                continue
                            seen_threads.add(tid)
                            known = store.known(tid)
                            if known:
                                stats['skipped'] += 1
                                LOG.debug('history_skip tid=%s state=archived', tid)
                                continue
                            if store.unavailable(tid):
                                stats['skipped'] += 1
                                continue
                            if store.rejection(tid):
                                stats['skipped'] += 1
                                LOG.debug('history_skip tid=%s state=rejected', tid)
                                continue
                            candidate_url = thread_url(base,style,tid)
                            candidate_title = next((n.text().strip() for n in document.walk() if n.tag == 'a' and
                                link_identity(urljoin(actual,n.attrs.get('href',''))) == ('thread',tid) and n.text().strip()), '帖子 '+tid)
                            try:
                                client.request_kind = 'post'
                                progress.update(phase='post', tid=tid, image_attempts=0,
                                                image_available=0, image_failed=0, download_total=0,
                                                download_completed=0, download_failed=0, stats=stats)
                                LOG.info('post_started fid=%s tid=%s', fid, tid)
                                try:
                                    post, post_url = client.page(thread_url(base, style, tid), actual)
                                except FetchError as error:
                                    if config.min_images and error.status in {401, 403, 404, 410}:
                                        raise InsufficientImages(0, config.min_images, f'post_http_{error.status}') from None
                                    raise
                                candidate_title = next((n.text().strip() for n in post.walk() if n.attrs.get('id') == 'thread_subject'),candidate_title)
                                title, data = extract_post(post, client, post_url)
                                progress.update(phase='saving')
                                store.save(tid, title, data)
                                stats['archived'] += 1
                                LOG.info('archived tid=%s bytes=%d', tid, len(data))
                            except ThreadUnavailable as error:
                                store.mark_unavailable(tid,error)
                                stats['skipped'] += 1
                                stats['unavailable'] = stats.get('unavailable',0)+1
                            except InsufficientImages as error:
                                if store.reject(tid, error):
                                    stats['rejected'] += 1
                                LOG.info('permanently_rejected tid=%s available=%d required=%d reason=%s',
                                         tid, error.available, error.required, error.reason)
                            except ArchiveError as error:
                                stats['failed'] += 1
                                store.record_failure(tid,candidate_title,candidate_url,error)
                                LOG.error('post_failed tid=%s reason=%s', tid, error)
                            progress.update(stats=stats)
                        page += 1
                except ArchiveError as error:
                    stats['failed'] += 1
                    LOG.error('board_failed fid=%s reason=%s', fid, error)
            stats['elapsed_ms'] = int((time.monotonic()-started)*1000)
            with store.db:
                store.db.execute("INSERT OR REPLACE INTO meta VALUES('last_run',?)", (json.dumps(stats),))
        finally:
            failed = sys.exc_info()[0] is not None
            progress.update(status='failed' if failed else 'finished',
                            phase='failed' if failed else 'finished', stats=stats)
            store.close()
    LOG.info('crawl_finished %s', json.dumps(stats, sort_keys=True))
    return stats


@contextmanager
def readonly_db(config: Config):
    if not config.db_path.is_file():
        raise ArchiveError('History database is missing; run the crawler first')
    db = sqlite3.connect(config.db_path.as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        yield db
    finally:
        db.close()


def rejected_count(db):
    # Readers can inspect v1 data without writing a migration or starting a crawl.
    if db.execute('PRAGMA user_version').fetchone()[0] == 1:
        return 0
    return db.execute('SELECT count(*) FROM rejected').fetchone()[0]


def check_local(config: Config):
    failures, missing, count = [], [], 0
    with readonly_db(config) as db:
        identity = db.execute("SELECT value FROM meta WHERE key='identity'").fetchone()
        marker = config.output_dir / '.discuz-archive.json'
        if not marker.is_file() or not identity or json.loads(marker.read_text()).get('identity') != identity[0]:
            failures.append('identity_mismatch')
        for row in db.execute('SELECT * FROM archives'):
            row = effective_archive(db,row)
            count += 1
            if archive_deleted(db,row['id']):
                continue
            path = config.output_dir / row['filename']
            if Path(row['filename']).name != row['filename'] or path.is_symlink():
                failures.append('unsafe:' + row['tid'])
                continue
            if not path.exists():
                missing.append(row['tid'])
                continue
            if not path.is_file():
                failures.append('unsafe:' + row['tid'])
                continue
            try:
                with path.open('rb') as file:
                    digest = hashlib.file_digest(file, 'sha256').hexdigest()
                    actual_size = os.fstat(file.fileno()).st_size
            except FileNotFoundError:
                missing.append(row['tid'])
                continue
            if digest != row['sha256'] or actual_size != row['size']:
                failures.append('checksum_mismatch:' + row['tid'])
        pending = db.execute('SELECT count(*) FROM pending').fetchone()[0]
        if db.execute('PRAGMA user_version').fetchone()[0] >= 4:
            pending += db.execute('SELECT count(*) FROM image_jobs').fetchone()[0]
        if db.execute('PRAGMA user_version').fetchone()[0]>=7:
            pending += db.execute('SELECT count(*) FROM deleted_archives WHERE pending=1').fetchone()[0]
        rejected = rejected_count(db)
    print(json.dumps(dict(archives=count, rejected=rejected, pending=pending,
                         missing_files=missing, errors=failures), ensure_ascii=False))
    return not failures and not pending


ICON = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="12" fill="#39634d"/><path d="M18 16h28v34H18z" fill="#fff"/><path d="M24 25h16M24 32h16M24 39h10" stroke="#39634d" stroke-width="3"/></svg>'
SW = b'''const NAME='discuz-shell-v1';self.addEventListener('install',e=>e.waitUntil(caches.open(NAME).then(c=>c.addAll(['/offline','/icon.svg']))));self.addEventListener('activate',e=>e.waitUntil(caches.keys().then(keys=>Promise.all(keys.filter(k=>k.startsWith('discuz-shell-')&&k!==NAME).map(k=>caches.delete(k))))));self.addEventListener('fetch',e=>{if(e.request.mode==='navigate'&&new URL(e.request.url).origin===self.location.origin)e.respondWith(fetch(e.request).catch(()=>caches.match('/offline')))});'''


def listing_options(query):
    params = parse_qs(query, keep_blank_values=True)

    def option(key, default):
        values = params.get(key, [default])
        if len(values) != 1:
            raise ValueError('Duplicate listing option')
        return values[0]

    page, size, sort = option('page', '1'), option('per_page', '50'), option('sort', 'archived_desc')
    if not page.isascii() or not page.isdecimal() or not 1 <= int(page) <= 1000000:
        raise ValueError('Invalid page')
    if size not in {'20', '50', '100'} or sort not in {'archived_desc', 'published_desc', 'published_asc'}:
        raise ValueError('Invalid listing option')
    return int(page), int(size), sort


def listing_url(prefix, page, size, sort):
    params = {'page': str(page)}
    if size != 50 or sort != 'archived_desc':
        params.update(per_page=str(size), sort=sort)
    return prefix + '/?' + urlencode(params)


def listing_rows(db, page, size, sort):
    modern = db.execute('PRAGMA user_version').fetchone()[0] >= 3
    date = 'd.published_at' if modern else 'NULL'
    join = ' LEFT JOIN archive_dates d ON a.forum_key=d.forum_key AND a.tid=d.tid' if modern else ''
    ordering = {'archived_desc': 'a.archived_at DESC,a.id DESC',
                'published_desc': f'({date} IS NULL) ASC,{date} DESC,a.id DESC',
                'published_asc': f'({date} IS NULL) ASC,{date} ASC,a.id DESC'}[sort]
    where = ' WHERE NOT EXISTS(SELECT 1 FROM deleted_archives x WHERE x.archive_id=a.id)' if db.execute('PRAGMA user_version').fetchone()[0]>=7 else ''
    count = db.execute('SELECT count(*) FROM archives a'+where).fetchone()[0]
    rows = db.execute(f'SELECT a.id,a.title,a.archived_at,{date} AS published_at FROM archives a{join}{where} '
                      f'ORDER BY {ordering} LIMIT ? OFFSET ?', (size, (page-1)*size)).fetchall()
    return count, rows


def render_listing(prefix, count, rows, page, size, sort):
    content = '<p class="label">离线阅读</p><h1>帖子存档</h1><p class="muted">共 ' + str(count) + ' 篇</p>'
    content += '<form class="toolbar" method="get" action="' + prefix + '/"><label for="sort">排序<select id="sort" name="sort">'
    for value, label in (('archived_desc', '归档时间：新到旧'), ('published_desc', '发帖时间：新到旧'), ('published_asc', '发帖时间：旧到新')):
        content += '<option value="'+value+'"'+(' selected' if value == sort else '')+'>'+label+'</option>'
    content += '</select></label><label for="per_page">每页<select id="per_page" name="per_page">'
    for value in (20, 50, 100):
        content += '<option value="'+str(value)+'"'+(' selected' if value == size else '')+'>'+str(value)+' 篇</option>'
    content += '</select></label><button type="submit">应用</button></form>'
    toggle = 'published_asc' if sort == 'published_desc' else 'published_desc'
    arrow = ' ↓' if sort == 'published_desc' else (' ↑' if sort == 'published_asc' else '')
    aria = 'descending' if sort == 'published_desc' else ('ascending' if sort == 'published_asc' else 'none')
    content += '<table class="archive-list"><thead><tr><th>标题</th><th aria-sort="'+aria+'"><a href="'+html.escape(listing_url(prefix, 1, size, toggle), quote=True)+'">原始发帖时间'+arrow+'</a></th><th>归档时间</th></tr></thead><tbody>'
    for row in rows:
        publication = row['published_at']
        stamp = ('<time datetime="'+html.escape(publication.replace(' ', 'T'), quote=True)+'">'+html.escape(publication)+'</time>') if publication else '<span class="muted">未知</span>'
        content += '<tr><td><a href="'+prefix+'/post/'+str(row['id'])+'">'+html.escape(row['title'])+'</a></td><td data-label="发帖">'+stamp+'</td><td data-label="归档"><time>'+html.escape(row['archived_at'][:10])+'</time></td></tr>'
    content += '</tbody></table>' + ('<p class="muted">还没有存档。</p>' if not count else '') + '<nav>'
    if page > 1:
        content += '<a href="'+html.escape(listing_url(prefix,page-1,size,sort),quote=True)+'">上一页</a>'
    if page*size < count:
        content += '<a href="'+html.escape(listing_url(prefix,page+1,size,sort),quote=True)+'">下一页</a>'
    return content+'</nav><footer><details><summary>关于</summary><p>本地首次存档，只读浏览。内容版权归原作者所有。作者：***。</p></details></footer>'


def crawl_is_running(config):
    try:
        descriptor = os.open(str(config.db_path)+'.lock', os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
    finally:
        os.close(descriptor)


def crawl_status(config):
    running = crawl_is_running(config)
    state = read_progress(config)
    if not state:
        return dict(running=running, message='正在检查…' if running else '尚无检查记录')
    stats = state.get('stats') or {}
    label = '正在检查' if running else ('上次完成' if state.get('status') == 'finished' else '上次检查中断或失败')
    stamp = str(state.get('updated_at', '')).replace('T', ' ').replace('+00:00', ' UTC')
    message = (label+' · '+stamp+' · 新增 '+str(stats.get('archived', 0))+
               ' · 补图 '+str(stats.get('repaired', 0))+' · 永久跳过 '+str(stats.get('rejected', 0)+stats.get('unavailable',0))+' · 失败 '+str(stats.get('failed', 0)))
    return dict(running=running, message=message)


class ManualCrawl:
    def __init__(self, config):
        self.config = config

    def start(self, archive_id=None, items=None, legacy_id=None):
        # Reserve the same CLI/timer lock before acknowledging the HTTP request.
        guard = crawl_lock(self.config)
        guard.__enter__()
        try:
            Progress(self.config).update(phase='queued')
            worker = threading.Thread(target=self.run, args=(guard,archive_id,items,legacy_id), name='manual-crawl', daemon=True)
            worker.start()
        except BaseException:
            guard.__exit__(*sys.exc_info())
            raise
        LOG.info('manual_crawl_accepted')

    def run(self, guard, archive_id=None, items=None, legacy_id=None):
        try:
            if legacy_id is not None:
                bootstrap_legacy_images(self.config,legacy_id)
            elif items is not None:
                retry_failed_posts(self.config,items)
            elif archive_id is None:
                crawl(self.config, _lock_held=True)
            else:
                repair_images(self.config,archive_id)
        except Exception as error:
            LOG.error('manual_crawl_failed type=%s', type(error).__name__)
            try:
                state = read_progress(self.config)
                if not state or state.get('status') == 'running':
                    Progress(self.config).update(status='failed', phase='failed')
            except OSError:
                LOG.exception('manual_crawl_progress_failed')
        finally:
            guard.__exit__(None, None, None)


def original_post_url(config, row, manifest=None):
    if manifest and manifest.get('referer'):
        return http_url(manifest['referer'])
    path = config.output_dir / row['filename']
    if path.is_file() and not path.is_symlink():
        with path.open('rb') as file:
            file.seek(max(0,os.fstat(file.fileno()).st_size-32768))
            tail = file.read(32768).decode('utf-8',errors='ignore')
        match = re.search(r'来源：<a[^>]*href="([^"]+)"',tail)
        if match:
            try:
                return http_url(html.unescape(match[1]))
            except (ValueError,ArchiveError):
                pass
    style = 'x' if 'forum.php' in urlsplit(config.url).path else config.style
    return thread_url(config.url,style,str(row['tid']))


def failure_items(db, config):
    items = []
    version = db.execute('PRAGMA user_version').fetchone()[0]
    post_dead = ' AND NOT EXISTS(SELECT 1 FROM unavailable_threads u WHERE u.forum_key=f.forum_key AND u.tid=f.tid)' if version>=6 else ''
    image_dead = ' AND NOT EXISTS(SELECT 1 FROM unavailable_threads u WHERE u.forum_key=a.forum_key AND u.tid=a.tid)' if version>=6 else ''
    if version>=7:
        image_dead += ' AND NOT EXISTS(SELECT 1 FROM deleted_archives x WHERE x.archive_id=a.id)'
    if version >= 5:
        for row in db.execute('SELECT f.* FROM crawl_failures f WHERE forum_key=? AND NOT EXISTS '
            '(SELECT 1 FROM archives a WHERE a.forum_key=f.forum_key AND a.tid=f.tid) AND NOT EXISTS '
            '(SELECT 1 FROM rejected r WHERE r.forum_key=f.forum_key AND r.tid=f.tid)'+post_dead+' ORDER BY id', (config.forum_key,)):
            items.append(dict(kind='post',id=row['id'],title=row['title'],url=row['url'],reason=row['reason']))
    if version >= 4:
        for row in db.execute('SELECT a.*,m.data FROM archives a JOIN image_manifests m ON a.id=m.archive_id '
                              'WHERE a.forum_key=?'+image_dead+' ORDER BY a.id',(config.forum_key,)):
            manifest = json.loads(row['data'])
            if manifest['failures']:
                items.append(dict(kind='images',id=row['id'],title=row['title'],url=manifest['referer'],
                    reason='缺图 '+str(len(manifest['failures']))+'/'+str(manifest['total'])))
    return items


def retry_failed_posts(config, items):
    aggregate = dict(archived=0,repaired=0,rejected=0,failed=0)
    progress = Progress(config)
    progress.update(phase='retry_failures',stats=aggregate)
    for item in items:
        try:
            if item['kind'] == 'images':
                result = repair_images(config,item['id'])
                aggregate['repaired'] += result['repaired']
                aggregate['failed'] += result['failed']
                aggregate['unavailable'] = aggregate.get('unavailable',0)+result.get('unavailable',0)
            else:
                store = Store(config)
                try:
                    store.recover()
                    row = store.db.execute('SELECT * FROM crawl_failures WHERE id=? AND forum_key=?',
                        (item['id'],config.forum_key)).fetchone()
                    if row and not store.terminal(row['tid']):
                        try:
                            client = Client(config)
                            client.progress = progress
                            client.request_kind = 'post'
                            try:
                                post,actual = client.page(row['url'])
                            except FetchError as error:
                                if config.min_images and error.status in {401,403,404,410}:
                                    raise InsufficientImages(0,config.min_images,f'post_http_{error.status}') from None
                                raise
                            title,data = extract_post(post,client,actual)
                            store.save(row['tid'],title,data)
                            aggregate['archived'] += 1
                        except ThreadUnavailable as error:
                            store.mark_unavailable(row['tid'],error)
                            aggregate['unavailable'] = aggregate.get('unavailable',0)+1
                        except InsufficientImages as error:
                            store.reject(row['tid'],error)
                            aggregate['rejected'] += 1
                        except ArchiveError as error:
                            store.record_failure(row['tid'],row['title'],row['url'],error)
                            aggregate['failed'] += 1
                finally:
                    store.close()
        except (ArchiveError,OSError,sqlite3.Error) as error:
            LOG.error('failure_retry_failed kind=%s id=%s reason=%s',item['kind'],item['id'],error)
            aggregate['failed'] += 1
        progress.update(status='running',phase='retry_failures',stats=aggregate)
    progress.update(status='finished',phase='finished',stats=aggregate)
    return aggregate


def disk_usage(roots):
    seen, total, errors = set(),0,0
    stack = list(roots)
    while stack:
        path = Path(stack.pop())
        try:
            info = path.lstat()
            if path.is_symlink() or (info.st_dev,info.st_ino) in seen:
                continue
            seen.add((info.st_dev,info.st_ino))
            total += info.st_blocks*512 if hasattr(info,'st_blocks') else info.st_size
            if path.is_dir():
                with os.scandir(path) as children:
                    stack.extend(Path(entry.path) for entry in children)
        except FileNotFoundError:
            continue
        except OSError:
            errors += 1
    return dict(bytes=total,errors=errors,updated_at=datetime.now(timezone.utc).isoformat())


class DiskStats:
    def __init__(self,config):
        self.roots = (config.output_dir,config.db_path.parent)
        self.value = None
        self.lock = threading.Lock()
        self.scanning = False
        self.updated = 0
        self.refresh()

    def refresh(self):
        with self.lock:
            if self.scanning:
                return
            self.scanning = True
        def scan():
            try:
                result = disk_usage(self.roots)
                with self.lock:
                    self.value,self.updated = result,time.monotonic()
            finally:
                with self.lock:
                    self.scanning = False
        threading.Thread(target=scan,name='disk-stats',daemon=True).start()

    def snapshot(self):
        if time.monotonic()-self.updated > 60:
            self.refresh()
        with self.lock:
            return dict(self.value) if self.value else None


def render_failure_dialog(prefix, items, csrf, running):
    content = '<button type="button" id="show-failures">失败 '+str(len(items))+'</button>'
    content += '<dialog id="failures-dialog"><form method="dialog"><button>关闭</button></form><h2>失败帖子</h2>'
    def form(action,label):
        return ('<form method="post" action="'+prefix+action+'"><input type="hidden" name="csrf" value="'+csrf+'">'
                '<button type="submit"'+(' disabled' if running else '')+'>'+label+'</button></form>')
    if items:
        content += form('/api/failures/retry-all','重试所有')
    else:
        content += '<p>没有待重试的帖子。</p>'
    content += '<table class="archive-list"><thead><tr><th>标题</th><th>原因</th><th>操作</th></tr></thead><tbody>'
    for item in items:
        action = '/api/post/'+str(item['id'])+'/retry-images' if item['kind']=='images' else '/api/failures/post/'+str(item['id'])+'/retry'
        content += '<tr><td><a target="_blank" rel="noreferrer" href="'+html.escape(item['url'],quote=True)+'">'+html.escape(item['title'])+'</a></td><td>'+html.escape(item['reason'])+'</td><td>'+form(action,'重试')+'</td></tr>'
    return content+'</tbody></table></dialog>'


def format_bytes(value):
    value = max(0,int(value))
    if value < 1024:
        return str(value)+' B'
    number = float(value)
    for unit in ('KiB','MiB','GiB','TiB','PiB'):
        number /= 1024
        if number < 1024 or unit == 'PiB':
            return f'{number:.2f} {unit}'


def open_archive_file(config, row):
    name = row['filename']
    if not name or Path(name).name != name or name in {'.','..'}:
        raise ArchiveError('Unsafe local archive path')
    descriptor = os.open(config.output_dir/name,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0))
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ArchiveError('Archive is not a regular file')
    return os.fdopen(descriptor,'rb')


class InlineArchiveParser(HTMLParser):
    """Render untrusted archive HTML inside the trusted reader without active content."""
    allowed = {'article','section','div','p','span','br','hr','wbr','h1','h2','h3','h4','h5','h6',
               'strong','b','em','i','u','s','del','ins','sub','sup','small','pre','code','kbd',
               'blockquote','q','ul','ol','li','dl','dt','dd','table','thead','tbody','tfoot','tr',
               'th','td','caption','a','img','figure','figcaption','details','summary','footer','time'}
    blocked_tags = {'head','title','script','style','iframe','object','embed','svg','math','form',
                    'button','input','textarea','select','template','noscript','audio','video','canvas'}

    def __init__(self, emit):
        super().__init__(convert_charrefs=True)
        self.emit = emit
        self.blocked = []
        self.stack = []
        self.title_removed = False
        self.meta_depth = 0
        self.meta_tail = ''

    def flush_meta(self):
        if self.meta_tail:
            self.emit(html.escape(self.meta_tail,quote=False))
            self.meta_tail = ''

    def handle_starttag(self,tag,attrs):
        if self.blocked:
            if tag not in VOID:
                self.blocked.append(tag)
            return
        self.flush_meta()
        if tag in self.blocked_tags:
            if tag not in VOID:
                self.blocked = [tag]
            return
        if tag not in self.allowed:
            return
        if tag == 'h1' and not self.title_removed:
            self.title_removed = True
            self.blocked = ['h1']
            return
        output_tag = 'h2' if tag == 'h1' else tag
        values = {key:value or '' for key,value in attrs}
        output = {}
        if tag == 'img':
            source = values.get('src','')
            if not re.fullmatch(r'data:image/(?:png|jpe?g|gif|webp|avif);base64,[A-Za-z0-9+/=\s]+',source,re.I):
                return
            output.update(src=source,alt=values.get('alt',''),loading='lazy')
        if tag == 'a':
            href = values.get('href','')
            if href.startswith('#'):
                output['href'] = '#archive-'+href[1:]
            else:
                try:
                    output['href'] = http_url(href)
                    output.update(rel='noreferrer noopener',target='_blank')
                except (ArchiveError,ValueError):
                    pass
        if values.get('id'):
            output['id'] = 'archive-'+values['id']
        classes = set(values.get('class','').split()) & {'meta','muted'}
        is_meta = 'meta' in classes
        if classes:
            output['class'] = ' '.join(sorted(classes))
        if values.get('title'):
            output['title'] = values['title']
        for key in ('colspan','rowspan') if tag in {'td','th'} else ():
            value = values.get(key,'')
            if len(value)<=4 and value.isascii() and value.isdecimal() and 0 < int(value) <= 1000:
                output[key] = value
        attributes = ''.join(' '+key+'="'+html.escape(value,quote=True)+'"' for key,value in output.items())
        self.emit('<'+output_tag+attributes+'>')
        if tag not in VOID:
            self.stack.append((tag,output_tag,is_meta))
            self.meta_depth += int(is_meta)

    def handle_endtag(self,tag):
        if self.blocked:
            if tag in self.blocked:
                self.blocked = self.blocked[:len(self.blocked)-1-self.blocked[::-1].index(tag)]
            return
        match = next((index for index in range(len(self.stack)-1,-1,-1) if self.stack[index][0]==tag),None)
        if match is not None:
            self.flush_meta()
            while len(self.stack)>match:
                _,output_tag,is_meta = self.stack.pop()
                self.emit('</'+output_tag+'>')
                self.meta_depth -= int(is_meta)

    def handle_startendtag(self,tag,attrs):
        self.handle_starttag(tag,attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_data(self,data):
        if not self.blocked:
            if self.meta_depth:
                data = (self.meta_tail+data).replace('发短消息','')
                self.meta_tail = data[-3:]
                data = data[:-3]
            self.emit(html.escape(data,quote=False))

    def close(self):
        super().close()
        self.flush_meta()
        while self.stack:
            _,tag,_ = self.stack.pop()
            self.emit('</'+tag+'>')


def stream_archive(src, emit, max_pending=64*1024*1024):
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    parser = InlineArchiveParser(emit)
    while chunk := src.read(128*1024):
        parser.feed(decoder.decode(chunk))
        if len(parser.rawdata)>max_pending:
            raise ArchiveError('Archive HTML tag exceeds reader buffer limit')
    parser.feed(decoder.decode(b'',final=True))
    parser.close()


def post_usage(info):
    allocated = (info.st_blocks*512 if hasattr(info,'st_blocks') else info.st_size) if info else 0
    size = info.st_size if info else 0
    return '<p class="muted" id="post-usage">此帖磁盘占用：'+format_bytes(allocated)+' · 文件大小：'+format_bytes(size)+'</p>'


def render_post_controls(config,prefix,row,manifest,dead,csrf,state,info):
    url = prefix+'/post/'+str(row['id'])
    source = original_post_url(config,row,manifest)
    content = ('<p><a href="'+prefix+'/">返回列表</a></p><h1>'+html.escape(row['title'])+'</h1>'
               '<div class="post-actions"><a rel="noreferrer" target="_blank" href="'+html.escape(source,quote=True)+'">原帖</a>'
               '<a href="'+url+'?download=1">下载单文件存档</a><a class="danger" href="'+url+'/delete">删除本地存档</a></div>'+post_usage(info))
    def retry_form(route,label):
        return ('<form method="post" action="'+prefix+'/api/post/'+str(row['id'])+route+'">'
                '<input type="hidden" name="csrf" value="'+csrf+'">'
                '<button id="crawl-button" type="submit"'+(' disabled' if state['running'] else '')+'>'+label+'</button></form>')
    if dead:
        return content+'<p>原帖已失效，不再重试。已有存档继续保留。</p>'
    if manifest is None:
        content += '<p>此旧存档尚未建立图片清单。</p>'+retry_form('/rescan-images','重扫原帖并补图')
        content += '<p class="muted">首次会下载候选图片比对；保留原正文和已有图片，新增图片追加到末尾。</p>'
    else:
        failed = len(manifest['failures'])
        if manifest.get('legacy'):
            content += '<p>重扫候选图片 '+str(failed)+'/'+str(manifest['total'])+' 尚未完成</p>'
        else:
            content += '<p>原帖 '+str(failed)+'/'+str(manifest['total'])+' 张图片下载失败</p>'
        if failed:
            content += retry_form('/retry-images','重试失败图片')+'<p class="muted">仅补齐首次存档失败图片，保留原正文。</p>'
        else:
            content += '<button id="crawl-button" hidden'+(' disabled' if state['running'] else '')+'>检查中</button>'
    return content+'<p id="crawl-status" class="muted" role="status">'+html.escape(state['message'])+'</p>'


def make_web_server(config: Config):
    prefix = normalize_base_path(config.web_base_path)
    token = ''
    if config.web_token_file:
        token = config.web_token_file.read_text('utf-8').strip()
        if len(token) < 24:
            raise ArchiveError('Web token must contain at least 24 characters')
    if config.web_host not in {'127.0.0.1', 'localhost', '::1'} and not token:
        raise ArchiveError('Remote Web binding requires web.token_file; use a local HTTPS reverse proxy')
    csrf_token = secrets.token_urlsafe(32)
    manual = ManualCrawl(config)
    disks = DiskStats(config)
    cache_lock = threading.Lock()
    cached_state = [0.0, {}]

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, fmt, *args):
            LOG.debug('web status=%s', str(args[1]) if len(args) > 1 else 'request')

        def send_headers(self,status=200,mime='text/html; charset=utf-8',length=None,extra=None):
            headers = {'Content-Type':mime,'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
                       'Referrer-Policy':'same-origin','X-Frame-Options':'DENY',
                       'Content-Security-Policy':CSP.replace("form-action 'none'", "form-action 'self'")+"; script-src 'self'; worker-src 'self'; manifest-src 'self'; connect-src 'self'; frame-src 'none'; img-src-elem 'self' data:"}
            if length is not None:
                headers['Content-Length'] = str(length)
            headers.update(extra or {})
            self.send_response(status)
            for key,value in headers.items():
                self.send_header(key,value)
            self.end_headers()

        def send_data(self,data,mime='text/html; charset=utf-8',status=200,extra=None):
            self.send_headers(status,mime,len(data),extra)
            if self.command != 'HEAD':
                self.wfile.write(data)

        def send_inline(self,src,title,controls,archive_id):
            marker = b'<!--reader-content-->'
            page = shell(title,controls+'<section class="post-body"><!--reader-content--></section>',web=True,base_path=prefix)
            before,after = page.rsplit(marker,1)
            self.close_connection = True
            self.send_headers(extra={'Connection':'close','X-Archive-View':'inline'})
            if self.command == 'HEAD':
                return
            started = time.monotonic()
            try:
                self.wfile.write(before)
                stream_archive(src,lambda text:self.wfile.write(text.encode('utf-8')),
                               max_pending=config.max_image_bytes*4//3+2*1024*1024)
                self.wfile.write(after)
            except (BrokenPipeError,ConnectionResetError):
                LOG.debug('reader_disconnected archive_id=%s',archive_id)
            except (ArchiveError,OSError,ValueError) as error:
                LOG.warning('inline_read_failed archive_id=%s reason=%s',archive_id,error)
            finally:
                LOG.debug('inline_read_finished archive_id=%s elapsed_ms=%d',archive_id,int((time.monotonic()-started)*1000))

        def delete_post(self,archive_id):
            try:
                with readonly_db(config) as db:
                    row = db.execute('SELECT 1 FROM archives WHERE id=?',(archive_id,)).fetchone()
            except ArchiveError:
                row = None
            if not row:
                return self.send_data(b'Archive not found','text/plain',404)
            with crawl_lock(config):
                try:
                    store = Store(config)
                    try:
                        store.recover()
                        changed = store.delete_archive(archive_id)
                    finally:
                        store.close()
                except (ArchiveError,OSError,sqlite3.Error) as error:
                    LOG.error('archive_delete_failed archive_id=%s reason=%s',archive_id,error)
                    return self.send_data('删除尚未完成，请检查日志或稍后重试。'.encode(),'text/plain; charset=utf-8',503)
            if not changed:
                return self.send_data('此存档已删除。'.encode(),'text/plain; charset=utf-8',410)
            disks.refresh()
            with cache_lock:
                cached_state[0] = 0.0
            return self.send_data(b'','text/plain',303,{'Location':prefix+'/'})

        def authenticated(self):
            if not token:
                return True
            expected = 'Basic ' + base64.b64encode(('archive:'+token).encode()).decode()
            if hmac.compare_digest(self.headers.get('Authorization', ''), expected):
                return True
            self.send_data(b'Authentication required', 'text/plain', 401,
                           {'WWW-Authenticate': 'Basic realm="Archive", charset="UTF-8"'})
            return False

        def do_POST(self):
            # Close rejected bodies rather than reinterpreting them as another request.
            self.close_connection = True
            if not self.authenticated():
                return
            repair_match = re.fullmatch(re.escape(prefix)+r'/api/post/(\d+)/retry-images',self.path)
            delete_match = re.fullmatch(re.escape(prefix)+r'/api/post/(\d+)/delete',self.path)
            legacy_match = re.fullmatch(re.escape(prefix)+r'/api/post/(\d+)/rescan-images',self.path)
            failed_match = re.fullmatch(re.escape(prefix)+r'/api/failures/post/(\d+)/retry',self.path)
            retry_all = self.path == prefix+'/api/failures/retry-all'
            if self.path != prefix+'/api/crawl' and not repair_match and not failed_match and not retry_all and not legacy_match and not delete_match:
                return self.send_data(b'Not found', 'text/plain', 404)
            origin = self.headers.get('Origin')
            try:
                parsed = urlsplit(origin) if origin else None
                valid_origin = not parsed or (parsed.scheme in {'http', 'https'} and
                    parsed.netloc == self.headers.get('Host') and not parsed.path and
                    not parsed.query and not parsed.fragment and not parsed.username)
            except ValueError:
                valid_origin = False
            if not valid_origin or self.headers.get('Sec-Fetch-Site', '') not in {'', 'same-origin', 'none'}:
                return self.send_data(b'Forbidden origin', 'text/plain', 403)
            try:
                length = int(self.headers.get('Content-Length', '-1'))
            except ValueError:
                length = -1
            if (self.headers.get('Transfer-Encoding') or not 0 < length <= 1024 or
                    self.headers.get('Content-Type', '').split(';')[0] != 'application/x-www-form-urlencoded'):
                return self.send_data(b'Invalid form', 'text/plain', 400)
            self.connection.settimeout(5)
            try:
                body = self.rfile.read(length)
                values = parse_qs(body.decode('ascii'), keep_blank_values=True)
            except (OSError, UnicodeError, ValueError):
                return self.send_data(b'Invalid form', 'text/plain', 400)
            expected_fields = {'csrf','confirm'} if delete_match else {'csrf'}
            if (len(body) != length or set(values) != expected_fields or len(values['csrf']) != 1 or
                    not hmac.compare_digest(values['csrf'][0].encode('utf-8'), csrf_token.encode())):
                return self.send_data(b'Invalid CSRF token', 'text/plain', 403)
            if delete_match and values.get('confirm') != ['delete']:
                return self.send_data(b'Explicit delete confirmation required','text/plain',400)
            try:
                if delete_match:
                    return self.delete_post(int(delete_match[1]))
                if failed_match or retry_all:
                    with readonly_db(config) as db:
                        items = failure_items(db,config)
                    if failed_match:
                        items = [item for item in items if item['kind']=='post' and item['id']==int(failed_match[1])]
                    if not items:
                        return self.send_data(b'No pending failures', 'text/plain',409)
                    manual.start(items=items)
                elif repair_match or legacy_match:
                    post_match = repair_match or legacy_match
                    archive_id = int(post_match[1])
                    with readonly_db(config) as db:
                        row = db.execute('SELECT * FROM archives WHERE id=? AND forum_key=?', (archive_id,config.forum_key)).fetchone()
                        manifest = stored_manifest(db,archive_id) if row else None
                        dead = unavailable_thread(db,config.forum_key,row['tid']) if row else False
                        deleted = archive_deleted(db,archive_id) if row else False
                    if deleted:
                        return self.send_data('此存档已删除。'.encode(),'text/plain; charset=utf-8',410)
                    if not row or not (config.output_dir/row['filename']).is_file():
                        return self.send_data(b'Archive not found', 'text/plain',404)
                    if dead:
                        return self.send_data('原帖已失效，不再重试。'.encode(),'text/plain; charset=utf-8',410)
                    if legacy_match:
                        if manifest is not None:
                            return self.send_data(b'Image manifest already exists', 'text/plain',409)
                        manual.start(legacy_id=archive_id)
                    else:
                        if not manifest or not manifest['failures']:
                            return self.send_data(b'No recorded failed images', 'text/plain',409)
                        manual.start(archive_id)
                else:
                    manual.start()
            except ArchiveError:
                return self.send_data('已有检查任务正在运行，请返回列表查看。'.encode(), 'text/plain; charset=utf-8', 409)
            except (OSError, RuntimeError, sqlite3.Error):
                LOG.exception('manual_crawl_start_failed')
                return self.send_data(b'Unable to start crawl', 'text/plain', 503)
            return self.send_data(b'', 'text/plain', 303, {'Location': prefix+'/post/'+(repair_match or legacy_match)[1] if repair_match or legacy_match else prefix+'/'})

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            try:
                parts = urlsplit(self.path)
            except ValueError:
                return self.send_data(b'Invalid request path', 'text/plain', 400)
            if prefix and parts.path == prefix:
                location = prefix + '/' + ('?' + parts.query if parts.query else '')
                self.send_data(b'', 'text/plain', 308, {'Location': location})
                return
            if not self.authenticated():
                return
            try:
                self.route()
            except (ArchiveError, sqlite3.Error, OSError, ValueError) as error:
                LOG.warning('web_read_failed type=%s', type(error).__name__)
                self.send_data('本地存档暂不可用，请检查历史及备份。'.encode(), 'text/plain; charset=utf-8', 503)

        def route(self):
            parts = urlsplit(self.path)
            path = parts.path
            if prefix and path.startswith(prefix + '/'):
                path = path[len(prefix):]
            if path == '/icon.svg':
                return self.send_data(ICON, 'image/svg+xml')
            if path == '/manifest.webmanifest':
                return self.send_data(json.dumps({'name':'帖子存档','short_name':'存档','lang':'zh-CN',
                    'start_url':prefix+'/','scope':prefix+'/','display':'standalone','background_color':'#f7f8f5','theme_color':'#39634d',
                    'icons':[{'src':prefix+'/icon.svg','sizes':'any','type':'image/svg+xml','purpose':'any'}]}, ensure_ascii=False).encode(), 'application/manifest+json')
            if path == '/sw.js':
                namespace = 'discuz-shell-' + hashlib.sha256(prefix.encode()).hexdigest()[:12] + '-'
                script = SW.decode().replace("discuz-shell-v1", namespace+'v1').replace("startsWith('discuz-shell-')", "startsWith('"+namespace+"')")
                for resource in ('/offline', '/icon.svg'):
                    script = script.replace("'"+resource+"'", "'"+prefix+resource+"'")
                return self.send_data(script.encode(), 'text/javascript; charset=utf-8', extra={'Service-Worker-Allowed':prefix+'/'})
            if path == '/app.js':
                script = "if('serviceWorker' in navigator)navigator.serviceWorker.register("+json.dumps(prefix+'/sw.js')+",{scope:"+json.dumps(prefix+'/')+"}).catch(()=>{});"
                script += "const status=document.getElementById('crawl-status');if(status){const button=document.getElementById('crawl-button');let busy=button.disabled;setInterval(async()=>{try{const r=await fetch("+json.dumps(prefix+'/api/crawl/state')+",{cache:'no-store'});if(!r.ok)return;const s=await r.json();status.textContent=s.message;button.disabled=s.running;if(busy&&!s.running){location.reload();}busy=s.running;}catch{}},3000);}"
                script += "const dialog=document.getElementById('failures-dialog');document.getElementById('show-failures')?.addEventListener('click',()=>dialog.showModal());const disk=document.getElementById('disk-usage');if(disk){const refreshDisk=async()=>{try{const r=await fetch("+json.dumps(prefix+'/api/disk')+",{cache:'no-store'});if(!r.ok)return;const d=await r.json();if(d)disk.textContent='存档及状态磁盘占用：'+(d.bytes/1048576).toFixed(2)+' MiB'+(d.errors?'（统计不完整）':'');}catch{}};refreshDisk();setInterval(refreshDisk,60000);}"
                return self.send_data(script.encode(), 'text/javascript')
            if path == '/offline':
                return self.send_data(shell('离线阅读', '<h1>当前处于离线状态</h1><p>请打开已下载的 HTML 存档继续阅读。</p>'))
            if path == '/api/crawl/state':
                return self.send_data(json.dumps(crawl_status(config), ensure_ascii=False).encode(), 'application/json')
            if path == '/api/failures':
                with readonly_db(config) as db:
                    items = failure_items(db,config)
                return self.send_data(json.dumps(items,ensure_ascii=False).encode(),'application/json')
            if path == '/api/disk':
                return self.send_data(json.dumps(disks.snapshot()).encode(),'application/json')
            if path == '/api/debug/state':
                with cache_lock:
                    if time.monotonic()-cached_state[0] > 5:
                        with readonly_db(config) as db:
                            latest = db.execute("SELECT value FROM meta WHERE key='last_run'").fetchone()
                            cached_state[:] = [time.monotonic(), dict(version=VERSION,
                                archives=db.execute('SELECT count(*) FROM archives').fetchone()[0],
                                rejected=rejected_count(db),
                                pending=db.execute('SELECT count(*) FROM pending').fetchone()[0],
                                last_run=json.loads(latest[0]) if latest else None,
                                failure_posts=len(failure_items(db,config)),
                                unavailable=db.execute('SELECT count(*) FROM unavailable_threads').fetchone()[0] if db.execute('PRAGMA user_version').fetchone()[0]>=6 else 0,
                                deleted=db.execute('SELECT count(*) FROM deleted_archives').fetchone()[0] if db.execute('PRAGMA user_version').fetchone()[0]>=7 else 0,
                                pending_deletions=db.execute('SELECT count(*) FROM deleted_archives WHERE pending=1').fetchone()[0] if db.execute('PRAGMA user_version').fetchone()[0]>=7 else 0)]
                    result = json.dumps(dict(cached_state[1], current_run=read_progress(config),disk=disks.snapshot())).encode()
                return self.send_data(result, 'application/json')
            if path == '/':
                try:
                    page, size, sort = listing_options(parts.query)
                except ValueError:
                    return self.send_data(b'Invalid listing options', 'text/plain', 400)
                try:
                    with readonly_db(config) as db:
                        count, rows = listing_rows(db, page, size, sort)
                        failures = failure_items(db,config)
                except ArchiveError:
                    if (config.db_path.exists() or (config.output_dir / '.discuz-archive.json').exists()
                            or any(config.output_dir.glob('*.html'))):
                        raise
                    count, rows, failures = 0, [], []
                content = render_listing(prefix, count, rows, page, size, sort)
                state = crawl_status(config)
                controls = ('<section><form method="post" action="'+prefix+'/api/crawl">'
                    '<input type="hidden" name="csrf" value="'+csrf_token+'">'
                    '<button id="crawl-button" type="submit"'+(' disabled' if state['running'] else '')+
                    '>立即检查</button></form><p id="crawl-status" class="muted" role="status">'+
                    html.escape(state['message'])+'</p></section>')
                usage = disks.snapshot()
                label = ('%.2f MiB' % (usage['bytes']/1024**2))+('（统计不完整）' if usage['errors'] else '') if usage else '正在统计…'
                controls += '<p class="muted" id="disk-usage">存档及状态磁盘占用：'+label+'</p>'
                controls += render_failure_dialog(prefix,failures,csrf_token,state['running'])
                content = content.replace('<form class="toolbar"', controls+'<form class="toolbar"', 1)
                return self.send_data(shell('帖子存档', content, web=True, base_path=prefix))
            match = re.fullmatch(r'/post/(\d+)(/delete)?',path)
            if match:
                archive_id = int(match[1])
                with readonly_db(config) as db:
                    row = db.execute('SELECT * FROM archives WHERE id=?',(archive_id,)).fetchone()
                    manifest = stored_manifest(db,archive_id) if row else None
                    dead = unavailable_thread(db,row['forum_key'],row['tid']) if row else False
                    deleted = archive_deleted(db,archive_id) if row else False
                if deleted:
                    return self.send_data('此存档已删除，抓取历史保留，不会自动重新下载。'.encode(),'text/plain; charset=utf-8',410)
                if row:
                    if match[2]:
                        try:
                            with open_archive_file(config,row) as src:
                                info = os.fstat(src.fileno())
                        except FileNotFoundError:
                            info = None
                        text = ('<p><a href="'+prefix+'/post/'+str(archive_id)+'">取消</a></p><h1>删除本地存档</h1>'
                                '<p><strong>'+html.escape(row['title'])+'</strong></p>'+post_usage(info)+
                                '<p>删除本地 HTML 后不可撤销。抓取历史保留，不会自动重新下载。</p>'+
                                ('<p class="muted">文件已移出本地；确认后仅从列表隐藏。</p>' if info is None else '')+
                                '<form method="post" action="'+prefix+'/api/post/'+str(archive_id)+'/delete">'
                                '<input type="hidden" name="csrf" value="'+csrf_token+'">'
                                '<input type="hidden" name="confirm" value="delete">'
                                '<button class="danger-button" type="submit">确认删除</button></form>')
                        return self.send_data(shell('删除本地存档',text,web=True,base_path=prefix))
                    try:
                        src = open_archive_file(config,row)
                    except FileNotFoundError:
                        return self.send_data('此存档已移出本地目录。'.encode(),'text/plain; charset=utf-8',404)
                    with src:
                        options = parse_qs(parts.query)
                        if options.get('download') != ['1'] and options.get('raw') != ['1']:
                            state = crawl_status(config)
                            content = render_post_controls(config,prefix,row,manifest,dead,csrf_token,state,os.fstat(src.fileno()))
                            return self.send_inline(src,row['title'],content,archive_id)
                        disposition = 'attachment' if options.get('download') == ['1'] else 'inline'
                        first = src.read(65536) if disposition == 'inline' else b''
                        shown = re.sub(rb'(<div class="meta">)(.*?)(</div>)',
                            lambda m: m[1]+m[2].replace('发短消息'.encode(),b'')+m[3],first,count=1,flags=re.S)
                        self.send_response(200)
                        self.send_header('Content-Type','text/html; charset=utf-8')
                        self.send_header('Content-Length',str(os.fstat(src.fileno()).st_size-len(first)+len(shown)))
                        self.send_header('Content-Disposition',disposition+"; filename*=UTF-8''"+quote(row['filename']))
                        self.send_header('Content-Security-Policy',CSP+'; sandbox')
                        self.send_header('Cache-Control','no-store')
                        self.send_header('Referrer-Policy','no-referrer')
                        self.send_header('X-Content-Type-Options','nosniff')
                        self.send_header('X-Frame-Options','DENY')
                        self.end_headers()
                        if self.command != 'HEAD':
                            self.wfile.write(shown)
                            shutil.copyfileobj(src,self.wfile,length=128*1024)
                    return
            self.send_data(b'Not found', 'text/plain', 404)

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True
        if ':' in config.web_host:
            address_family = socket.AF_INET6

    return Server((config.web_host, config.web_port), Handler)


def serve(config: Config):
    server = make_web_server(config)
    LOG.info('reader_started port=%d', server.server_port)
    print(f'Reader: http://{config.web_host}:{server.server_port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path('config.toml'))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--serve', action='store_true', help='Serve local archives and authenticated controls')
    mode.add_argument('--check', action='store_true', help='Verify local files and history without network requests')
    mode.add_argument('--install', action='store_true', help='Install daily systemd timer and optional reader')
    mode.add_argument('--uninstall', action='store_true', help='Remove owned systemd units; preserve all archives/history')
    parser.add_argument('--dry-run', action='store_true', help='Print planned systemd changes without applying them')
    parser.add_argument('--version', action='version', version=VERSION)
    args = parser.parse_args(argv)
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLog())
    LOG.handlers[:] = [handler]
    LOG.setLevel(logging.INFO)
    try:
        if args.dry_run and not (args.install or args.uninstall):
            parser.error('--dry-run requires --install or --uninstall')
        if args.uninstall:
            # Removal deliberately works even when the original config is missing or broken.
            install_service(None, args.config, uninstall=True, dry_run=args.dry_run)
            return 0
        config = Config.from_file(args.config)
        LOG.setLevel(config.log_level)
        if args.install:
            install_service(config, args.config, dry_run=args.dry_run)
        elif args.serve:
            serve(config)
        elif args.check:
            return 0 if check_local(config) else 1
        else:
            return 1 if crawl(config)['failed'] else 0
        return 0
    except (ArchiveError, RuntimeError, OSError, ValueError, sqlite3.Error, tomllib.TOMLDecodeError) as error:
        LOG.error('operation_failed reason=%s', str(error))
        return 1
    except KeyboardInterrupt:
        LOG.warning('interrupted; committed archives remain immutable')
        return 130


# systemd integration is embedded below; no external runtime modules are needed.

# Standard-library-only systemd integration, intended to be embedded in discuz_archive.py.
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import sys
import tempfile

UNIT_MARKER = '# Managed by discuz-archive'
UNIT_DIRECTORY = Path('/etc/systemd/system')
UNIT_NAMES = ('discuz-archive.service', 'discuz-archive.timer', 'discuz-archive-web.service')


def unit_quote(value: str) -> str:
    """Quote one systemd word; ExecStart also disables environment expansion."""
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError('systemd values must not contain control characters')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def unit_path(value: str) -> str:
    """Encode a single path directive; outer quotes are literal here."""
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError('systemd paths must not contain control characters')
    return value.replace('\\', '\\x5c').replace(' ', '\\x20').replace('"', '\\x22').replace('%', '%%')


def build_units(config_path: Path, script_path: Path, python_path: str,
                run_user: str, calendar: str, web_enabled: bool) -> dict[str, str]:
    """Generate unit files without making any system changes."""
    if not re.fullmatch(r'[a-z_][a-z0-9_-]*[$]?', run_user) or run_user == 'root':
        raise ValueError('service user must be an ordinary, non-root system username')
    if not calendar.strip() or any(ord(c) < 32 or ord(c) == 127 for c in calendar):
        raise ValueError('schedule must be one nonempty systemd calendar expression')
    if '%' in calendar or '\\' in calendar:
        raise ValueError('schedule may not contain unit substitutions or continuations')
    config_path = config_path.resolve()
    script_path = script_path.resolve()
    if not Path(python_path).is_absolute():
        raise ValueError('service Python interpreter must be an absolute path')
    command = ':' + ' '.join(unit_quote(str(x)) for x in
                             (python_path, script_path, '--config', config_path))
    common = (f'User={run_user}\n'
              f'WorkingDirectory={unit_path(str(config_path.parent))}\n'
              'UMask=0077\n'
              'NoNewPrivileges=true\n'
              'PrivateTmp=true\n'
              'ProtectSystem=full\n'
              'ProtectKernelTunables=true\n'
              'ProtectKernelModules=true\n'
              'ProtectControlGroups=true\n'
              'RestrictSUIDSGID=true\n'
              'Environment=PYTHONDONTWRITEBYTECODE=1\n'
              'StandardOutput=journal\n'
              'StandardError=journal\n'
              'TimeoutStopSec=45s\n')
    files = {
        'discuz-archive.service': (
            f'{UNIT_MARKER}\n[Unit]\nDescription=Discuz first-copy archive crawler\n'
            'Wants=network-online.target\nAfter=network-online.target\n\n'
            '[Service]\nType=oneshot\n' + common + f'ExecStart={command}\n'
            'TimeoutStartSec=infinity\n'),
        'discuz-archive.timer': (
            f'{UNIT_MARKER}\n[Unit]\nDescription=Daily Discuz archive crawl\n\n'
            f'[Timer]\nOnCalendar={calendar}\nPersistent=true\n'
            'Unit=discuz-archive.service\n\n[Install]\nWantedBy=timers.target\n'),
    }
    if web_enabled:
        files['discuz-archive-web.service'] = (
            f'{UNIT_MARKER}\n[Unit]\nDescription=Discuz local archive reader\n'
            'After=network.target\n\n[Service]\nType=exec\n' + common +
            f'ExecStart={command} "--serve"\nRestart=on-failure\nRestartSec=5s\n\n'
            '[Install]\nWantedBy=multi-user.target\n')
    return files


def _managed_units(directory: Path = UNIT_DIRECTORY) -> dict[str, Path]:
    """Refuse collisions before changing even one of the installed units."""
    found = {}
    for name in UNIT_NAMES:
        path = directory / name
        if path.is_symlink():
            raise RuntimeError(f'Refusing to change a symlinked unit: {name}')
        if path.exists():
            if not path.is_file() or path.read_text(encoding='utf-8').splitlines()[:1] != [UNIT_MARKER]:
                raise RuntimeError(f'Refusing to change a unit not owned by this tool: {name}')
            found[name] = path
    return found


def _systemctl(*args: str, required: bool = True) -> subprocess.CompletedProcess:
    executable = shutil.which('systemctl')
    if not executable:
        raise RuntimeError('systemctl is required for installation or uninstallation')
    result = subprocess.run([executable, *args], capture_output=True, text=True, timeout=90)
    if required and result.returncode:
        # Avoid forwarding arbitrary daemon output that could include configured URLs.
        raise RuntimeError(f'systemctl {args[0]} failed (exit {result.returncode}); inspect the system journal')
    return result


def _service_account() -> str:
    candidate = os.environ.get('SUDO_USER', '')
    if not candidate or candidate == 'root':
        candidate = 'discuz-archive'
    if not re.fullmatch(r'[a-z_][a-z0-9_-]*[$]?', candidate):
        raise RuntimeError('Invalid SUDO_USER; use an ordinary non-root service account')
    return candidate


def service_access_code() -> str:
    """Read-only probe run as the actual service account; argv keeps n,d,paths."""
    return r'''
import json
import os
from pathlib import Path
import sys

n, d = int(sys.argv[1]), int(sys.argv[2])
paths = sys.argv[3:]
readable, directories, files = paths[:n], paths[n:n+d], paths[n+d:]
failures = []
seen = set()

def issue(operation, path, target):
    record = (operation, str(path), str(target))
    if record not in seen:
        seen.add(record)
        if len(failures) < 64:
            failures.append(dict(operation=operation, path=str(path), target=str(target)))

def parents_clear(path):
    for parent in reversed(path.parents):
        if not os.path.isdir(parent):
            issue('missing', parent, path)
            return False
        if not os.access(parent, os.X_OK):
            issue('traverse', parent, path)
            return False
    return True

def check(raw, operation, mode, directory=False):
    path = Path(os.path.abspath(raw))
    if not parents_clear(path):
        return
    if not os.path.exists(path):
        issue('missing', path, path)
        return
    if directory and not os.path.isdir(path):
        issue('directory', path, path)
        return
    if not directory and not os.path.isfile(path):
        issue('file', path, path)
        return
    if not os.access(path, mode):
        issue(operation, path, path)

for path in readable:
    check(path, 'read', os.R_OK)
for path in directories:
    check(path, 'traverse', os.X_OK, directory=True)
    check(path, 'write', os.W_OK, directory=True)
for path in files:
    check(path, 'write', os.W_OK)
if len(readable) >= 3:
    check(readable[2], 'execute', os.X_OK)
if readable:
    check(str(Path(os.path.abspath(readable[0])).parent), 'traverse', os.X_OK, directory=True)
print(json.dumps(dict(uid=os.geteuid(), failures=failures, total_failures=len(seen)), ensure_ascii=True))
sys.exit(3 if seen else 0)
'''


def format_service_access_error(user: str, stdout, python_path: str) -> str:
    """Format only trusted schema fields; never echo launcher output or secrets."""
    def safe(value):
        return ''.join(character if ord(character) >= 32 and ord(character) != 127 else '?'
                       for character in str(value))[:4096]

    try:
        report = json.loads(stdout)
        failures = report.get('failures') if isinstance(report, dict) else None
    except (TypeError, ValueError, UnicodeError):
        failures = None
    prefix = f"Service account '{safe(user)}' failed access checks."
    if not isinstance(failures, list) or not failures:
        return (prefix + f" Python interpreter '{safe(python_path)}' could not start as this account; "
                'check its execute permission, traversable parent directories and runtime dependencies. '
                'Use namei -l on the interpreter and installation paths; do not run the service as root.')
    labels = {'read': 'cannot read file', 'execute': 'cannot execute interpreter',
              'traverse': 'cannot traverse directory', 'write': 'cannot write',
              'missing': 'path missing or inaccessible', 'file': 'expected a regular file',
              'directory': 'expected a directory'}
    lines = []
    for entry in failures:
        if not isinstance(entry, dict) or entry.get('operation') not in labels:
            continue
        path, target = entry.get('path'), entry.get('target')
        if not isinstance(path, str) or not isinstance(target, str):
            continue
        line = f"{labels[entry['operation']]}: {safe(path)}"
        if path != target:
            line += f" (required for {safe(target)})"
        if line not in lines:
            lines.append(line)
        if len(lines) == 8:
            break
    if not lines:
        return prefix + ' Permission probe returned no usable diagnostics; inspect interpreter execution and parent-directory traversal.'
    return (prefix + '\n- ' + '\n- '.join(lines) +
            '\nGrant only the required access to this account or move the installation to an accessible persistent directory. '
            'Existing data owned by another ordinary user must be explicitly migrated by the administrator.')


def _ensure_service_access(config, config_path: Path, script_path: Path,
                           python_path: str, user: str) -> None:
    try:
        account = pwd.getpwnam(user)
    except KeyError:
        if user != 'discuz-archive':
            raise RuntimeError('The requested service user does not exist') from None
        useradd = shutil.which('useradd')
        if not useradd:
            raise RuntimeError('useradd is required to create the service account')
        subprocess.run([useradd, '--system', '--user-group', '--no-create-home',
                        '--home-dir', '/nonexistent', '--shell', '/usr/sbin/nologin', user],
                       check=True, capture_output=True, timeout=30)
        account = pwd.getpwnam(user)
    if account.pw_uid == 0:
        raise RuntimeError('Archive services must not run as root')
    writable = [Path(config.output_dir).resolve(), Path(config.db_path).resolve().parent]
    for path in writable:
        protected = (Path('/usr'), Path('/etc'), Path('/boot'), Path('/efi'))
        if any(path == base or base in path.parents for base in protected):
            raise RuntimeError('Data directories must be outside systemd read-only system paths')
        if path in (Path('/'), Path('/var'), config_path.parent):
            raise RuntimeError('Use dedicated output and state subdirectories before installing')
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.stat().st_uid == 0:
            # Change only the two dedicated data directories, never the checkout tree.
            os.chown(path, account.pw_uid, account.pw_gid, follow_symlinks=False)
    database = Path(config.db_path).resolve()
    state_files = [Path(str(database) + suffix) for suffix in ('', '-wal', '-shm', '.lock')]
    state_files.append(database.parent / 'progress.json')
    output_dir = Path(config.output_dir).resolve()
    output_files = [output_dir / '.discuz-archive.json',
                    *output_dir.glob('*.html'), *output_dir.glob('.pending-*.tmp')]
    for file in [*state_files, *output_files]:
        if file.is_symlink():
            raise RuntimeError('Service data must not contain symlinked archive or state files')
        if file.exists() and file.is_file() and file.stat().st_uid == 0:
            # Only known direct files are migrated; never traverse or take over other users' files.
            os.chown(file, account.pw_uid, account.pw_gid, follow_symlinks=False)
    readable = [config_path, script_path, Path(python_path)]
    for field in ('cookie_file', 'web_token_file'):
        secret = getattr(config, field, None)
        if secret:
            readable.append(Path(secret).resolve())
    readable += [p for p in output_files if p.exists()]
    writable_files = [p for p in state_files if p.exists()]
    writable_files += [p for p in output_files if p.name.startswith('.pending-') and p.exists()]
    paths = [*readable, *writable, *writable_files]
    for path in paths:
        if any(path == prefix or prefix in path.parents for prefix in (Path('/tmp'), Path('/var/tmp'))):
            raise RuntimeError('Install from persistent storage such as /opt; PrivateTmp hides /tmp')
    runuser = shutil.which('runuser')
    if not runuser:
        raise RuntimeError('runuser is required to verify service account permissions')
    check_code = service_access_code()
    LOG.info('service_access_check user=%s', user)
    result = subprocess.run([runuser, '-u', user, '--', python_path, '-c', check_code,
                             str(len(readable)), str(len(writable)), *(str(p) for p in paths)],
                            capture_output=True, timeout=30, cwd='/')
    if result.returncode:
        try:
            report = json.loads(result.stdout)
        except (ValueError, TypeError, UnicodeError):
            report = None
        output = result.stdout
        if not isinstance(report, dict) and python_path != '/usr/bin/python3' and Path('/usr/bin/python3').is_file():
            fallback = subprocess.run([runuser, '-u', user, '--', '/usr/bin/python3', '-c', check_code,
                                       str(len(readable)), str(len(writable)), *(str(p) for p in paths)],
                                      capture_output=True, timeout=30, cwd='/')
            # A successful fallback checks metadata; it cannot prove the configured
            # interpreter can start, so preserve the original installation failure.
            output = fallback.stdout
        raise RuntimeError(format_service_access_error(user, output, python_path))


def _write_unit(path: Path, content: str) -> None:
    fd, temporary = tempfile.mkstemp(prefix='.discuz-unit-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def install_service(config, config_path: Path, *, uninstall: bool = False,
                    dry_run: bool = False) -> None:
    """Install/remove only owned units; all archive/config/database files survive."""
    config_path = config_path.resolve()
    if uninstall and dry_run:
        print('Would stop and remove owned units: ' + ', '.join(UNIT_NAMES))
        return
    user = _service_account()
    script_path = Path(__file__).resolve()
    python_path = str(Path(sys.executable).resolve())
    units = None if uninstall else build_units(config_path, script_path, python_path, user,
                                               config.schedule, config.web_enabled)
    if dry_run:
        for name, content in units.items():
            print(f'### {name}\n{content}')
        return
    if sys.platform != 'linux' or not Path('/run/systemd/system').is_dir():
        raise RuntimeError('Installation requires Linux booted with systemd (Debian/Ubuntu)')
    if os.geteuid() != 0:
        raise RuntimeError('Installing/removing system units requires sudo or root; ordinary crawling does not')
    existing = _managed_units(UNIT_DIRECTORY)
    if uninstall:
        if not existing:
            print('No managed service units are installed; archive data was preserved.')
            return
        for name in ('discuz-archive.timer', 'discuz-archive-web.service'):
            if name in existing:
                _systemctl('disable', '--now', name)
        if 'discuz-archive.service' in existing:
            _systemctl('stop', 'discuz-archive.service')
        if 'discuz-archive.timer' in existing:
            _systemctl('clean', '--what=state', 'discuz-archive.timer', required=False)
        for path in existing.values():
            path.unlink()
        _systemctl('daemon-reload')
        _systemctl('reset-failed', *(name for name in existing), required=False)
        print('Managed service units removed; config, archive files and history were preserved.')
        return
    _ensure_service_access(config, config_path, script_path, python_path, user)
    analyze = shutil.which('systemd-analyze')
    if analyze:
        result = subprocess.run([analyze, 'calendar', config.schedule], capture_output=True, timeout=15)
        if result.returncode:
            raise RuntimeError('Invalid systemd schedule; check schedule with systemd-analyze calendar')
        with tempfile.TemporaryDirectory(prefix='discuz-unit-check-') as temporary:
            check_paths = []
            for name, content in units.items():
                path = Path(temporary) / name
                path.write_text(content, encoding='utf-8')
                check_paths.append(str(path))
            result = subprocess.run([analyze, 'verify', *check_paths],
                                    capture_output=True, timeout=30)
            if result.returncode:
                detail = result.stderr or result.stdout or f'exit={result.returncode}'
                if isinstance(detail, bytes):
                    detail = detail.decode('utf-8', errors='replace')
                raise RuntimeError('Generated systemd unit validation failed; no unit files were changed: ' + detail[:4000])
    # Stop old work before replacing units; reinstalling never races a running crawl.
    for name in ('discuz-archive.timer', 'discuz-archive-web.service'):
        if name in existing:
            _systemctl('stop', name)
    if 'discuz-archive.service' in existing:
        _systemctl('stop', 'discuz-archive.service')
    if 'discuz-archive-web.service' in existing and not config.web_enabled:
        _systemctl('disable', 'discuz-archive-web.service')
        existing['discuz-archive-web.service'].unlink()
    for name, content in units.items():
        _write_unit(UNIT_DIRECTORY / name, content)
    _systemctl('daemon-reload')
    _systemctl('enable', '--now', 'discuz-archive.timer')
    # restart applies a changed calendar to an already enabled timer as well.
    _systemctl('restart', 'discuz-archive.timer')
    if config.web_enabled:
        _systemctl('enable', '--now', 'discuz-archive-web.service')
    print(f'Installed daily archive timer and optional reader as {user}.')


if __name__ == "__main__":
    raise SystemExit(main())
