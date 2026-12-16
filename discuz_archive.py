#!/usr/bin/env python3
"""Discuz first-copy archiver and local reader. Python 3.11+, standard library only."""
from __future__ import annotations

import argparse
import base64
import codecs
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone, timedelta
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

VERSION = '2.0.5'
PURGE_DAYS = (0, 30, 90, 180)
LOG = logging.getLogger('discuz-archive')
TRACE = secrets.token_hex(6)
VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}


class ArchiveError(RuntimeError):
    pass


class CrawlCancelled(Exception):
    """User-requested cooperative cancellation of an in-progress site task."""


def cancel_path(config: Config) -> Path:
    return config.db_path.parent / 'cancel.flag'


def cancel_requested(config: Config) -> bool:
    return cancel_path(config).exists()


def request_cancel(config: Config) -> None:
    target = cancel_path(config)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(fd)


def clear_cancel(config: Config) -> None:
    cancel_path(config).unlink(missing_ok=True)


def check_cancel(config: Config) -> None:
    if cancel_requested(config):
        raise CrawlCancelled('已手动中断抓取')


def _sleep_cancelable(config: Config, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while True:
        check_cancel(config)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.2, remaining))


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
                           'level': record.levelname, 'trace': TRACE, 'worker': record.threadName,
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
    managed: bool = False
    secure_cookie: bool = False
    cookie_header: str = ''
    disk_limit_bytes: int = 0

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

        managed = 'forum' not in data
        key = str(forum.get('key', 'managed' if managed else '')).strip()
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', key):
            raise ArchiveError('forum.key must be a stable 1–80 character identifier')
        minimum = archive.get('min_images', 0)
        if type(minimum) is not int or minimum < 0:
            raise ArchiveError('archive.min_images must be a nonnegative integer')
        config = cls(
            forum_key=key, url=http_url(str(forum.get('url', 'https://unused.invalid/' if managed else ''))),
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
            log_level=str(data.get('logging', {}).get('level', 'INFO')).upper(),
            managed=managed, secure_cookie=bool(web.get('secure_cookie', web.get('host','127.0.0.1') not in {'127.0.0.1','localhost','::1'})))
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
            check_cancel(self.config)
            kind = 'robots' if urlsplit(url).path.endswith('/robots.txt') else self.request_kind
            interval = self.config.image_interval if kind == 'image' else self.config.interval
            with self.rate_lock:
                wait = interval - (time.monotonic() - self.last_request)
                if wait > 0:
                    _sleep_cancelable(self.config, wait)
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
                request = Request(url, headers=headers)
                if self.config.cookie_header and urlsplit(url)[:2] == urlsplit(self.config.url)[:2]:
                    request.add_unredirected_header('Cookie', self.config.cookie_header)
                with opener.open(request, timeout=self.config.timeout) as response:
                    if response.headers.get('Content-Encoding', 'identity').lower() not in ('identity', ''):
                        raise ArchiveError('Unexpected compressed response')
                    chunks, total = [], 0
                    while True:
                        check_cancel(self.config)
                        chunk = response.read(min(65536, limit + 1 - total))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                        if total > limit:
                            raise ArchiveError('Response exceeds configured size limit')
                    body = b''.join(chunks)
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
                _sleep_cancelable(self.config, max(2 ** attempt, int(retry_after) if retry_after.isdecimal() else 0))
            except (URLError, TimeoutError, OSError, HTTPException):
                LOG.debug('http_network_error kind=%s attempt=%d', kind, attempt+1)
                if attempt == self.config.retries:
                    raise ArchiveError('Network request failed or timed out') from None
                _sleep_cancelable(self.config, 2 ** attempt)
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
        if cancel_requested(self.client.config):
            return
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
STYLE += '.post-body{min-width:0;overflow-wrap:anywhere}.post-body img{display:block;max-width:100%;height:auto;margin:20px auto}.post-actions~form button,.post-info-body form button{font:inherit;font-size:13px;padding:6px 12px;background:#39634d;color:#fff;border:0;border-radius:6px;cursor:pointer}.post-actions~form button:disabled,.post-info-body form button:disabled{opacity:.5}.post-actions{display:flex;gap:18px;flex-wrap:wrap;align-items:center;font-size:14px;margin-bottom:10px}.post-body table{max-width:100%;display:block;overflow-x:auto}.post-body.text-hidden :not(img):empty{display:none}.danger{color:#a73535}.danger-button{background:#a73535;color:#fff;padding:10px 16px;border:0;border-radius:6px;cursor:pointer}dialog{border:0;border-radius:12px;max-width:90vw;width:850px;max-height:80vh;overflow:auto;padding:24px;color:#26362c}dialog::backdrop{background:#0006}dialog form{margin:8px 0}dialog .archive-list td{white-space:normal}'
STYLE += '''
.post-top{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:14px;font-size:14px}
.post-fab{position:fixed;right:20px;bottom:20px;z-index:15;display:flex;flex-direction:column;align-items:stretch;gap:8px;padding:8px;border-radius:12px;background:rgba(255,255,255,.92);backdrop-filter:blur(8px);border:1px solid var(--line);box-shadow:0 8px 28px rgba(0,0,0,.14)}
.back-link{text-decoration:none;color:var(--muted)}.back-link:hover{color:#39634d}
.fav-all-btn,.danger-link{font:inherit;font-size:13px;padding:7px 13px;border-radius:8px;border:1px solid var(--line);background:#fff;cursor:pointer;color:var(--ink);white-space:nowrap}
.fav-all-btn:hover{background:#f4f7f5;border-color:#c6d5cc}.fav-all-btn.is-all{color:#9a6b00;border-color:#ead38a;background:#fffbf0}
.danger-link{color:#a73535;border-color:#ebd4d4}.danger-link:hover{background:#fdf4f4}
.danger-link.is-armed{background:#a73535;border-color:#a73535;color:#fff}.danger-link.is-armed:hover{background:#8f2b2b}
.fav-all-btn:disabled,.danger-link:disabled{opacity:.5;cursor:default}
.post-body{padding-bottom:76px}
@media(max-width:650px){.post-fab{right:12px;bottom:12px;padding:6px;gap:6px}}
@media print{.post-fab,.post-toast{display:none!important}}
.post-info,.post-text-fold{margin:0 0 18px;border:1px solid var(--line);border-radius:8px;background:#fafbfa;font-size:13px}
.post-info summary,.post-text-fold summary{padding:9px 14px;color:var(--muted);user-select:none;list-style:none;display:flex;align-items:center;gap:8px}
.post-info summary::-webkit-details-marker,.post-text-fold summary::-webkit-details-marker{display:none}
.post-info summary::before,.post-text-fold summary::before{content:"▸";font-size:11px;transition:transform .15s}
.post-info[open] summary::before,.post-text-fold[open] summary::before{transform:rotate(90deg)}
.post-info-body,.post-text-body{padding:10px 14px 14px;border-top:1px solid var(--line)}
.post-text-body{font-size:15px;line-height:1.85;background:#fff;border-radius:0 0 8px 8px}
.post-text-body :empty{display:none}
.post-body.text-folded{display:flex;flex-direction:column}
.post-body.text-folded>.post-text-fold{order:-1}
.post-info-body p{margin:0 0 8px}.post-info-body p:last-child{margin-bottom:0}
.img-fav-wrap{position:relative;display:block;width:fit-content;max-width:100%;margin:20px auto}
.img-fav-wrap img{display:block;max-width:100%;height:auto;margin:0}
.img-fav-btn{position:absolute;top:10px;right:10px;width:36px;height:36px;border-radius:50%;border:0;background:rgba(24,34,29,.68);color:#fff;font-size:18px;line-height:1;cursor:pointer;display:grid;place-items:center;opacity:0;transition:opacity .15s,transform .15s,background .15s;backdrop-filter:blur(4px);padding:0}
.img-fav-wrap:hover .img-fav-btn,.img-fav-wrap:focus-within .img-fav-btn,.img-fav-btn.is-fav{opacity:1}
.img-fav-btn.is-fav{color:#f6c445;background:rgba(24,34,29,.84)}
.img-fav-btn:hover{transform:scale(1.08)}
@media(hover:none){.img-fav-btn{opacity:.88}}
.post-toast{position:fixed;bottom:78px;left:50%;transform:translateX(-50%);background:#233e33;color:#fff;border-radius:10px;padding:10px 18px;font-size:14px;display:flex;align-items:center;gap:14px;box-shadow:0 8px 28px rgba(0,0,0,.22);z-index:20;max-width:calc(100vw - 32px)}
.post-toast[hidden]{display:none!important}
'''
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


def author_from_html(data):
    class Parser(HTMLParser):
        meta_author = None
        in_meta = False
        meta_parts = None

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'meta' and attrs.get('name') == 'discuz-author':
                value = (attrs.get('content') or '').strip()
                if value:
                    self.meta_author = value
            elif tag == 'div' and self.meta_parts is None and 'meta' in (attrs.get('class') or '').split():
                self.in_meta = True
                self.meta_parts = []

        def handle_endtag(self, tag):
            if tag == 'div' and self.in_meta:
                self.in_meta = False

        def handle_data(self, text):
            if self.in_meta and self.meta_parts is not None:
                self.meta_parts.append(text)

    parser = Parser()
    parser.feed(data[:65536].decode('utf-8', errors='ignore'))
    if parser.meta_author:
        return parser.meta_author[:120]
    if parser.meta_parts:
        raw = ''.join(parser.meta_parts).replace('发短消息', '').strip()
        for part in raw.split('·'):
            cand = part.strip()
            if not cand:
                continue
            if cand.startswith('发表于') or re.fullmatch(r'\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:[\sT]+\d{1,2}:\d{2}(?::\d{2})?)?', cand):
                return ''
            return cand[:120]
    return ''


def shell(title: str, content: str, *, web=False, base_path='', published_at=None, author=None, defer_script=True):
    extras = (f'<link rel="manifest" href="{base_path}/manifest.webmanifest"><link rel="icon" href="{base_path}/icon.svg">'
              '<meta name="theme-color" content="#39634d">'
              +(f'<script src="{base_path}/app.js" defer></script>' if defer_script else '')) if web else ''
    if published_at:
        extras += '<meta name="discuz-published-at" content="' + html.escape(published_at, quote=True) + '">'
    if author:
        extras += '<meta name="discuz-author" content="' + html.escape(str(author).strip()[:120], quote=True) + '">'
    policy = (CSP.replace("img-src data:", "img-src 'self' data:").replace("form-action 'none'", "form-action 'self'") if web else CSP) + ("; script-src 'self'; worker-src 'self'; manifest-src 'self'; connect-src 'self'; frame-src 'none'" if web else '')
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
                   metadata + '</div>' + content + '</article>' + about, published_at=absolute, author=author)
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
        return self.record_rejection(tid, error.available, error.required, error.reason)

    def record_rejection(self, tid, available, required, reason):
        if self.terminal(tid):
            return False
        with self.db:
            self.clear_failure(tid)
            cursor = self.db.execute('INSERT INTO rejected VALUES(?,?,?,?,?,?)',
                                    (self.config.forum_key, tid, available, required,
                                     reason, datetime.now(timezone.utc).isoformat(timespec='seconds')))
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

    def delete_archive(self, archive_id, *, expected=None):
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
        if expected is not None and (info is None or file_identity(info) != file_identity(expected)):
            raise ArchiveError('Archive changed during quota cleanup')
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
        self.enforce_disk_limit()

    def enforce_disk_limit(self):
        limit = self.config.disk_limit_bytes
        if not limit:
            return
        files, errors = archive_allocations(self.db, self.config)
        total = sum(allocated_bytes(info) for _, info in files)
        before = total
        removed = 0
        for row, info in files:
            if total <= limit:
                break
            try:
                expected = effective_archive(self.db, row)
                with open_archive_file(self.config, row) as file:
                    if (file_identity(os.fstat(file.fileno())) != file_identity(info)
                            or hashlib.file_digest(file, 'sha256').hexdigest() != expected['sha256']):
                        raise ArchiveError('Archive contents changed')
                if self.delete_archive(row['id'], expected=info):
                    total -= allocated_bytes(info)
                    removed += 1
            except (ArchiveError, OSError) as error:
                errors += 1
                LOG.warning('quota_delete_failed site=%s archive_id=%d type=%s',
                            self.config.forum_key, row['id'], type(error).__name__)
        if removed or errors or total > limit:
            LOG.log(logging.WARNING if errors or total > limit else logging.INFO,
                    'quota_cleanup site=%s before=%d remaining=%d limit=%d removed=%d released=%d errors=%d',
                    self.config.forum_key, before, total, limit, removed, before-total, errors)

    def save(self, tid: str, title: str, data: bytes):
        if self.terminal(tid):
            return False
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
            if self.config.disk_limit_bytes and allocated_bytes(Path(tmp).stat()) > self.config.disk_limit_bytes:
                Path(tmp).unlink()
                # The existing rejection schema requires required > available.
                # These counters are placeholders for this non-image reason.
                self.record_rejection(tid, 0, 1, 'archive_exceeds_disk_limit')
                LOG.info('quota_post_skipped site=%s tid=%s bytes=%d limit=%d',
                         self.config.forum_key, tid, len(data), self.config.disk_limit_bytes)
                return False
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
        self.enforce_disk_limit()
        return True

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
            if self.config.disk_limit_bytes and allocated_bytes(Path(name).stat()) > self.config.disk_limit_bytes:
                raise ArchiveError('Repaired archive exceeds site disk limit')
            job = dict(archive_id=row['id'],tmp_name=Path(name).name,old_sha256=old['sha256'],
                       sha256=hashlib.sha256(data).hexdigest(),size=len(data),manifest=json.dumps(manifest))
            with self.db:
                self.db.execute('INSERT INTO image_jobs VALUES(:archive_id,:tmp_name,:old_sha256,:sha256,:size,:manifest)',job)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise
        self.finish_images(job)
        self.enforce_disk_limit()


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
                check_cancel(config)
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
                            check_cancel(config)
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
                                if store.save(tid, title, data):
                                    stats['archived'] += 1
                                    LOG.info('archived tid=%s bytes=%d', tid, len(data))
                                else:
                                    stats['rejected'] += 1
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
            exc_type = sys.exc_info()[0]
            if exc_type is CrawlCancelled:
                progress.update(status='cancelled', phase='cancelled', stats=stats)
            else:
                failed = exc_type is not None
                progress.update(status='failed' if failed else 'finished',
                                phase='failed' if failed else 'finished', stats=stats)
            clear_cancel(config)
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
                            if store.save(row['tid'],title,data):
                                aggregate['archived'] += 1
                            else:
                                aggregate['rejected'] += 1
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


def allocated_bytes(info):
    return info.st_blocks * 512 if hasattr(info, 'st_blocks') else info.st_size


def file_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def archive_allocations(db, config):
    """Measure only catalogued local files, ordered by retention priority."""
    rows = db.execute(
        'SELECT a.* FROM archives a LEFT JOIN archive_dates d '
        'ON d.forum_key=a.forum_key AND d.tid=a.tid '
        'LEFT JOIN deleted_archives x ON x.archive_id=a.id '
        'WHERE a.forum_key=? AND (x.archive_id IS NULL OR x.pending=1) '
        'ORDER BY COALESCE(d.published_at, a.archived_at), a.id',
        (config.forum_key,),
    )
    files = []
    errors = 0
    for row in rows:
        filename = row['filename']
        if not filename or Path(filename).name != filename or filename in {'.', '..'}:
            errors += 1
            continue
        try:
            info = (config.output_dir / filename).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            errors += 1
            continue
        if stat.S_ISREG(info.st_mode):
            files.append((row, info))
        else:
            errors += 1
    return files, errors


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


FAVORITE_EXT = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/gif': 'gif', 'image/webp': 'webp', 'image/avif': 'avif'}
DATA_IMG_RE = re.compile(r'^data:(image/(?:png|jpe?g|gif|webp|avif));base64,([A-Za-z0-9+/=\s]+)$', re.I)
FAVORITE_SCHEMA = '''
CREATE TABLE IF NOT EXISTS favorite_images(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 sha256 TEXT NOT NULL UNIQUE,
 mime TEXT NOT NULL,
 ext TEXT NOT NULL,
 size INTEGER NOT NULL,
 site_id INTEGER NOT NULL DEFAULT 0,
 site_name TEXT NOT NULL DEFAULT '',
 archive_id INTEGER NOT NULL DEFAULT 0,
 post_title TEXT NOT NULL DEFAULT '',
 image_index INTEGER NOT NULL DEFAULT 0,
 favorited_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS fav_time ON favorite_images(favorited_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS fav_source ON favorite_images(site_id, archive_id);
'''


def decode_data_image(source: str):
    match = DATA_IMG_RE.fullmatch(source)
    if not match:
        return None
    mime = match[1].lower()
    if mime == 'image/jpg':
        mime = 'image/jpeg'
    try:
        raw = base64.b64decode(match[2], validate=False)
    except ValueError:
        return None
    if not raw:
        return None
    try:
        mime = image_type(raw)
    except ArchiveError:
        pass
    ext = FAVORITE_EXT.get(mime)
    if not ext:
        return None
    return mime, ext, raw, hashlib.sha256(raw).hexdigest()


class _ArchiveImageExtractor(HTMLParser):
    """Stream-extract valid embedded images with indices matching InlineArchiveParser."""
    def __init__(self, target_index=None):
        super().__init__(convert_charrefs=True)
        self.target_index = target_index
        self.blocked = []
        self.title_removed = False
        self.index = 0
        self.images = []
        self.done = False

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if self.blocked:
            if tag not in VOID:
                self.blocked.append(tag)
            return
        if tag in InlineArchiveParser.blocked_tags:
            if tag not in VOID:
                self.blocked = [tag]
            return
        if tag == 'h1' and not self.title_removed:
            self.title_removed = True
            self.blocked = ['h1']
            return
        if tag == 'img':
            source = dict(attrs).get('src') or ''
            decoded = decode_data_image(source)
            if decoded is None:
                return
            idx = self.index
            self.index += 1
            if self.target_index is None or idx == self.target_index:
                mime, ext, raw, sha = decoded
                self.images.append((idx, mime, ext, raw, sha))
                if self.target_index is not None:
                    self.done = True

    def handle_endtag(self, tag):
        if self.blocked and tag in self.blocked:
            self.blocked = self.blocked[:len(self.blocked)-1-self.blocked[::-1].index(tag)]

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)


def extract_archive_images(src, target_index=None, max_pending=64*1024*1024):
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    parser = _ArchiveImageExtractor(target_index=target_index)
    while not parser.done and (chunk := src.read(128*1024)):
        parser.feed(decoder.decode(chunk))
        if len(parser.rawdata) > max_pending:
            raise ArchiveError('Archive HTML tag exceeds reader buffer limit')
    if not parser.done:
        parser.feed(decoder.decode(b'', final=True))
    parser.close()
    return parser.images


class FavoriteStore:
    """Persist favorited images independently so site disk-limit cleanup never deletes them."""
    def __init__(self, db_path: Path, storage_dir: Path):
        self.db_path = Path(db_path)
        self.storage_dir = Path(storage_dir)
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.storage_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._db() as db:
            db.executescript(FAVORITE_SCHEMA)
        if self.db_path.exists():
            os.chmod(self.db_path, 0o600)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA busy_timeout=10000')
            db.execute('PRAGMA synchronous=FULL')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def file_path(self, sha256: str, ext: str) -> Path:
        if not re.fullmatch(r'[0-9a-f]{64}', sha256) or ext not in FAVORITE_EXT.values():
            raise ArchiveError('Invalid favorite image identity')
        return self.storage_dir / (sha256 + '.' + ext)

    def hashes(self) -> set[str]:
        with self._db() as db:
            return {row[0] for row in db.execute('SELECT sha256 FROM favorite_images')}

    def has(self, sha256: str) -> bool:
        if not isinstance(sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', sha256):
            return False
        with self._db() as db:
            return db.execute('SELECT 1 FROM favorite_images WHERE sha256=?', (sha256,)).fetchone() is not None

    def count(self) -> int:
        with self._db() as db:
            return int(db.execute('SELECT count(*) FROM favorite_images').fetchone()[0])

    def add(self, raw: bytes, mime: str, ext: str, *, sha256: str | None = None,
            site_id: int = 0, site_name: str = '', archive_id: int = 0,
            post_title: str = '', image_index: int = 0):
        digest = sha256 or hashlib.sha256(raw).hexdigest()
        target = self.file_path(digest, ext)
        with self._lock:
            self.storage_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not target.exists():
                fd, tmp = tempfile.mkstemp(prefix='.fav-', dir=self.storage_dir)
                try:
                    with os.fdopen(fd, 'wb') as out:
                        out.write(raw)
                        out.flush()
                        os.fsync(out.fileno())
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, target)
                    fsync_dir(self.storage_dir)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            now = datetime.now(timezone.utc).isoformat(timespec='seconds')
            with self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                existing = db.execute('SELECT id FROM favorite_images WHERE sha256=?', (digest,)).fetchone()
                if existing:
                    return int(existing['id']), False, digest
                cursor = db.execute(
                    'INSERT INTO favorite_images(sha256,mime,ext,size,site_id,site_name,archive_id,post_title,image_index,favorited_at) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (digest, mime, ext, len(raw), int(site_id), str(site_name)[:120],
                     int(archive_id), str(post_title)[:300], int(image_index), now))
                return int(cursor.lastrowid), True, digest

    def _unlink_safe(self, sha256: str, ext: str):
        try:
            target = self.file_path(sha256, ext)
            info = target.lstat()
            if stat.S_ISREG(info.st_mode):
                target.unlink()
                fsync_dir(self.storage_dir)
        except (FileNotFoundError, ArchiveError, OSError):
            pass

    def remove_by_hash(self, sha256: str) -> bool:
        if not isinstance(sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', sha256):
            return False
        with self._lock:
            with self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT id,sha256,ext FROM favorite_images WHERE sha256=?', (sha256,)).fetchone()
                if not row:
                    return False
                db.execute('DELETE FROM favorite_images WHERE id=?', (row['id'],))
            self._unlink_safe(row['sha256'], row['ext'])
            return True

    def remove_by_id(self, fav_id: int) -> bool:
        if type(fav_id) is not int or fav_id < 1:
            return False
        with self._lock:
            with self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT id,sha256,ext FROM favorite_images WHERE id=?', (fav_id,)).fetchone()
                if not row:
                    return False
                db.execute('DELETE FROM favorite_images WHERE id=?', (fav_id,))
            self._unlink_safe(row['sha256'], row['ext'])
            return True

    def get(self, fav_id: int):
        if type(fav_id) is not int or fav_id < 1:
            return None
        with self._db() as db:
            row = db.execute('SELECT * FROM favorite_images WHERE id=?', (fav_id,)).fetchone()
            return dict(row) if row else None

    def list_items(self, page: int = 1, size: int = 60):
        offset = (page - 1) * size
        with self._db() as db:
            total = int(db.execute('SELECT count(*) FROM favorite_images').fetchone()[0])
            rows = [dict(r) for r in db.execute(
                'SELECT * FROM favorite_images ORDER BY favorited_at DESC, id DESC LIMIT ? OFFSET ?',
                (size, offset))]
        return total, rows

    def open_image(self, fav_id: int):
        row = self.get(fav_id)
        if not row:
            return None
        target = self.file_path(row['sha256'], row['ext'])
        try:
            fd = os.open(target, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ArchiveError('Favorite image is not a regular file')
        return row, os.fdopen(fd, 'rb')


class InlineArchiveParser(HTMLParser):
    """Render untrusted archive HTML inside the trusted reader without active content."""
    allowed = {'article','section','div','p','span','br','hr','wbr','h1','h2','h3','h4','h5','h6',
               'strong','b','em','i','u','s','del','ins','sub','sup','small','pre','code','kbd',
               'blockquote','q','ul','ol','li','dl','dt','dd','table','thead','tbody','tfoot','tr',
               'th','td','caption','a','img','figure','figcaption','details','summary','footer','time'}
    blocked_tags = {'head','title','script','style','iframe','object','embed','svg','math','form',
                    'button','input','textarea','select','template','noscript','audio','video','canvas'}

    def __init__(self, emit, hide_text=False, favorited_hashes=None, fold_text=False):
        super().__init__(convert_charrefs=True)
        self.emit = emit
        self.hide_text = hide_text
        self.favorited_hashes = favorited_hashes
        self.fold_text = fold_text and not hide_text
        self.folded = []
        self.folded_bytes = 0
        self.has_folded_text = False
        self.image_index = 0
        self.blocked = []
        self.stack = []
        self.title_removed = False
        self.meta_depth = 0
        self.meta_tail = ''

    def _emit_content(self, text):
        if not self.fold_text:
            self.emit(text)
        elif self.folded_bytes < 2*1024*1024:
            self.folded.append(text)
            self.folded_bytes += len(text)

    def flush_meta(self):
        if self.meta_tail:
            if self.fold_text and self.meta_tail.strip():
                self.has_folded_text = True
            self._emit_content(html.escape(self.meta_tail,quote=False))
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
        img_fav = None
        if tag == 'img':
            source = values.get('src','')
            if not re.fullmatch(r'data:image/(?:png|jpe?g|gif|webp|avif);base64,[A-Za-z0-9+/=\s]+',source,re.I):
                return
            output.update(src=source,alt=values.get('alt',''),loading='lazy')
            if self.favorited_hashes is not None:
                decoded = decode_data_image(source)
                if decoded is not None:
                    idx = self.image_index
                    self.image_index += 1
                    sha = decoded[3]
                    output['data-img-idx'] = str(idx)
                    output['data-img-hash'] = sha
                    img_fav = (idx, sha, sha in self.favorited_hashes)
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
        if img_fav is not None:
            idx, sha, is_fav = img_fav
            label = '取消收藏' if is_fav else '收藏图片'
            self.emit('<span class="img-fav-wrap"><img'+attributes+'>'
                      '<button type="button" class="img-fav-btn'+(' is-fav' if is_fav else '')+'"'
                      ' data-img-idx="'+str(idx)+'" data-img-hash="'+sha+'"'
                      ' aria-label="'+label+'" title="'+label+'" aria-pressed="'+('true' if is_fav else 'false')+'">'
                      +('★' if is_fav else '☆')+'</button></span>')
        elif tag == 'img':
            self.emit('<'+output_tag+attributes+'>')
        else:
            self._emit_content('<'+output_tag+attributes+'>')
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
                self._emit_content('</'+output_tag+'>')
                self.meta_depth -= int(is_meta)

    def handle_startendtag(self,tag,attrs):
        self.handle_starttag(tag,attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_data(self,data):
        if not self.blocked and not self.hide_text:
            if self.meta_depth:
                data = (self.meta_tail+data).replace('发短消息','')
                self.meta_tail = data[-3:]
                data = data[:-3]
            if self.fold_text and data.strip():
                self.has_folded_text = True
            self._emit_content(html.escape(data,quote=False))

    def close(self):
        super().close()
        self.flush_meta()
        while self.stack:
            _,tag,_ = self.stack.pop()
            self._emit_content('</'+tag+'>')
        if self.fold_text and self.has_folded_text:
            self.emit('<details class="post-text-fold"><summary>原帖文字</summary>'
                      '<div class="post-text-body">'+''.join(self.folded)+'</div></details>')


def stream_archive(src, emit, max_pending=64*1024*1024, hide_text=False, favorited_hashes=None, fold_text=False):
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    parser = InlineArchiveParser(emit, hide_text, favorited_hashes=favorited_hashes, fold_text=fold_text)
    while chunk := src.read(128*1024):
        parser.feed(decoder.decode(chunk))
        if len(parser.rawdata)>max_pending:
            raise ArchiveError('Archive HTML tag exceeds reader buffer limit')
    parser.feed(decoder.decode(b'',final=True))
    parser.close()


def post_usage(info):
    allocated = allocated_bytes(info) if info else 0
    size = info.st_size if info else 0
    return '<p class="muted" id="post-usage">此帖磁盘占用：'+format_bytes(allocated)+' · 文件大小：'+format_bytes(size)+'</p>'


def render_post_controls(config,prefix,row,manifest,dead,csrf,state,info,*,hide_text=False,author=''):
    url = prefix+'/post/'+str(row['id'])
    api_post = prefix+'/api/post/'+str(row['id'])
    source = original_post_url(config,row,manifest)
    top = '<div class="post-top"><a class="back-link" href="'+prefix+'/">← 返回列表</a></div><h1>'+html.escape(row['title'])+'</h1>'
    fab = ('<div class="post-fab" role="toolbar" aria-label="帖子快捷操作">'
           '<button type="button" id="fav-all-btn" class="fav-all-btn" data-url="'+api_post+'/favorites/all"'
           ' data-toggle-url="'+api_post+'/favorites/toggle" data-csrf="'+csrf+'">收藏全部</button>'
           '<button type="button" id="quick-delete-btn" class="danger-link" data-delete-url="'+api_post+'/delete"'
           ' data-back-url="'+prefix+'/" data-csrf="'+csrf+'" data-fallback="'+url+'/delete">删除</button></div>')
    details = ('<div class="post-actions"><a rel="noreferrer" target="_blank" href="'+html.escape(source,quote=True)+'">原帖</a>'
               '<a href="'+url+'?download=1">下载单文件存档</a><a class="danger" href="'+url+'/delete">删除本地存档</a></div>'
               +('<p class="muted" id="post-author">原帖作者：'+html.escape(author)+'</p>' if author else '')+post_usage(info))
    def retry_form(route,label):
        return ('<form method="post" action="'+api_post+route+'">'
                '<input type="hidden" name="csrf" value="'+csrf+'">'
                '<button id="crawl-button" type="submit"'+(' disabled' if state['running'] else '')+'>'+label+'</button></form>')
    summary_badge = ''
    if dead:
        details += '<p>原帖已失效，不再重试。已有存档继续保留。</p>'
    elif manifest is None:
        details += '<p>此旧存档尚未建立图片清单。</p>'+retry_form('/rescan-images','重扫原帖并补图')
        details += '<p class="muted">首次会下载候选图片比对；保留原正文和已有图片，新增图片追加到末尾。</p>'
    else:
        failed = len(manifest['failures'])
        if failed:
            summary_badge = ' · '+str(failed)+' 张缺图'
        if manifest.get('legacy'):
            details += '<p>重扫候选图片 '+str(failed)+'/'+str(manifest['total'])+' 尚未完成</p>'
        else:
            details += '<p>原帖 '+str(failed)+'/'+str(manifest['total'])+' 张图片下载失败</p>'
        if failed:
            details += retry_form('/retry-images','重试失败图片')+'<p class="muted">仅补齐首次存档失败图片，保留原正文。</p>'
        else:
            details += '<button id="crawl-button" hidden'+(' disabled' if state['running'] else '')+'>检查中</button>'
    if not dead:
        details += '<p id="crawl-status" class="muted" role="status">'+html.escape(state['message'])+'</p>'
    if hide_text:
        details += '<p class="muted" id="text-hidden-note">正文文字已隐藏，仅显示图片。可在首页「设置 → 阅读」中切换。</p>'
    toast = '<div id="post-toast" class="post-toast" role="status" hidden></div>'
    return top+'<details class="post-info"><summary>帖子信息与工具'+summary_badge+'</summary><div class="post-info-body">'+details+'</div></details>'+fab+toast


def make_web_server(config: Config, *, handler_only=False, session_csrf=None, shared_disks=None, shared_manual=None, hide_text=False, shared_favorites=None, site_id=0, site_name=''):
    prefix = normalize_base_path(config.web_base_path)
    token = ''
    if config.web_token_file:
        token = config.web_token_file.read_text('utf-8').strip()
        if len(token) < 24:
            raise ArchiveError('Web token must contain at least 24 characters')
    if config.web_host not in {'127.0.0.1', 'localhost', '::1'} and not token:
        raise ArchiveError('Remote Web binding requires web.token_file; use a local HTTPS reverse proxy')
    csrf_token = session_csrf or secrets.token_urlsafe(32)
    manual = shared_manual or ManualCrawl(config)
    disks = shared_disks or DiskStats(config)
    fav_holder = [shared_favorites]
    def get_favorites(create=True):
        if fav_holder[0] is not None:
            return fav_holder[0]
        fav_db = config.db_path.parent / 'favorites.sqlite3'
        if not create and not fav_db.is_file():
            return None
        fav_holder[0] = FavoriteStore(fav_db, config.db_path.parent / 'favorites')
        return fav_holder[0]
    cache_lock = threading.Lock()
    cached_state = [0.0, {}]

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, fmt, *args):
            LOG.debug('web status=%s', str(args[1]) if len(args) > 1 else 'request')

        def send_headers(self,status=200,mime='text/html; charset=utf-8',length=None,extra=None):
            headers = {'Content-Type':mime,'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
                       'Referrer-Policy':'same-origin','X-Frame-Options':'DENY',
                       'Content-Security-Policy':CSP.replace("img-src data:", "img-src 'self' data:").replace("style-src 'unsafe-inline'", "style-src 'self' 'unsafe-inline'").replace("form-action 'none'", "form-action 'self'")+"; script-src 'self'; worker-src 'self'; manifest-src 'self'; connect-src 'self'; frame-src 'none'"}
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
            fold_text = not hide_text
            body_class = 'post-body text-hidden' if hide_text else 'post-body text-folded'
            early_script = '<script src="'+html.escape(prefix+'/app.js',quote=True)+'"></script>'
            page = shell(title,controls+early_script+'<section class="'+body_class+'"><!--reader-content--></section>',web=True,base_path=prefix,defer_script=False)
            before,after = page.rsplit(marker,1)
            fav = get_favorites(create=False)
            favorited = fav.hashes() if fav is not None else set()
            self.close_connection = True
            self.send_headers(extra={'Connection':'close','X-Archive-View':'inline'})
            if self.command == 'HEAD':
                return
            started = time.monotonic()
            try:
                self.wfile.write(before)
                stream_archive(src,lambda text:self.wfile.write(text.encode('utf-8')),
                               max_pending=config.max_image_bytes*4//3+2*1024*1024,hide_text=hide_text,
                               favorited_hashes=favorited,fold_text=fold_text)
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
            fav_toggle_match = re.fullmatch(re.escape(prefix)+r'/api/post/(\d+)/favorites/toggle',self.path)
            fav_all_match = re.fullmatch(re.escape(prefix)+r'/api/post/(\d+)/favorites/all',self.path)
            fav_delete_match = self.path == prefix+'/api/favorites/delete'
            failed_match = re.fullmatch(re.escape(prefix)+r'/api/failures/post/(\d+)/retry',self.path)
            retry_all = self.path == prefix+'/api/failures/retry-all'
            if (self.path != prefix+'/api/crawl' and not repair_match and not failed_match and not retry_all
                    and not legacy_match and not delete_match and not fav_toggle_match and not fav_all_match and not fav_delete_match):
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
            keys = set(values)
            if fav_toggle_match:
                valid_fields = 'csrf' in keys and 'index' in keys and keys <= {'csrf','index','hash'}
            elif fav_delete_match:
                valid_fields = keys == {'csrf','id'}
            elif delete_match:
                valid_fields = keys == {'csrf','confirm'}
            else:
                valid_fields = keys == {'csrf'}
            if (len(body) != length or not valid_fields or len(values['csrf']) != 1 or
                    not hmac.compare_digest(values['csrf'][0].encode('utf-8'), csrf_token.encode())):
                return self.send_data(b'Invalid CSRF token', 'text/plain', 403)
            if delete_match and values.get('confirm') != ['delete']:
                return self.send_data(b'Explicit delete confirmation required','text/plain',400)
            try:
                if fav_delete_match:
                    try:
                        fav_id = int(values['id'][0])
                    except ValueError:
                        return self.send_data(json.dumps({'error':'无效的收藏 ID'},ensure_ascii=False).encode(),'application/json; charset=utf-8',400)
                    fav = get_favorites(create=True)
                    removed = fav.remove_by_id(fav_id)
                    return self.send_data(json.dumps({'ok':True,'removed':removed,'count':fav.count()},ensure_ascii=False).encode(),'application/json; charset=utf-8',200)
                if fav_toggle_match or fav_all_match:
                    archive_id = int((fav_toggle_match or fav_all_match)[1])
                    with readonly_db(config) as db:
                        row = db.execute('SELECT * FROM archives WHERE id=?',(archive_id,)).fetchone()
                        deleted = archive_deleted(db,archive_id) if row else False
                    if deleted:
                        return self.send_data(json.dumps({'error':'此存档已删除'},ensure_ascii=False).encode(),'application/json; charset=utf-8',410)
                    if not row:
                        return self.send_data(json.dumps({'error':'存档不存在'},ensure_ascii=False).encode(),'application/json; charset=utf-8',404)
                    fav = get_favorites(create=True)
                    max_pending = config.max_image_bytes*4//3+2*1024*1024
                    if fav_toggle_match:
                        try:
                            img_idx = int(values['index'][0])
                            if img_idx < 0:
                                raise ValueError()
                        except ValueError:
                            return self.send_data(json.dumps({'error':'无效的图片索引'},ensure_ascii=False).encode(),'application/json; charset=utf-8',400)
                        req_hash = values.get('hash',[''])[0].strip().lower()
                        if req_hash and fav.has(req_hash):
                            fav.remove_by_hash(req_hash)
                            return self.send_data(json.dumps({'ok':True,'favorited':False,'sha256':req_hash,'count':fav.count()},ensure_ascii=False).encode(),'application/json; charset=utf-8',200)
                        try:
                            with open_archive_file(config, row) as src:
                                found = extract_archive_images(src, target_index=img_idx, max_pending=max_pending)
                        except FileNotFoundError:
                            return self.send_data(json.dumps({'error':'本地存档文件不存在'},ensure_ascii=False).encode(),'application/json; charset=utf-8',404)
                        if not found:
                            return self.send_data(json.dumps({'error':'未找到对应图片'},ensure_ascii=False).encode(),'application/json; charset=utf-8',404)
                        idx, mime, ext, raw_bytes, sha = found[0]
                        if fav.has(sha):
                            fav.remove_by_hash(sha)
                            return self.send_data(json.dumps({'ok':True,'favorited':False,'sha256':sha,'count':fav.count()},ensure_ascii=False).encode(),'application/json; charset=utf-8',200)
                        fav_id, _, sha = fav.add(raw_bytes, mime, ext, sha256=sha, site_id=site_id, site_name=site_name, archive_id=archive_id, post_title=row['title'], image_index=idx)
                        disks.refresh()
                        return self.send_data(json.dumps({'ok':True,'favorited':True,'sha256':sha,'id':fav_id,'count':fav.count()},ensure_ascii=False).encode(),'application/json; charset=utf-8',200)
                    try:
                        with open_archive_file(config, row) as src:
                            images = extract_archive_images(src, max_pending=max_pending)
                    except FileNotFoundError:
                        return self.send_data(json.dumps({'error':'本地存档文件不存在'},ensure_ascii=False).encode(),'application/json; charset=utf-8',404)
                    added = 0
                    hashes = []
                    for idx, mime, ext, raw_bytes, sha in images:
                        _, is_new, digest = fav.add(raw_bytes, mime, ext, sha256=sha, site_id=site_id, site_name=site_name, archive_id=archive_id, post_title=row['title'], image_index=idx)
                        if is_new:
                            added += 1
                        hashes.append(digest)
                    if added:
                        disks.refresh()
                    return self.send_data(json.dumps({'ok':True,'added':added,'total_in_post':len(images),'hashes':hashes,'count':fav.count()},ensure_ascii=False).encode(),'application/json; charset=utf-8',200)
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
                script += "const status=document.getElementById('crawl-status');if(status){const button=document.getElementById('crawl-button');let busy=Boolean(button&&button.disabled);setInterval(async()=>{try{const r=await fetch("+json.dumps(prefix+'/api/crawl/state')+",{cache:'no-store'});if(!r.ok)return;const s=await r.json();status.textContent=s.message;if(button)button.disabled=s.running;if(busy&&!s.running){location.reload();}busy=s.running;}catch{}},3000);}"
                script += "const dialog=document.getElementById('failures-dialog');document.getElementById('show-failures')?.addEventListener('click',()=>dialog.showModal());const disk=document.getElementById('disk-usage');if(disk){const refreshDisk=async()=>{try{const r=await fetch("+json.dumps(prefix+'/api/disk')+",{cache:'no-store'});if(!r.ok)return;const d=await r.json();if(d)disk.textContent='存档及状态磁盘占用：'+(d.bytes/1048576).toFixed(2)+' MiB'+(d.errors?'（统计不完整）':'');}catch{}};refreshDisk();setInterval(refreshDisk,60000);}"
                script += (
                    "(()=>{"
                    "if(window.__daPostInit)return;window.__daPostInit=1;"
                    "const toast=document.getElementById('post-toast');let toastTimer;"
                    "function notify(t){if(!toast)return;toast.textContent=t;toast.hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>toast.hidden=true,3000);}"
                    "const delBtn=document.getElementById('quick-delete-btn');"
                    "if(delBtn){"
                    "let armed=false,armTimer=null;"
                    "const disarm=()=>{armed=false;clearTimeout(armTimer);delBtn.classList.remove('is-armed');delBtn.textContent='删除';};"
                    "delBtn.addEventListener('click',async()=>{if(delBtn.disabled)return;if(!armed){armed=true;delBtn.classList.add('is-armed');delBtn.textContent='确认删除';armTimer=setTimeout(disarm,4000);return;}clearTimeout(armTimer);armed=false;delBtn.disabled=true;delBtn.textContent='删除中…';try{window.stop();}catch{}try{const r=await fetch(delBtn.dataset.deleteUrl,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:new URLSearchParams({csrf:delBtn.dataset.csrf,confirm:'delete'}).toString()});if(r.ok||r.status===410){location.assign(delBtn.dataset.backUrl);return;}const t=await r.text();throw new Error(t||('删除失败（'+r.status+'）'));}catch(e){delBtn.disabled=false;disarm();notify(e.message||'删除失败');}});"
                    "delBtn.addEventListener('blur',()=>{if(armed)disarm();});"
                    "}"
                    "const favAll=document.getElementById('fav-all-btn');"
                    "function syncFavAll(finalCheck=false){if(!favAll)return;const btns=Array.from(document.querySelectorAll('.img-fav-btn'));if(!btns.length){if(finalCheck)favAll.hidden=true;return;}favAll.hidden=false;const all=btns.every(b=>b.classList.contains('is-fav'));favAll.classList.toggle('is-all',all);favAll.textContent='收藏全部';}"
                    "function markHash(hash,on){document.querySelectorAll('.img-fav-btn').forEach(b=>{if(b.dataset.imgHash===hash){b.classList.toggle('is-fav',on);b.textContent=on?'★':'☆';b.setAttribute('aria-pressed',on?'true':'false');const l=on?'取消收藏':'收藏图片';b.setAttribute('aria-label',l);b.title=l;}});syncFavAll();}"
                    "if(favAll){"
                    "if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',()=>syncFavAll(true),{once:true});else syncFavAll(true);"
                    "document.addEventListener('click',async e=>{const btn=e.target.closest?.('.img-fav-btn');if(!btn||btn.disabled)return;btn.disabled=true;try{const r=await fetch(favAll.dataset.toggleUrl,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/x-www-form-urlencoded','Accept':'application/json'},body:new URLSearchParams({csrf:favAll.dataset.csrf,index:btn.dataset.imgIdx,hash:btn.dataset.imgHash||''}).toString()});const d=await r.json().catch(()=>({}));if(!r.ok)throw new Error(d.error||'操作失败');markHash(d.sha256||btn.dataset.imgHash,Boolean(d.favorited));notify(d.favorited?'已收藏图片':'已取消收藏');}catch(err){notify(err.message||'收藏失败');}finally{btn.disabled=false;}});"
                    "favAll.addEventListener('click',async()=>{if(favAll.disabled)return;favAll.disabled=true;try{const r=await fetch(favAll.dataset.url,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/x-www-form-urlencoded','Accept':'application/json'},body:new URLSearchParams({csrf:favAll.dataset.csrf}).toString()});const d=await r.json().catch(()=>({}));if(!r.ok)throw new Error(d.error||'收藏失败');(d.hashes||[]).forEach(h=>markHash(h,true));notify(d.added?('已收藏本帖全部 '+d.total_in_post+' 张图片'):'本帖图片均已收藏');}catch(err){notify(err.message||'收藏失败');}finally{favAll.disabled=false;}});"
                    "}"
                    "})();"
                )
                return self.send_data(script.encode(), 'text/javascript')
            if path == '/offline':
                return self.send_data(shell('离线阅读', '<h1>当前处于离线状态</h1><p>请打开已下载的 HTML 存档继续阅读。</p>'))
            if path == '/api/crawl/state':
                return self.send_data(json.dumps(crawl_status(config), ensure_ascii=False).encode(), 'application/json')
            if path == '/api/failures':
                with readonly_db(config) as db:
                    items = failure_items(db,config)
                return self.send_data(json.dumps(items,ensure_ascii=False).encode(),'application/json')
            if path == '/api/favorites':
                fav = get_favorites(create=False)
                if fav is None:
                    return self.send_data(json.dumps({'count':0,'items':[]}).encode(),'application/json; charset=utf-8')
                q = parse_qs(parts.query)
                try:
                    page = max(1, int(q.get('page',['1'])[0]))
                    size = int(q.get('size',['60'])[0])
                    if size not in {20, 40, 60, 100}:
                        raise ValueError()
                except ValueError:
                    return self.send_data(b'Invalid pagination','text/plain',400)
                total, rows = fav.list_items(page, size)
                items = [dict(r, image_url=prefix+'/api/favorites/'+str(r['id'])+'/image',
                              post_url=(prefix+'/post/'+str(r['archive_id'])) if r['archive_id'] else '') for r in rows]
                return self.send_data(json.dumps({'count':total,'items':items},ensure_ascii=False).encode(),'application/json; charset=utf-8')
            fav_img_match = re.fullmatch(r'/api/favorites/(\d+)/image', path)
            if fav_img_match:
                fav = get_favorites(create=False)
                opened = fav.open_image(int(fav_img_match[1])) if fav is not None else None
                if not opened:
                    return self.send_data(b'Not found','text/plain',404)
                fav_row, img_src = opened
                with img_src:
                    length = os.fstat(img_src.fileno()).st_size
                    self.send_headers(200, fav_row['mime'], length, {'Cache-Control':'private, max-age=86400'})
                    if self.command != 'HEAD':
                        shutil.copyfileobj(img_src, self.wfile, length=128*1024)
                return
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
                            head_sample = src.read(16384)
                            src.seek(0)
                            author = author_from_html(head_sample)
                            state = crawl_status(config)
                            content = render_post_controls(config,prefix,row,manifest,dead,csrf_token,state,os.fstat(src.fileno()),hide_text=hide_text,author=author)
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

    if handler_only:
        return Handler
    return Server((config.web_host, config.web_port), Handler)


def serve(config: Config):
    server = make_hub_server(config) if config.managed else make_web_server(config)
    LOG.info('reader_started port=%d', server.server_port)
    print(f'Reader: http://{config.web_host}:{server.server_port}', flush=True)
    if config.managed and not server.hub.initialized():
        print('Initialization token file: '+str(server.hub.token_path)+' (private; enter it in the Web initialization form)',flush=True)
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
    mode.add_argument('--scheduler', action='store_true', help='Run independent site schedules')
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
        elif args.scheduler:
            if not config.managed:
                raise ArchiveError('Scheduler requires managed configuration without [forum]')
            run_scheduler(config)
        elif args.check:
            if config.managed:
                hub = Hub(config)
                try:
                    return 0 if all(check_local(hub.site_config(s)) for s in hub.sites(include_removed=True) if hub.site_config(s).db_path.exists()) else 1
                finally: hub.close()
            return 0 if check_local(config) else 1
        else:
            if config.managed:
                return run_sites_once(config)
            return 1 if crawl(config)['failed'] else 0
        return 0
    except (ArchiveError, RuntimeError, OSError, ValueError, sqlite3.Error, tomllib.TOMLDecodeError) as error:
        LOG.error('operation_failed reason=%s', str(error))
        return 1
    except KeyboardInterrupt:
        LOG.warning('interrupted; committed archives remain immutable')
        return 130


# Managed multi-site control plane. Per-site archive stores retain the first-copy contract.
def password_hash(password, salt=None):
    if not isinstance(password,str) or not 12 <= len(password) <= 1024:
        raise ArchiveError('密码长度须为 12–1024 个字符')
    salt = salt or secrets.token_hex(16)
    return salt+'$'+hashlib.pbkdf2_hmac('sha256',password.encode(),salt.encode(),600000).hex()


def password_matches(password, encoded):
    try:
        salt, digest = encoded.split('$')
        if not isinstance(password,str) or len(password)>1024:
            return False
        return hmac.compare_digest(password_hash(password,salt),encoded)
    except (ValueError,ArchiveError):
        return False


def next_site_run(site, now=None):
    now = time.time() if now is None else now
    if site['plan']=='interval':
        return now + site['interval_minutes']*60
    hour,minute = map(int,site['daily_time'].split(':'))
    stamp = datetime.fromtimestamp(now,timezone.utc).replace(hour=hour,minute=minute,second=0,microsecond=0)
    if stamp.timestamp()<=now:
        stamp += timedelta(days=1)
    return stamp.timestamp()


class Hub:
    def __init__(self, config):
        self.config = config
        self.path = config.db_path
        self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.config.output_dir.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.token_path = self.path.parent/'setup-token.txt'
        self.disks = DiskStats(config)
        self.handlers = {}
        self.next_quota_check = 0.0
        self.workers = set()
        self.worker_lock = threading.Lock()
        self.closed = threading.Event()
        self.snapshot_lock = threading.Lock()
        self.snapshot_value = dict(version=VERSION,archives=0,rejected=0,pending=0,unavailable=0,deleted=0,pending_deletions=0,failures=0,sites=0,running=0,rows=[],failure_items=[],updated_at=None,errors=0)
        # Rows deleted since the last snapshot began; hidden at once so the list never shows a deleted post.
        self.hidden_rows = {}
        with self.db() as db:
            existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if existing and 'hub_meta' not in existing:
                raise ArchiveError('Managed mode requires a fresh management database')
            db.executescript('''
              CREATE TABLE IF NOT EXISTS hub_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS admin(id INTEGER PRIMARY KEY CHECK(id=1),username TEXT NOT NULL,password TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY,csrf TEXT NOT NULL,authenticated INTEGER NOT NULL,expires REAL NOT NULL);
              CREATE TABLE IF NOT EXISTS login_limits(key TEXT PRIMARY KEY,attempts INTEGER NOT NULL,until REAL NOT NULL);
              CREATE TABLE IF NOT EXISTS run_queue(site_id INTEGER PRIMARY KEY,kind TEXT NOT NULL,items TEXT,queued_at REAL NOT NULL);
              CREATE TABLE IF NOT EXISTS sites(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,url TEXT NOT NULL,cookie TEXT NOT NULL DEFAULT '',enabled INTEGER NOT NULL,removed INTEGER NOT NULL DEFAULT 0,plan TEXT NOT NULL,interval_minutes INTEGER NOT NULL,daily_time TEXT NOT NULL,min_images INTEGER NOT NULL,next_run REAL NOT NULL,last_run TEXT,revision INTEGER NOT NULL DEFAULT 1);
              CREATE TABLE IF NOT EXISTS archive_authors(site_id INTEGER NOT NULL,archive_id INTEGER NOT NULL,author TEXT NOT NULL,PRIMARY KEY(site_id,archive_id));
              INSERT OR IGNORE INTO hub_meta VALUES('version','1');
            ''')
            db.execute('BEGIN IMMEDIATE')
            if 'disk_limit_bytes' not in {row['name'] for row in db.execute('PRAGMA table_info(sites)')}:
                db.execute('ALTER TABLE sites ADD COLUMN disk_limit_bytes INTEGER NOT NULL DEFAULT 0')
        self.favorites = FavoriteStore(self.path, self.path.parent/'favorites')
        os.chmod(self.path,0o600)
        if not self.initialized():
            try:
                fd=os.open(self.token_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                with os.fdopen(fd,'w') as file:
                    file.write(secrets.token_urlsafe(32));file.flush();os.fsync(file.fileno())
            except FileExistsError:
                if self.token_path.is_symlink() or not self.token_path.is_file():
                    raise ArchiveError('Unsafe initialization token file')
            os.chmod(self.token_path,0o600)

    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=10)
        db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA busy_timeout=10000')
            db.execute('PRAGMA synchronous=FULL')
            yield db
            db.commit()
        except BaseException:
            db.rollback();raise
        finally:db.close()

    def initialized(self):
        with self.db() as db:return db.execute('SELECT 1 FROM admin').fetchone() is not None

    def setup_valid(self,token):
        if self.initialized() or not isinstance(token,str):return False
        try:return hmac.compare_digest(token.encode(),self.token_path.read_bytes().strip())
        except OSError:return False

    def session(self,raw):
        if not raw or len(raw)>128:return None
        with self.db() as db:
            row=db.execute('SELECT * FROM sessions WHERE hash=? AND expires>?',(hashlib.sha256(raw.encode()).hexdigest(),time.time())).fetchone()
            return dict(row) if row else None

    def new_session(self,authenticated=False):
        raw=secrets.token_urlsafe(32);csrf=secrets.token_urlsafe(32)
        with self.db() as db:
            db.execute('DELETE FROM sessions WHERE expires<?',(time.time(),))
            db.execute('INSERT INTO sessions VALUES(?,?,?,?)',(hashlib.sha256(raw.encode()).hexdigest(),csrf,int(authenticated),time.time()+(43200 if authenticated else 1800)))
        return raw,self.session(raw)

    def create_admin(self,token,username,password,confirm):
        if not self.setup_valid(token):raise ArchiveError('Setup Token 无效或已使用')
        username=self.validate_account(username,password,confirm)
        encoded=password_hash(password)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM admin').fetchone() or not self.setup_valid(token):
                raise ArchiveError('Setup Token 无效或已使用')
            db.execute('INSERT INTO admin VALUES(1,?,?)',(username,encoded))
            db.execute('DELETE FROM sessions')
        self.token_path.unlink(missing_ok=True)
        LOG.info('admin_initialized')

    @staticmethod
    def validate_account(username,password,confirm):
        if not isinstance(username,str) or not re.fullmatch(r'[\w.@-]{3,40}',username.strip()):
            raise ArchiveError('用户名须为 3–40 个字母、数字或 . @ _ -')
        if password!=confirm:raise ArchiveError('两次输入的密码不一致')
        if not isinstance(password,str) or not 12<=len(password)<=1024:
            raise ArchiveError('密码长度须为 12–1024 个字符')
        return username.strip()

    def login(self,username,password,peer,old_hash=None):
        # Account-wide plus peer bucket; forwarding headers cannot bypass the limit.
        now=time.time();keys=['account',hashlib.sha256(peer.encode()).hexdigest()]
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            for key in keys:
                row=db.execute('SELECT * FROM login_limits WHERE key=?',(key,)).fetchone()
                if row and row['until']>now and row['attempts']>=10:
                    raise ArchiveError('登录尝试过多，请 15 分钟后重试')
            for key in keys:
                db.execute('INSERT INTO login_limits VALUES(?,1,?) ON CONFLICT(key) DO UPDATE SET attempts=CASE WHEN until<=? THEN 1 ELSE attempts+1 END,until=CASE WHEN until<=? THEN excluded.until ELSE until END',(key,now+900,now,now))
            row=db.execute('SELECT * FROM admin').fetchone()
        # Always perform a password hash, including an unknown username.
        encoded=row['password'] if row else '0'*32+'$'+'0'*64
        valid=password_matches(password,encoded)
        if not row or not valid or not isinstance(username,str) or not hmac.compare_digest(username.encode(),row['username'].encode()):
            LOG.warning('login_failed');raise ArchiveError('用户名或密码错误')
        raw=secrets.token_urlsafe(32);csrf=secrets.token_urlsafe(32);expires=time.time()+43200
        session_hash=hashlib.sha256(raw.encode()).hexdigest()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            current=db.execute('SELECT password,username FROM admin').fetchone()
            if not current or current['password']!=encoded or current['username']!=row['username']:
                raise ArchiveError('账户已更新，请重新登录')
            db.executemany('DELETE FROM login_limits WHERE key=?',[(key,) for key in keys])
            if old_hash:db.execute('DELETE FROM sessions WHERE hash=?',(old_hash,))
            db.execute('INSERT INTO sessions VALUES(?,?,1,?)',(session_hash,csrf,expires))
        LOG.info('login_succeeded')
        return raw,dict(hash=session_hash,csrf=csrf,authenticated=1,expires=expires)

    def update_account(self,session_hash,username,current,password,confirm):
        username=self.validate_account(username,password,confirm)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM admin').fetchone()
            if not row or not password_matches(current,row['password']):raise ArchiveError('当前密码错误')
            db.execute('UPDATE admin SET username=?,password=? WHERE id=1',(username,password_hash(password)))
            db.execute('DELETE FROM sessions WHERE hash<>?',(session_hash,))
            db.execute('UPDATE sessions SET csrf=? WHERE hash=?',(secrets.token_urlsafe(32),session_hash))
        LOG.info('account_updated')

    def sites(self,include_removed=False):
        with self.db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM sites'+('' if include_removed else ' WHERE removed=0')+' ORDER BY id')]

    def site(self,site_id):
        with self.db() as db:
            row=db.execute('SELECT * FROM sites WHERE id=?',(site_id,)).fetchone()
            if not row:raise ArchiveError('网站不存在')
            return dict(row)

    def size_limits(self):
        with self.db() as db:
            rows = dict(db.execute("SELECT key,value FROM hub_meta WHERE key IN ('max_post_bytes','max_image_bytes')").fetchall())
        def read(key, fallback):
            try:
                val = int(rows[key])
                return val if val >= 1024*1024 else fallback
            except (KeyError, ValueError, TypeError):
                return fallback
        return dict(max_post_bytes=read('max_post_bytes', self.config.max_post_bytes),
                    max_image_bytes=read('max_image_bytes', self.config.max_image_bytes))

    def set_size_limits(self, max_post_bytes, max_image_bytes):
        if type(max_post_bytes) is not int or not 1024*1024 <= max_post_bytes <= 8192*1024*1024:
            raise ArchiveError('单帖最大体积须在 1–8192 MiB 之间')
        if type(max_image_bytes) is not int or not 1024*1024 <= max_image_bytes <= 2048*1024*1024:
            raise ArchiveError('单张图片最大体积须在 1–2048 MiB 之间')
        if max_post_bytes < max_image_bytes:
            raise ArchiveError('单帖最大体积不能小于单张图片最大体积')
        with self.db() as db:
            db.execute("INSERT INTO hub_meta VALUES('max_post_bytes',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(max_post_bytes),))
            db.execute("INSERT INTO hub_meta VALUES('max_image_bytes',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(max_image_bytes),))
        LOG.info('size_limits_saved max_post_bytes=%d max_image_bytes=%d', max_post_bytes, max_image_bytes)
        return dict(max_post_bytes=max_post_bytes, max_image_bytes=max_image_bytes)

    def site_config(self,site):
        key='site-'+str(site['id'])
        limits=self.size_limits()
        return replace(self.config,managed=False,forum_key=key,url=site['url'],cookie_file=None,cookie_header=site['cookie'],
                       db_path=self.path.parent/'sites'/key/'archive.sqlite3',output_dir=self.config.output_dir/key,
                       web_token_file=None,web_host='127.0.0.1',web_base_path=self.config.web_base_path+'/s/'+str(site['id']),
                       min_images=site['min_images'],disk_limit_bytes=site['disk_limit_bytes'],
                       max_post_bytes=limits['max_post_bytes'],max_image_bytes=limits['max_image_bytes'],fids=[],exclude_fids=[])

    def hide_post_text(self):
        with self.db() as db:
            row=db.execute("SELECT value FROM hub_meta WHERE key='hide_post_text'").fetchone()
        return bool(row and row[0]=='1')

    def set_hide_post_text(self,value):
        if type(value) is not bool:raise ArchiveError('无效的阅读设置')
        with self.db() as db:
            db.execute("INSERT INTO hub_meta VALUES('hide_post_text',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",('1' if value else '0',))
        LOG.info('preference_saved hide_post_text=%d',int(value))

    def public_sites(self):
        with self.db() as db:queued={r[0] for r in db.execute('SELECT site_id FROM run_queue')}
        usage = self.snapshot().get('site_storage', {})
        result=[]
        for s in self.sites():
            c=self.site_config(s)
            result.append({k:s[k] for k in ('id','name','url','enabled','plan','interval_minutes','daily_time','min_images','next_run','last_run','disk_limit_bytes')})
            result[-1].update(cookie_set=bool(s['cookie']),timezone='UTC',running=crawl_is_running(c),queued=s['id'] in queued,progress=read_progress(c))
            result[-1]['last_run']=json.loads(s['last_run']) if s['last_run'] else None
            result[-1]['archive_disk_bytes'] = usage.get(str(s['id']), {}).get('archive_disk_bytes')
        return result

    def save_site(self,values):
        def integer(key,minimum,maximum,default):
            value=values.get(key,default)
            if type(value)is not int or not minimum<=value<=maximum:raise ArchiveError('无效的 '+key)
            return value
        site_id=values.get('id')
        if site_id is not None and (type(site_id)is not int or site_id<1):raise ArchiveError('无效的网站 ID')
        name=values.get('name','')
        if not isinstance(name,str) or not 1<=len(name.strip())<=60:raise ArchiveError('网站名称须为 1–60 个字符')
        if not isinstance(values.get('url'),str) or len(values['url'])>4096:raise ArchiveError('无效的网站 URL')
        try:url=http_url(values['url'])
        except ValueError:raise ArchiveError('无效的网站 URL') from None
        plan=values.get('plan','interval');daily=values.get('daily_time','03:00')
        if plan not in {'interval','daily'} or not isinstance(daily,str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',daily):raise ArchiveError('无效的抓取计划')
        interval=integer('interval_minutes',1,525600,360);minimum=integer('min_images',0,10000,1)
        cookie=values.get('cookie','')
        if not isinstance(cookie,str) or len(cookie)>16384 or any(ord(c)<32 or ord(c)==127 or ord(c)>255 for c in cookie):raise ArchiveError('Cookie 须为不含换行的 HTTP Cookie 字符串')
        if type(values.get('enabled',True))is not bool or type(values.get('clear_cookie',False))is not bool:raise ArchiveError('无效的启用或清除选项')
        data=dict(plan=plan,interval_minutes=interval,daily_time=daily)
        with ExitStack() as locks, self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT * FROM sites WHERE id=? AND removed=0',(site_id,)).fetchone() if site_id else None
            if site_id and not old:raise ArchiveError('网站不存在或已移除')
            if db.execute('SELECT 1 FROM sites WHERE url=? AND removed=0 AND id<>?',(url,site_id or 0)).fetchone():raise ArchiveError('该网站地址已经添加')
            previous_limit = old['disk_limit_bytes'] if old else 0
            limit = integer('disk_limit_bytes', 0, 2**50, previous_limit)
            if old and limit != previous_limit:
                try:
                    locks.enter_context(crawl_lock(self.site_config(dict(old))))
                except ArchiveError as error:
                    raise ArchiveError('此网站有任务正在运行，请等任务结束后再修改磁盘上限') from error
            secret='' if values.get('clear_cookie') else cookie.strip() or (old['cookie'] if old else '')
            args=(name.strip(),url,secret,int(values.get('enabled',True)),plan,interval,daily,minimum,next_site_run(data),limit)
            if old:
                db.execute('UPDATE sites SET name=?,url=?,cookie=?,enabled=?,plan=?,interval_minutes=?,daily_time=?,min_images=?,next_run=?,disk_limit_bytes=?,revision=revision+1 WHERE id=?',args+(site_id,))
            else:
                site_id=db.execute('INSERT INTO sites(name,url,cookie,enabled,plan,interval_minutes,daily_time,min_images,next_run,disk_limit_bytes) VALUES(?,?,?,?,?,?,?,?,?,?)',args).lastrowid
        LOG.info('site_saved site_id=%d',site_id)
        return site_id

    def purge_candidates(self,db,days,now=None):
        """Undeleted archives older than days, by publication date, else archive date; 0 selects all."""
        if db.execute('PRAGMA user_version').fetchone()[0] < 7:
            raise ArchiveError('存档数据库版本过旧，请先运行一次抓取')
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)
        rows = db.execute('SELECT a.id,a.archived_at,d.published_at FROM archives a LEFT JOIN archive_dates d '
                          'ON d.forum_key=a.forum_key AND d.tid=a.tid LEFT JOIN deleted_archives x ON x.archive_id=a.id '
                          'WHERE x.archive_id IS NULL OR x.pending=1 ORDER BY a.id').fetchall()
        selected = []
        for row in rows:
            if not days:
                selected.append(row['id']);continue
            stamp = None
            for value in (row['published_at'], row['archived_at']):
                try:
                    stamp = datetime.fromisoformat(str(value).replace(' ', 'T'))
                    break
                except (TypeError, ValueError):
                    continue
            if stamp is None:
                continue
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            if stamp < cutoff:
                selected.append(row['id'])
        return selected

    def purge_site(self,site_id,days,preview=False):
        if type(site_id)is not int or site_id<1:raise ArchiveError('无效的网站 ID')
        if type(days)is not int or days not in PURGE_DAYS:raise ArchiveError('无效的天数')
        if type(preview)is not bool:raise ArchiveError('无效的预览选项')
        site=self.site(site_id)
        if site['removed']:raise ArchiveError('网站不存在或已移除')
        c=self.site_config(site)
        if not c.db_path.is_file():return dict(matched=0,deleted=0,failed=0)
        if preview:
            with readonly_db(c) as db:return dict(matched=len(self.purge_candidates(db,days)),deleted=0,failed=0)
        try:lock=crawl_lock(c);lock.__enter__()
        except ArchiveError:raise ArchiveError('此网站有任务正在运行，请等任务结束后再批量删除') from None
        deleted=[];failed=0
        try:
            store=Store(c)
            try:
                store.recover()
                candidates=self.purge_candidates(store.db,days)
                for archive_id in candidates:
                    try:
                        if store.delete_archive(archive_id):deleted.append(archive_id)
                    except (ArchiveError,OSError,sqlite3.Error) as error:
                        failed+=1
                        LOG.warning('purge_delete_failed site_id=%d archive_id=%d type=%s',site_id,archive_id,type(error).__name__)
            finally:store.close()
        finally:lock.__exit__(None,None,None)
        self.hide_rows(site_id,deleted)
        self.disks.refresh()
        LOG.info('site_purged site_id=%d days=%d matched=%d deleted=%d failed=%d',site_id,days,len(candidates),len(deleted),failed)
        return dict(matched=len(candidates),deleted=len(deleted),failed=failed)

    def hide_rows(self,site_id,archive_ids):
        now=time.monotonic()
        with self.snapshot_lock:
            for archive_id in archive_ids:self.hidden_rows[str(site_id)+'-'+str(archive_id)]=now

    def remove_site(self,site_id):
        if type(site_id)is not int:raise ArchiveError('无效的网站 ID')
        with self.db() as db:
            if not db.execute('UPDATE sites SET removed=1,enabled=0,revision=revision+1 WHERE id=? AND removed=0',(site_id,)).rowcount:raise ArchiveError('网站不存在或已移除')
        LOG.info('site_removed site_id=%d',site_id)

    def acquire_slot(self):
        for index in range(2):
            fd=os.open(self.path.parent/('worker-'+str(index)+'.lock'),os.O_CREAT|os.O_RDWR,0o600)
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);return fd
            except BlockingIOError:os.close(fd)
        raise ArchiveError('已有两个网站任务运行，请稍后重试')

    def start(self,site_id,kind='crawl',archive_id=None,items=None,_queued=False):
        site=self.site(site_id)
        if kind=='crawl' and site['removed']:raise ArchiveError('此网站已移除')
        slot=self.acquire_slot();c=self.site_config(site);guard=crawl_lock(c)
        try:guard.__enter__()
        except BaseException:os.close(slot);raise
        try:
            c = self.site_config(self.site(site_id))
            clear_cancel(c)
            Progress(c).update(phase='queued')
            worker=threading.Thread(target=self._run,args=(site_id,c,guard,slot,kind,archive_id,items,_queued),daemon=True,name='site-'+str(site_id))
            with self.worker_lock:self.workers.add(worker)
            worker.start()
        except BaseException:
            guard.__exit__(*sys.exc_info());os.close(slot);raise
        LOG.info('site_task_accepted site_id=%d kind=%s',site_id,kind)

    def stop_tasks(self, site_id='all'):
        if site_id != 'all' and (type(site_id) is not int or site_id < 1):
            raise ArchiveError('无效的网站 ID')
        targets = self.sites() if site_id == 'all' else [self.site(site_id)]
        with self.db() as db:
            if site_id == 'all':
                cleared = db.execute('DELETE FROM run_queue').rowcount
            else:
                cleared = db.execute('DELETE FROM run_queue WHERE site_id=?', (site_id,)).rowcount
        stopped = []
        for s in targets:
            c = self.site_config(s)
            if crawl_is_running(c):
                request_cancel(c)
                stopped.append(s['id'])
        LOG.info('site_tasks_stop_requested stopped=%s cleared_queue=%d', stopped, cleared)
        return dict(ok=True, stopped=stopped, cleared_queue=cleared)

    def _run(self,site_id,c,guard,slot,kind,archive_id,items,queued=False):
        began=time.monotonic()
        try:
            if kind=='crawl':stats=crawl(c,_lock_held=True)
            elif kind=='repair':stats=repair_images(c,archive_id)
            elif kind=='legacy':stats=bootstrap_legacy_images(c,archive_id)
            elif kind=='failures':stats=retry_failed_posts(c,items)
            else:raise ArchiveError('Unknown task')
            result=dict(status='finished',stats=stats)
        except CrawlCancelled:
            LOG.info('site_task_cancelled site_id=%d kind=%s',site_id,kind)
            result=dict(status='cancelled')
            try:Progress(c).update(status='cancelled',phase='cancelled')
            except OSError:pass
        except Exception as error:
            LOG.error('site_task_failed site_id=%d type=%s',site_id,type(error).__name__)
            result=dict(status='failed',error=type(error).__name__)
            try:Progress(c).update(status='failed',phase='failed')
            except OSError:pass
        finally:
            clear_cancel(c)
            try:
                current=self.site(site_id)
                result.update(finished_at=datetime.now(timezone.utc).isoformat(),elapsed_ms=int((time.monotonic()-began)*1000),kind=kind)
                with self.db() as db:
                    if kind=='crawl':db.execute('UPDATE sites SET last_run=?,next_run=? WHERE id=?',(json.dumps(result),next_site_run(current),site_id))
                    else:db.execute('UPDATE sites SET last_run=? WHERE id=?',(json.dumps(result),site_id))
                    if queued:db.execute('DELETE FROM run_queue WHERE site_id=?',(site_id,))
            except Exception:LOG.exception('site_result_failed site_id=%d',site_id)
            guard.__exit__(None,None,None);os.close(slot)
            with self.worker_lock:self.workers.discard(threading.current_thread())
            self.disks.refresh()
            LOG.info('site_task_finished site_id=%d elapsed_ms=%d',site_id,int((time.monotonic()-began)*1000))

    def enqueue(self,site_id,kind='crawl',items=None):
        site=self.site(site_id)
        if site['removed'] or not site['enabled']:
            raise ArchiveError('此网站已暂停或移除')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT kind FROM run_queue WHERE site_id=?',(site_id,)).fetchone()
            if old and old['kind']!=kind:raise ArchiveError('此网站已排队其他任务，请稍后重试')
            db.execute('INSERT OR IGNORE INTO run_queue VALUES(?,?,?,?)',(site_id,kind,json.dumps(items) if items is not None else None,time.time()))

    def drain_queue(self):
        try:
            with crawl_lock(replace(self.config,db_path=self.path.parent/'queue')):
                with self.db() as db:queued=[dict(r) for r in db.execute('SELECT * FROM run_queue ORDER BY queued_at,site_id')]
                for task in queued:
                    site=self.site(task['site_id'])
                    if site['removed'] or not site['enabled']:
                        with self.db() as db:db.execute('DELETE FROM run_queue WHERE site_id=?',(site['id'],))
                        continue
                    try:self.start(site['id'],task['kind'],items=json.loads(task['items']) if task['items'] else None,_queued=True)
                    except ArchiveError:continue
        except ArchiveError:pass

    def maintain_quotas(self):
        if time.monotonic() < self.next_quota_check:
            return
        self.next_quota_check = time.monotonic() + 30
        for site in self.sites():
            config = self.site_config(site)
            if not config.disk_limit_bytes or not config.db_path.is_file():
                continue
            try:
                with crawl_lock(config):
                    current = self.site(site['id'])
                    config = self.site_config(current)
                    if current['removed'] or not config.disk_limit_bytes:
                        continue
                    store = Store(config)
                    try:
                        store.recover()
                    finally:
                        store.close()
            except (ArchiveError, OSError, sqlite3.Error) as error:
                LOG.debug('quota_maintenance_deferred site=%s type=%s',
                          config.forum_key, type(error).__name__)

    def schedule_tick(self,now=None):
        now=time.time() if now is None else now
        self.maintain_quotas()
        self.drain_queue()
        for s in self.sites():
            if s['enabled'] and s['next_run']<=now and not crawl_is_running(self.site_config(s)):
                try:self.start(s['id'])
                except ArchiveError:continue

    def refresh_snapshot(self):
        started=time.monotonic()
        result=dict(version=VERSION,archives=0,rejected=0,pending=0,unavailable=0,deleted=0,pending_deletions=0,failures=0,sites=len(self.sites()),running=0,rows=[],failure_items=[],updated_at=datetime.now(timezone.utc).isoformat(),errors=0)
        result['site_storage'] = {}
        with self.db() as hdb:
            author_cache = {(r['site_id'], r['archive_id']): r['author'] for r in hdb.execute('SELECT site_id,archive_id,author FROM archive_authors')}
        new_authors = []
        for s in self.sites(include_removed=True):
            c=self.site_config(s)
            storage = dict(disk_limit_bytes=c.disk_limit_bytes, archive_disk_bytes=0, errors=0)
            result['site_storage'][str(s['id'])] = storage
            result['running']+=int(crawl_is_running(c))
            if not c.db_path.exists():continue
            try:
                with readonly_db(c) as db:
                    files, errors = archive_allocations(db, c)
                    storage.update(archive_disk_bytes=sum(allocated_bytes(info) for _, info in files), errors=errors)
                    for key,table in [('rejected','rejected'),('pending','pending'),('unavailable','unavailable_threads'),('deleted','deleted_archives')]:result[key]+=db.execute('SELECT count(*) FROM '+table).fetchone()[0]
                    result['pending_deletions']+=db.execute('SELECT count(*) FROM deleted_archives WHERE pending=1').fetchone()[0]
                    for r in db.execute('SELECT a.*,d.published_at FROM archives a LEFT JOIN archive_dates d ON a.forum_key=d.forum_key AND a.tid=d.tid WHERE NOT EXISTS(SELECT 1 FROM deleted_archives x WHERE x.archive_id=a.id)'):
                        r=effective_archive(db,r)
                        akey=(s['id'],r['id'])
                        if akey in author_cache:
                            author=author_cache[akey]
                        else:
                            author=''
                            try:
                                with open_archive_file(c,r) as src:
                                    author=author_from_html(src.read(16384))
                            except (ArchiveError,OSError):
                                pass
                            author_cache[akey]=author
                            new_authors.append((s['id'],r['id'],author))
                        result['rows'].append(dict(id=str(s['id'])+'-'+str(r['id']),title=r['title'],author=author,site=s['name'],site_id=s['id'],published_at=r.get('published_at'),archived_at=r['archived_at'],size=format_bytes(r['size'])))
                    for item in failure_items(db,c):
                        item=dict(item,site_id=s['id'],site=s['name'])
                        route='/api/failures/post/'+str(item['id'])+'/retry' if item['kind']=='post' else '/api/post/'+str(item['id'])+'/retry-images'
                        item['action']=c.web_base_path+route
                        result['failure_items'].append(item)
            except (sqlite3.Error,OSError,ArchiveError):
                storage.update(archive_disk_bytes=None, errors=1)
                result['errors']+=1;LOG.warning('site_snapshot_failed site_id=%d',s['id'])
        if new_authors:
            try:
                with self.db() as hdb:
                    hdb.executemany('INSERT OR REPLACE INTO archive_authors(site_id,archive_id,author) VALUES(?,?,?)', new_authors)
            except sqlite3.Error:
                pass
        result['archives']=len(result['rows']);result['failures']=len(result['failure_items'])
        with self.snapshot_lock:
            self.snapshot_value=result
            # A snapshot that began after a deletion already excludes it.
            self.hidden_rows={key:when for key,when in self.hidden_rows.items() if when>=started}

    def snapshot(self):
        with self.snapshot_lock:
            value=dict(self.snapshot_value)
            if self.hidden_rows:
                value['rows']=[row for row in value['rows'] if row['id'] not in self.hidden_rows]
                value['archives']=len(value['rows'])
            return value

    def background(self):
        def refresh():
            while not self.closed.is_set():
                try:
                    self.drain_queue()
                    self.refresh_snapshot()
                except Exception:LOG.exception('hub_snapshot_failed')
                self.closed.wait(5)
        self.snapshot_thread=threading.Thread(target=refresh,name='hub-snapshot',daemon=True);self.snapshot_thread.start()

    def close(self):
        self.closed.set()
        if hasattr(self,'snapshot_thread'):self.snapshot_thread.join(timeout=5)


class HubManual:
    def __init__(self,hub,site_id):self.hub,self.site_id=hub,site_id
    def start(self,archive_id=None,items=None,legacy_id=None):
        kind='legacy' if legacy_id is not None else 'failures' if items is not None else 'repair' if archive_id is not None else 'crawl'
        self.hub.start(self.site_id,kind,legacy_id if legacy_id is not None else archive_id,items)


def run_scheduler(config):
    # One scheduler per catalog; per-site/slot flocks also protect Web and CLI.
    scheduler_config=replace(config,db_path=config.db_path.parent/'scheduler')
    with crawl_lock(scheduler_config):
        hub=Hub(config)
        LOG.info('scheduler_started max_parallel_sites=2 timezone=UTC')
        try:
            while True:
                hub.schedule_tick();time.sleep(2)
        finally:hub.close()


def run_sites_once(config):
    hub=Hub(config)
    try:
        for s in hub.sites():
            if not s['enabled']:continue
            while True:
                try:hub.start(s['id']);break
                except ArchiveError:
                    if crawl_is_running(hub.site_config(s)):break
                    time.sleep(.2)
        while True:
            with hub.worker_lock:workers=list(hub.workers)
            if not workers:break
            for worker in workers:worker.join(timeout=.5)
        return int(any(json.loads(s['last_run'] or '{}').get('status')=='failed' or json.loads(s['last_run'] or '{}').get('stats',{}).get('failed',0) for s in hub.sites()))
    finally:hub.close()


HUB_STYLE = r'''
:root{--bg:#f6f7f9;--card:#fff;--line:#e6e9ed;--ink:#202b39;--muted:#75808e;--accent:#236750;--soft:#e9f3ee;--red:#b24646}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.6 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}button,input,select{font:inherit}button{cursor:pointer;border:1px solid var(--line);background:white;border-radius:8px;padding:8px 14px;color:var(--ink)}button:hover{background:#f3f5f7}button.primary{background:var(--accent);border-color:var(--accent);color:white}button.danger{color:var(--red)}button.quiet{border:0;background:none;color:var(--muted)}button:focus-visible,a:focus-visible{outline:3px solid #8db8ab;outline-offset:2px}input,select{width:100%;border:1px solid #dce1e7;border-radius:8px;padding:10px 12px;background:white;color:var(--ink)}input:focus,select:focus{outline:2px solid #b4d6c7;border-color:var(--accent)}label{display:block;font-weight:550;margin-bottom:7px}h1,h2,h3,p{margin-top:0}h1{font-size:27px;letter-spacing:-.6px;margin-bottom:7px}h2{font-size:21px;margin:0}h3{font-size:16px;margin:0}a{color:var(--accent);text-decoration:none}.muted{color:var(--muted)}.small{font-size:12px}.row{display:flex;align-items:center;gap:12px}.between{justify-content:space-between}.stack{display:grid;gap:18px}.hidden,[hidden]{display:none!important}.brand{font-weight:700;letter-spacing:-.3px;font-size:18px}.mark{display:inline-grid;place-items:center;background:var(--accent);color:white;width:29px;height:29px;border-radius:8px;margin-right:9px}.shell{max-width:1160px;margin:auto;padding:0 32px}.top{height:86px;border-bottom:1px solid var(--line)}.tag{font-size:11px;padding:2px 8px;border-radius:5px;background:#edf0f4;color:var(--muted);font-weight:400}.intro{padding:39px 0 23px}.stats{display:grid;grid-template-columns:repeat(4,1fr);background:white;border:1px solid var(--line);border-radius:12px;margin-bottom:26px}.stat{padding:22px 25px;border-right:1px solid var(--line)}.stat:last-child{border:0}.number{font-size:26px;letter-spacing:-.5px;font-weight:600}.toolbar{margin-bottom:15px;flex-wrap:wrap}.toolbar select{width:auto;min-width:140px;padding:8px 12px}.toolbar input{width:235px;padding:8px 12px}.table-wrap{background:white;border:1px solid var(--line);border-radius:12px;overflow:auto}table{border-collapse:collapse;width:100%;white-space:nowrap}th{text-align:left;font-size:12px;font-weight:500;color:var(--muted);background:#fafbfc}td,th{padding:16px 21px;border-bottom:1px solid var(--line)}tr:last-child td{border-bottom:0}.post-title{font-weight:550;color:var(--ink)}.status{display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--accent)}.status:before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}.status.off{color:var(--muted)}.status.busy{color:#a6782b}.pagination{padding:18px 0}.footer{border-top:1px solid var(--line);margin-top:38px;padding:18px 0;color:var(--muted);font-size:12px}.auth{min-height:calc(100vh - 58px);display:grid;place-items:center;padding:40px 20px}.auth-box{width:430px;max-width:100%}.auth-card{background:white;border:1px solid var(--line);border-radius:16px;padding:35px;box-shadow:0 12px 45px #25304706;margin-top:27px}.auth-card h1{font-size:25px}.field{margin:18px 0}.help{font-size:12px;color:var(--muted);margin:6px 0 0}.full{width:100%}.error{color:var(--red);font-size:12px;min-height:18px}.auth-foot{text-align:center;color:var(--muted);font-size:12px;margin:20px 0}dialog{border:1px solid var(--line);border-radius:16px;padding:0;box-shadow:0 25px 90px #16233425;color:var(--ink);width:850px;max-width:calc(100vw - 32px);max-height:90vh}dialog::backdrop{background:#17242f66;backdrop-filter:blur(3px)}.dialog-head{padding:24px 28px 18px;border-bottom:1px solid var(--line)}.tabs{display:flex;gap:22px;padding:0 28px;border-bottom:1px solid var(--line)}.tabs button{border:0;border-radius:0;padding:14px 0;color:var(--muted);background:none;border-bottom:2px solid transparent}.tabs button.active{color:var(--accent);border-bottom-color:var(--accent)}.dialog-content{padding:25px 28px;max-height:65vh;overflow:auto}.site{border:1px solid var(--line);border-radius:10px;padding:18px;margin-top:14px}.site-name{font-weight:650}.site-url{font-size:12px;color:var(--muted);overflow-wrap:anywhere;margin:3px 0 13px}.site-meta{display:flex;gap:20px;font-size:12px;color:var(--muted);flex-wrap:wrap}.site-actions{display:flex;flex-wrap:wrap;gap:5px;margin-top:15px}.site-actions button{font-size:12px;padding:5px 11px}.notice{background:#f4f7f6;border:1px solid #e3ebe6;border-radius:8px;padding:12px 15px;font-size:12px;color:#52685c}.form-grid{display:grid;grid-template-columns:1fr 1fr;gap:0 20px}.form-grid .wide{grid-column:1/-1}.editor-actions{border-top:1px solid var(--line);padding-top:18px;margin-top:24px}.cookie-row{display:flex;gap:8px}.cookie-row input{min-width:0}.switch-label{display:flex;align-items:center;gap:9px;font-weight:400}.switch-label input{width:auto;accent-color:var(--accent)}.confirm{width:430px}.toast{position:fixed;bottom:30px;left:50%;transform:translateX(-50%);background:#233e33;color:white;border-radius:9px;padding:12px 22px;z-index:5;box-shadow:0 5px 25px #0002}.proto-nav{font-size:12px;text-align:center;padding:15px;color:var(--muted)}.proto-nav a{margin:0 8px}.demo-note{font-size:12px;color:var(--muted);margin-bottom:16px}.empty{text-align:center;padding:40px;color:var(--muted)}@media(max-width:700px){.shell{padding:0 18px}.top{height:72px}.stats{grid-template-columns:1fr 1fr}.stat{padding:15px 18px}.stat:nth-child(2){border-right:0}.stat:nth-child(-n+2){border-bottom:1px solid var(--line)}.intro{padding-top:26px}.intro.row{align-items:flex-start}.intro h1{font-size:23px}.intro .muted{font-size:12px}.toolbar input{flex:1;width:140px}.dialog-content{padding:20px}.dialog-head{padding:20px}.tabs{padding:0 20px}.form-grid{grid-template-columns:1fr}.form-grid .wide{grid-column:auto}.auth-card{padding:27px}.top .tag{display:none}.site-meta{gap:10px}.intro>button{white-space:nowrap}td,th{padding:13px 16px}}

button:disabled{cursor:default;opacity:.5}a.post-title:hover{text-decoration:underline}.stats .number{font-variant-numeric:tabular-nums}.site-actions{flex-wrap:wrap}.site-next{overflow-wrap:anywhere}.failure-link{white-space:normal;overflow-wrap:anywhere}.stats .number .small{font-weight:400}.dialog-content .table-wrap td{white-space:normal}.dialog-content .table-wrap{margin-top:16px}#runStatus{min-height:20px}.post-title{overflow-wrap:anywhere}.favorites-dialog{width:1080px}.fav-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:16px}.fav-card{border:1px solid var(--line);border-radius:10px;overflow:hidden;background:#fff;display:flex;flex-direction:column}.fav-thumb-wrap{position:relative;aspect-ratio:4/3;background:#f2f4f7;overflow:hidden;cursor:pointer}.fav-thumb-wrap img{width:100%;height:100%;object-fit:cover;display:block;transition:transform .2s}.fav-thumb-wrap:hover img{transform:scale(1.03)}.fav-card-remove{position:absolute;top:8px;right:8px;width:30px;height:30px;border-radius:50%;border:0;background:rgba(24,34,29,.78);color:#f6c445;padding:0;display:grid;place-items:center;font-size:15px}.fav-card-remove:hover{background:rgba(24,34,29,.92)}.fav-card-meta{padding:10px 12px;font-size:12px;display:grid;gap:3px}.fav-card-title{color:var(--ink);font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.fav-lightbox{width:auto;max-width:94vw;max-height:92vh;background:#141a1e;color:#fff;border:0}.fav-lightbox .dialog-head{border-bottom-color:#2a333a;padding:14px 20px}.fav-lightbox .dialog-head button{color:#fff}.fav-lightbox-body{padding:14px 20px 20px;text-align:center}.fav-lightbox-body img{display:block;max-width:88vw;max-height:74vh;margin:0 auto;object-fit:contain;border-radius:4px}@media(max-width:700px){.toolbar>.row{flex-wrap:wrap}.toolbar input{min-width:130px}#runStatus{line-height:1.7}.fav-grid{grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:10px}}'''

HUB_BODY = r'''
<section id="setup" class="auth"><div class="auth-box"><div class="brand"><span class="mark">▤</span>存档</div><div class="auth-card"><span class="tag">首次使用</span><h1 style="margin-top:15px">创建你的管理员账户</h1><p class="muted">设置登录凭据，开始管理你的论坛存档。</p><form id="setupForm"><div class="field"><label for="setupToken">Setup Token</label><input id="setupToken" type="password" autocomplete="off" spellcheck="false" autocapitalize="none" placeholder="粘贴服务器上的一次性令牌" required><p class="help">从服务器的 setup-token.txt 文件获取。</p></div><div class="field"><label for="setupUser">用户名</label><input id="setupUser" autocomplete="username" placeholder="设置用户名" minlength="3" maxlength="40" required></div><div class="field"><label for="setupPass">密码</label><input id="setupPass" type="password" autocomplete="new-password" minlength="12" placeholder="至少 12 个字符" required></div><div class="field"><label for="setupConfirm">确认密码</label><input id="setupConfirm" type="password" autocomplete="new-password" required placeholder="再次输入密码"></div><div id="setupError" class="error" aria-live="polite"></div><button class="primary full">创建账户并进入</button></form><p class="help" style="margin-top:16px">管理员创建完成后，此初始化入口将关闭。</p></div><p class="auth-foot">令牌仅用于首次初始化，创建账户后自动失效。</p></div></section>
<section id="login" class="auth" hidden><div class="auth-box"><div class="brand"><span class="mark">▤</span>存档</div><div class="auth-card"><h1>欢迎回来</h1><p class="muted">登录以查看存档和管理网站。</p><form id="loginForm"><div class="field"><label for="loginUser">用户名</label><input id="loginUser" autocomplete="username" required placeholder="你的用户名"></div><div class="field"><label for="loginPass">密码</label><input id="loginPass" type="password" autocomplete="current-password" required placeholder="输入密码"></div><div id="loginError" class="error" aria-live="polite"></div><button class="primary full">登录</button></form></div></div></section>
<main id="home" hidden><div class="shell"><header class="top row between"><div class="row"><div class="brand"><span class="mark">▤</span>存档</div></div><div class="row"><button id="openFavorites">★ 收藏图片 <span id="favCountBadge" class="tag">0</span></button><button id="openSettings">⚙ 设置</button><button class="quiet" id="logout">退出</button></div></header><section class="intro row between"><div><h1>你的存档</h1><p class="muted" style="margin:0">值得保存的内容，留在自己的空间里。</p></div><button class="primary" id="crawlAll">抓取全部</button></section><div class="row run-status-row" style="margin-bottom:10px;flex-wrap:wrap"><p id="runStatus" class="muted small" role="status" style="margin:0"></p><button type="button" id="stopCrawl" class="danger small" style="padding:3px 10px" hidden>中断抓取</button></div><p id="pageError" class="error" role="alert"></p><section class="stats"><div class="stat"><div class="muted small">已存档帖子</div><div class="number" id="archiveCount">—</div></div><div class="stat"><div class="muted small">磁盘占用</div><div class="number" id="diskCount">—</div></div><div class="stat"><div class="muted small">监控网站</div><div class="number" id="siteCount">—</div></div><div class="stat"><div class="muted small">待处理失败</div><button class="quiet number" style="padding:0;color:#a6782b" id="failed">— <span style="font-size:12px;font-weight:400">查看 →</span></button></div></section><div class="row between toolbar"><div class="row"><select id="filter" aria-label="筛选网站"><option value="">全部网站</option></select><input id="search" type="search" placeholder="搜索标题或作者" aria-label="搜索标题或作者"></div><div class="row"><span class="muted small">每页</span><select id="pageSize" aria-label="每页数量" style="min-width:70px"><option>20</option><option>50</option><option>100</option></select></div></div><div class="table-wrap"><table><thead><tr><th>帖子标题</th><th>作者</th><th>来源网站</th><th><button class="quiet" id="sort" style="font-size:12px;padding:0">发帖时间 ↓</button></th><th>文件大小</th></tr></thead><tbody id="posts"></tbody></table></div><div class="row between pagination"><span class="muted small" id="shown"></span><div class="row"><button id="previousPage" disabled>上一页</button><span class="small" id="pageNumber">1 / 1</span><button id="nextPage" disabled>下一页</button></div></div><footer class="footer row between"><span>存档</span><button class="quiet small" id="openAbout">关于</button></footer></div></main>

<dialog id="settings" aria-labelledby="settingsTitle"><div class="dialog-head row between"><h2 id="settingsTitle">设置</h2><button class="quiet" id="closeSettings" aria-label="关闭设置">✕</button></div><nav class="tabs" aria-label="设置分类"><button data-tab="sites" class="active">网站管理</button><button data-tab="reading">阅读</button><button data-tab="account">账户</button><button data-tab="about">关于</button></nav><div class="dialog-content"><section id="sitesTab"><div id="siteList"><div class="row between"><div><h3>监控网站</h3><div class="muted small">独立的登录凭据与抓取计划。</div></div><button class="primary" id="addSite">＋ 添加网站</button></div><div id="sites"></div><p class="help" style="margin-top:18px">暂停或移除监控会保留存档。启用磁盘上限后，超额时会清理旧存档。</p></div><form id="siteForm" hidden><div class="row" style="margin-bottom:20px"><button type="button" class="quiet" id="backSites">← 返回</button><h3 id="editorTitle">添加网站</h3></div><div class="form-grid"><div class="field"><label for="siteName">网站名称</label><input id="siteName" required maxlength="60" placeholder="例如：摄影论坛"></div><div class="field"><label for="siteUrl">论坛 URL</label><input id="siteUrl" type="url" required placeholder="https://forum.example.com/"><p class="help">支持论坛首页或指定板块，只抓取精华帖。</p></div><div class="field wide"><label for="siteCookie">Cookie <span class="muted small">（可选）</span></label><div class="cookie-row"><input id="siteCookie" type="password" autocomplete="off" placeholder="无需登录可留空"><button type="button" id="showCookie" aria-label="显示Cookie">显示</button></div><p id="cookieHelp" class="help">仅用于此网站的请求；保存后不会回显。</p></div><div class="field"><label for="plan">抓取计划</label><select id="plan"><option value="interval">固定间隔</option><option value="daily">每天定时</option></select></div><div id="intervalFields" class="field"><label for="interval">每隔</label><div class="row"><input id="interval" type="number" value="6" min="1" max="525600" required><select id="unit" aria-label="间隔单位"><option value="hour">小时</option><option value="minute">分钟</option></select></div></div><div id="dailyFields" class="field" hidden><label for="dailyTime">每天开始时间</label><input id="dailyTime" type="time" value="03:00"><p class="help">时区：<span id="siteTimezone">服务器本地时区</span>。</p></div><div class="field"><label for="threshold">至少成功下载图片</label><div class="row"><input id="threshold" type="number" min="0" max="10000" value="5" required><span class="muted">张</span></div><p class="help">低于阈值永久跳过；不影响已有存档。</p></div><div class="field"><label for="siteDiskLimit">存档磁盘上限（GiB）</label><input id="siteDiskLimit" type="number" min="0" max="1048576" step="any" value="0" required><p class="help">0 表示不限额。超过上限时自动清理最旧的本地存档，保留抓取历史。</p></div><div class="field"><label>运行状态</label><label class="switch-label"><input id="enabled" type="checkbox" checked>启用此网站的自动抓取</label></div></div><div class="notice" id="urlNotice" hidden>仅在同一论坛换域名时修改 URL。若切换到另一个论坛，请添加新网站，避免混用抓取历史。</div><p class="error" id="siteError" aria-live="polite"></p><div class="editor-actions row between"><button type="button" id="cancelEdit">取消</button><button class="primary">保存网站</button></div></form></section><section id="readingTab" hidden><h3>阅读</h3><p class="muted small">对所有网站的帖子生效，只改变阅读页面的显示，不修改存档文件或下载内容。</p><div class="field"><label class="switch-label"><input id="hidePostText" type="checkbox">隐藏帖子正文文字，只显示图片</label><p class="help">修改后立即保存。</p></div><p class="error" id="readingError" aria-live="polite"></p><hr style="border:0;border-top:1px solid var(--line);margin:24px 0"><h3>抓取体积上限</h3><p class="muted small">对所有网站的新抓取与补图实时生效。</p><form id="limitsForm" style="max-width:430px"><div class="form-grid"><div class="field"><label for="maxPostMiB">单帖最大体积（MiB）</label><input id="maxPostMiB" type="number" min="1" max="8192" step="1" value="256" required><p class="help">最终单文件 HTML 上限（Base64 编码约增加 33% 体积）。</p></div><div class="field"><label for="maxImageMiB">单张图片上限（MiB）</label><input id="maxImageMiB" type="number" min="1" max="2048" step="1" value="32" required><p class="help">超过此大小的单张图片将被跳过。</p></div></div><p class="error" id="limitsError" aria-live="polite"></p><button class="primary">保存上限</button></form></section><section id="accountTab" hidden><h3>管理员账户</h3><p class="muted small">修改密码后，其他设备上的登录将失效。</p><form id="accountForm" style="max-width:430px"><div class="field"><label for="accountName">用户名</label><input id="accountName" required minlength="3" autocomplete="username"></div><div class="field"><label for="currentPass">当前密码</label><input id="currentPass" type="password" required autocomplete="current-password"></div><div class="field"><label for="newPass">新密码</label><input id="newPass" type="password" minlength="12" required autocomplete="new-password" placeholder="至少 12 个字符"></div><div class="field"><label for="newConfirm">确认新密码</label><input id="newConfirm" type="password" required autocomplete="new-password"></div><p class="error" id="accountError" aria-live="polite"></p><button class="primary">更新账户</button></form></section><section id="aboutTab" hidden><h3>关于存档</h3><p style="margin-top:14px">保存 Discuz 论坛精华帖的主帖与图片，支持 GIF、离线阅读和增量补图。</p><p class="muted">内容来自你添加的论坛，版权归原作者及权利人所有。请在授权范围内保存和使用。</p><p class="muted small">常规抓取只保存首次快照，后续修改不会覆盖；手动补图只处理缺失图片。暂停或移除监控不会删除已有存档。阅读页面只使用本地文件。</p><p class="muted small">单脚本、Python 标准库；诊断信息可通过已登录的只读接口查看。</p><p class="small">作者：<a href="mailto:livingfree2023@outlook.com">livingfree2023@outlook.com</a></p></section></div></dialog>
<dialog id="confirm" class="confirm" aria-labelledby="confirmTitle"><div class="dialog-head"><h2 id="confirmTitle">移除网站？</h2></div><div class="dialog-content"><p id="removeText"></p><div class="notice">已存档的帖子和抓取历史会保留。移除后不再自动监控此网站。</div><div class="row" style="justify-content:flex-end;margin-top:24px"><button id="cancelRemove">取消</button><button class="danger" id="doRemove">移除网站</button></div></div></dialog><dialog id="purgeDialog" class="confirm" aria-labelledby="purgeTitle"><div class="dialog-head"><h2 id="purgeTitle">批量删除存档</h2></div><div class="dialog-content"><p id="purgeText"></p><div class="field"><label for="purgeDays">删除范围</label><select id="purgeDays"><option value="180">180 天以前的帖子</option><option value="90">90 天以前的帖子</option><option value="30">30 天以前的帖子</option><option value="0">全部帖子（0 天）</option></select><p class="help">按发帖时间计算；发帖时间未知时按存档时间。</p></div><p id="purgeCount" class="small" aria-live="polite"></p><div class="notice">删除本地 HTML 后不可撤销。抓取历史保留，不会自动重新下载。</div><p class="error" id="purgeError" aria-live="polite"></p><div class="row" style="justify-content:flex-end;margin-top:24px"><button id="cancelPurge">取消</button><button class="danger" id="doPurge" disabled>删除</button></div></div></dialog><dialog id="failuresDialog" aria-labelledby="failuresTitle"><div class="dialog-head row between"><h2 id="failuresTitle">失败帖子</h2><button id="closeFailures" class="quiet" aria-label="关闭失败列表">✕</button></div><div class="dialog-content"><div id="retryAllWrap"></div><div class="table-wrap"><table><thead><tr><th>标题</th><th>原因</th><th>操作</th></tr></thead><tbody id="failureRows"></tbody></table></div><p id="failureError" class="error" role="alert"></p></div></dialog><dialog id="favoritesDialog" class="favorites-dialog" aria-labelledby="favoritesTitle"><div class="dialog-head row between"><div><h2 id="favoritesTitle">收藏的图片</h2><div class="muted small">收藏图片独立保存，删除原帖或触发磁盘限额清理时均会保留。</div></div><button id="closeFavorites" class="quiet" aria-label="关闭收藏列表">✕</button></div><div class="dialog-content"><div id="favoritesGrid" class="fav-grid"></div><p id="favoritesError" class="error" role="alert"></p><div class="row between pagination"><span class="muted small" id="favShown"></span><div class="row"><button id="favPrev" disabled>上一页</button><span class="small" id="favPageNum">1 / 1</span><button id="favNext" disabled>下一页</button></div></div></div></dialog><dialog id="favLightbox" class="fav-lightbox" aria-label="图片预览"><div class="dialog-head row between"><a id="favLightboxLink" target="_blank" style="color:#a7dcc6;font-size:13px">查看原帖存档</a><button id="closeLightbox" class="quiet" aria-label="关闭预览">✕</button></div><div class="fav-lightbox-body"><img id="favLightboxImg" alt=""></div></dialog><div id="toast" class="toast" role="status" hidden></div>
'''

HUB_JS = r''''use strict';
(() => {
  const $ = id => document.getElementById(id);
  const config = document.body.dataset;
  const prefix = config.prefix || '';
  let csrf = config.csrf || '', sites = [], username = '', editId = null, removeId = null, purgeId = null, purgeSerial = 0;
  let page = 1, count = 0, ascending = false, listRequest = 0, refreshing = false, searchTimer, toastTimer;
  const el = (tag, text, cls) => {const n=document.createElement(tag); if(text!==undefined)n.textContent=text; if(cls)n.className=cls; return n;};
  const message = error => error instanceof Error ? error.message : String(error);
  function notify(text) {$('toast').textContent=text; $('toast').hidden=false; clearTimeout(toastTimer); toastTimer=setTimeout(()=>$('toast').hidden=true,4500);}
  function bytes(value) {let n=Number(value); if(!Number.isFinite(n)||n<0)return '—'; const units=['B','KiB','MiB','GiB','TiB']; let i=0;while(n>=1024&&i<units.length-1){n/=1024;i++;}return (i?n.toFixed(2):String(n))+' '+units[i];}
  function date(value) {if(!value)return '未知'; const parsed=new Date(typeof value==='number'&&value<1e12?value*1000:value);return Number.isNaN(parsed.getTime())?String(value):parsed.toLocaleString('zh-CN',{hour12:false});}
  async function api(path, data) {
    let response;
    try {response=await fetch(prefix+path,{method:data===undefined?'GET':'POST',credentials:'same-origin',cache:'no-store',headers:data===undefined?{'Accept':'application/json'}:{'Content-Type':'application/json','Accept':'application/json'},body:data===undefined?undefined:JSON.stringify({...data,csrf})});}
    catch {throw new Error('网络连接失败，请稍后重试。');}
    let payload;try {payload=await response.json();}catch {payload={};}
    if(!response.ok){if(response.status===401&&config.mode==='home'){location.assign(prefix+'/login');throw new Error('登录已过期。');}throw new Error(payload.error||payload.message||('请求失败（'+response.status+'）'));}
    if(payload.csrf)csrf=payload.csrf;
    return payload;
  }
  async function pending(button, work, errorId) {if(button?.disabled)return; if(button)button.disabled=true; if(errorId)$(errorId).textContent='';try {await work();}catch(error){if(errorId)$(errorId).textContent=message(error);else notify(message(error));}finally{if(button)button.disabled=false;}}
  function authForm(id,path,errorId,read) {$(id).addEventListener('submit',event=>{event.preventDefault();const button=$(id).querySelector('button[type=submit],button:not([type])');pending(button,async()=>{const data=read();if(data.confirm!==undefined&&data.password!==data.confirm)throw new Error('两次输入的密码不一致。');await api(path,data);$(id).reset();location.assign(prefix+'/');},errorId);});}
  if(config.mode==='setup') {if(!$('setupForm'))return;authForm('setupForm','/api/setup','setupError',()=>({username:$('setupUser').value.trim(),password:$('setupPass').value,confirm:$('setupConfirm').value,token:$('setupToken').value.trim()}));return;}
  if(config.mode==='login') {authForm('loginForm','/api/login','loginError',()=>({username:$('loginUser').value.trim(),password:$('loginPass').value}));return;}
  function schedule(site){if(site.plan==='daily')return '每天 '+site.daily_time;const minutes=Number(site.interval_minutes);return minutes%60===0?'每 '+minutes/60+' 小时':'每 '+minutes+' 分钟';}
  function renderSites(){
    const container=$('sites');container.replaceChildren();
    for(const site of sites){
      const card=el('div',undefined,'site'), head=el('div',undefined,'row between');
      head.append(el('span',site.name,'site-name'),el('span',site.running?'抓取中':site.queued?'排队中':site.enabled?'已启用':'已暂停','status'+(site.running||site.queued?' busy':site.enabled?'':' off')));
      card.append(head,el('div',site.url,'site-url'));
      const meta=el('div',undefined,'site-meta');
      [schedule(site),'Cookie '+(site.cookie_set?'已设置':'未设置'),'图片阈值 '+site.min_images+' 张','存档占用 '+(site.archive_disk_bytes==null?'—':bytes(site.archive_disk_bytes))+' / '+(site.disk_limit_bytes?bytes(site.disk_limit_bytes):'不限额')].forEach(text=>meta.append(el('span',text)));
      card.append(meta,el('p',site.enabled?'下次：'+date(site.next_run):'自动抓取已暂停','help site-next'));
      if(site.last_run)card.append(el('p','上次：'+date(typeof site.last_run==='object'?(site.last_run.finished_at||site.last_run.time):site.last_run),'help'));
      const actions=el('div',undefined,'site-actions');
      function action(text,callback,disabled=false,danger=false){const b=el('button',text,danger?'danger':'');b.type='button';b.disabled=disabled;b.addEventListener('click',()=>callback(b));actions.append(b);}
      action('编辑',()=>editSite(site.id));
      action(site.enabled?'暂停':'启用',b=>pending(b,async()=>{await api('/api/sites/save',{id:site.id,name:site.name,url:site.url,cookie:'',clear_cookie:false,enabled:!site.enabled,plan:site.plan,interval_minutes:site.interval_minutes,daily_time:site.daily_time,min_images:site.min_images});await refresh();notify(site.enabled?'已暂停，已有存档保留。':'已启用自动抓取。');}));
      action(site.running?'抓取中':site.queued?'排队中':'立即抓取',b=>run(site.id,b),site.running||site.queued);
      action('批量删除',()=>openPurge(site),false,true);
      action('移除',()=>{removeId=site.id;$('removeText').textContent='停止监控「'+site.name+'」？';$('confirm').showModal();},false,true);
      card.append(actions);container.append(card);
    }
    if(!sites.length)container.append(el('div','尚未添加网站。添加第一个论坛，开始自动存档。','empty'));
  }
  function updateFilter(){const value=$('filter').value;const options=new Map(sites.map(site=>[String(site.id),site.name]));for(const option of $('filter').options){if(option.value&&!options.has(option.value))options.set(option.value,option.textContent);} $('filter').replaceChildren(new Option('全部网站',''));for(const [id,name]of options)$('filter').add(new Option(name,id));$('filter').value=value;}
  function updateStats(state){$('archiveCount').textContent=state.archives??0;$('diskCount').textContent=bytes(typeof state.disk==='object'?state.disk?.bytes:state.disk);$('diskCount').title=state.disk?.errors?'部分目录无法统计，磁盘占用不完整。':'存档及运行状态的实际磁盘占用';$('siteCount').replaceChildren(document.createTextNode(sites.length+' '),el('span','/ '+sites.filter(site=>site.enabled).length+' 个启用','small muted'));$('failed').replaceChildren(document.createTextNode(String(Array.isArray(state.failures)?state.failures.length:(state.failures??0))+' '),el('span','查看 →','small'));if($('favCountBadge'))$('favCountBadge').textContent=String(state.favorites??0);const running=sites.filter(site=>site.running),queued=sites.filter(site=>site.queued&&!site.running);$('runStatus').textContent=[running.length?'正在抓取：'+running.map(site=>site.name).join('、'):'',queued.length?'排队等待：'+queued.map(site=>site.name).join('、'):''].filter(Boolean).join(' · ')||'所有任务空闲';if($('stopCrawl'))$('stopCrawl').hidden=!(running.length||queued.length);$('crawlAll').disabled=!sites.some(site=>site.enabled&&!site.running&&!site.queued);}
  async function refresh(){if(refreshing)return;refreshing=true;try {const [data,state]=await Promise.all([api('/api/sites'),api('/api/hub/state')]);sites=data.sites||[];username=data.username||'';if(!$('hidePostText').disabled)$('hidePostText').checked=Boolean(data.preferences?.hide_post_text);if(data.limits&&document.activeElement!==$('maxPostMiB')&&document.activeElement!==$('maxImageMiB')){$('maxPostMiB').value=Math.round((data.limits.max_post_bytes||268435456)/1048576);$('maxImageMiB').value=Math.round((data.limits.max_image_bytes||33554432)/1048576);}renderSites();updateFilter();updateStats(state);$('pageError').textContent='';}finally{refreshing=false;}}
  async function loadPosts(){const serial=++listRequest;const size=Number($('pageSize').value);const query=new URLSearchParams({page:String(page),size:String(size),sort:ascending?'oldest':'newest',site:$('filter').value,q:$('search').value.trim()});try {const data=await api('/api/archives?'+query);if(serial!==listRequest)return;count=Number(data.count)||0;const pages=Math.max(1,Math.ceil(count/size));if(page>pages){page=pages;return loadPosts();}$('posts').replaceChildren();for(const row of data.rows||[]){const tr=el('tr'),td=el('td'),a=el('a',row.title,'post-title');a.href=prefix+'/post/'+encodeURIComponent(row.id);td.append(a);const atd=el('td',undefined,'muted small');if(row.author){const ab=el('button',row.author,'quiet small');ab.type='button';ab.style.padding='0';ab.title='按作者搜索：'+row.author;ab.addEventListener('click',()=>{$('search').value=row.author;page=1;loadPosts();});atd.append(ab);}else{atd.textContent='未知';}tr.append(td,atd,el('td',row.site||'未知网站','muted small'),el('td',row.published_at||'未知','muted small'),el('td',typeof row.size==='string'?row.size:bytes(row.size),'muted small'));$('posts').append(tr);}if(!(data.rows||[]).length){const td=el('td',$('search').value||$('filter').value?'没有匹配的存档。':'还没有存档。添加网站后，按计划自动保存精华帖。','empty');td.colSpan=5;const tr=el('tr');tr.append(td);$('posts').append(tr);}$('shown').textContent=count?'共 '+count+' 条 · 显示 '+((page-1)*size+1)+'–'+Math.min(page*size,count):'共 0 条';$('pageNumber').textContent=page+' / '+pages;$('previousPage').disabled=page<=1;$('nextPage').disabled=page>=pages;$('pageError').textContent='';}catch(error){$('pageError').textContent=message(error);}}
  function tab(name){for(const n of ['sites','reading','account','about'])$(n+'Tab').hidden=n!==name;document.querySelectorAll('[data-tab]').forEach(b=>b.classList.toggle('active',b.dataset.tab===name));if(name==='sites')backSites();}
  function openSettings(name='sites'){$('accountForm').reset();$('accountName').value=username;$('accountError').textContent='';tab(name);$('settings').showModal();refresh().catch(error=>notify(message(error)));}
  function backSites(){$('siteForm').hidden=true;$('siteList').hidden=false;$('siteCookie').value='';$('siteCookie').type='password';$('showCookie').textContent='显示';}
  function planFields(){const daily=$('plan').value==='daily';$('dailyFields').hidden=!daily;$('intervalFields').hidden=daily;$('interval').disabled=daily;$('dailyTime').required=daily;}
  function editSite(id=null){
    editId=id;const site=sites.find(s=>String(s.id)===String(id));$('siteForm').reset();$('siteError').textContent='';$('siteList').hidden=true;$('siteForm').hidden=false;$('editorTitle').textContent=site?'编辑网站':'添加网站';$('siteName').value=site?.name||'';$('siteUrl').value=site?.url||'';$('siteCookie').value='';$('siteCookie').type='password';$('showCookie').textContent='显示';$('siteCookie').placeholder=site?.cookie_set?'已设置 · 留空保留，输入以替换':'无需登录可留空';$('cookieHelp').textContent=site?.cookie_set?'现有 Cookie 不回显。留空保留，勾选下方可清除。':'仅用于此网站的请求；保存后不会回显。';$('plan').value=site?.plan||'interval';const minutes=Number(site?.interval_minutes||360);$('interval').value=minutes%60===0?minutes/60:minutes;$('unit').value=minutes%60===0?'hour':'minute';$('dailyTime').value=site?.daily_time||'03:00';$('threshold').value=site?.min_images??5;$('siteDiskLimit').value=(site?.disk_limit_bytes||0)/1073741824;$('enabled').checked=site?.enabled??true;$('urlNotice').hidden=!site;$('siteTimezone').textContent=site?.timezone||sites[0]?.timezone||'UTC';$('clearCookieRow')?.remove();if(site?.cookie_set){const label=el('label',undefined,'switch-label small');label.id='clearCookieRow';const checkbox=el('input');checkbox.type='checkbox';checkbox.id='clearCookie';label.append(checkbox,document.createTextNode('清除此网站的 Cookie'));$('cookieHelp').after(label);}planFields();$('siteName').focus();
  }
  async function run(id,button){await pending(button,async()=>{const result=await api('/api/sites/run',{id});notify(result.message||'抓取任务已提交。');await refresh();});}
  $('openSettings').addEventListener('click',()=>openSettings());$('openAbout').addEventListener('click',()=>openSettings('about'));$('closeSettings').addEventListener('click',()=>$('settings').close());$('settings').addEventListener('close',()=>{backSites();$('accountForm').reset();});document.querySelectorAll('[data-tab]').forEach(b=>b.addEventListener('click',()=>tab(b.dataset.tab)));
  $('addSite').addEventListener('click',()=>editSite());$('backSites').addEventListener('click',backSites);$('cancelEdit').addEventListener('click',backSites);$('plan').addEventListener('change',planFields);$('showCookie').addEventListener('click',()=>{const show=$('siteCookie').type==='password';$('siteCookie').type=show?'text':'password';$('showCookie').textContent=show?'隐藏':'显示';});
  $('siteForm').addEventListener('submit',event=>{event.preventDefault();pending($('siteForm').querySelector('button:not([type])'),async()=>{let url;try {url=new URL($('siteUrl').value);if(!['http:','https:'].includes(url.protocol)||url.username||url.password)throw new Error();}catch {throw new Error('请输入不含账号密码的 HTTP 或 HTTPS 地址。');}const data={name:$('siteName').value.trim(),url:url.href,cookie:$('siteCookie').value,clear_cookie:Boolean($('clearCookie')?.checked),enabled:$('enabled').checked,plan:$('plan').value,interval_minutes:Number($('interval').value)*($('unit').value==='hour'?60:1),daily_time:$('dailyTime').value,min_images:Number($('threshold').value),disk_limit_bytes:Math.ceil(Number($('siteDiskLimit').value)*1073741824)};if(editId!==null)data.id=editId;await api('/api/sites/save',data);$('siteCookie').value='';backSites();await refresh();await loadPosts();notify('网站设置已保存。');},'siteError');});
  $('cancelRemove').addEventListener('click',()=>$('confirm').close());$('doRemove').addEventListener('click',()=>pending($('doRemove'),async()=>{await api('/api/sites/delete',{id:removeId});$('confirm').close();await refresh();await loadPosts();notify('监控已移除，已有存档保留。');}));
  $('hidePostText').addEventListener('change',()=>{const box=$('hidePostText'),value=box.checked;pending(box,async()=>{try {const result=await api('/api/preferences',{hide_post_text:value});box.checked=Boolean(result.preferences?.hide_post_text);notify(box.checked?'已隐藏帖子正文文字。':'已显示帖子正文文字。');}catch(error){box.checked=!value;throw error;}},'readingError');});
  $('limitsForm').addEventListener('submit',event=>{event.preventDefault();pending($('limitsForm').querySelector('button'),async()=>{const postMiB=Number($('maxPostMiB').value),imgMiB=Number($('maxImageMiB').value);if(!Number.isInteger(postMiB)||!Number.isInteger(imgMiB))throw new Error('请输入有效的整数 MiB 数值。');if(postMiB<imgMiB)throw new Error('单帖最大体积不能小于单张图片上限。');const result=await api('/api/limits',{max_post_bytes:postMiB*1048576,max_image_bytes:imgMiB*1048576});if(result.limits){$('maxPostMiB').value=Math.round(result.limits.max_post_bytes/1048576);$('maxImageMiB').value=Math.round(result.limits.max_image_bytes/1048576);}notify('抓取体积上限已保存，立即生效。');},'limitsError');});
  function openPurge(site){purgeId=site.id;$('purgeText').textContent='删除「'+site.name+'」的本地存档。';$('purgeDays').value='180';$('purgeError').textContent='';$('purgeDialog').showModal();previewPurge();}
  async function previewPurge(){const serial=++purgeSerial;$('doPurge').disabled=true;$('doPurge').textContent='删除';$('purgeCount').textContent='正在统计…';try {const result=await api('/api/sites/purge',{id:purgeId,days:Number($('purgeDays').value),preview:true});if(serial!==purgeSerial)return;const n=Number(result.matched)||0;$('purgeCount').textContent=n?'将删除 '+n+' 篇存档。':'没有符合条件的存档。';$('doPurge').textContent=n?'删除 '+n+' 篇':'删除';$('doPurge').disabled=!n;}catch(error){if(serial===purgeSerial){$('purgeCount').textContent='';$('purgeError').textContent=message(error);}}}
  $('purgeDays').addEventListener('change',()=>{$('purgeError').textContent='';previewPurge();});$('cancelPurge').addEventListener('click',()=>$('purgeDialog').close());$('purgeDialog').addEventListener('close',()=>{purgeSerial++;});
  $('doPurge').addEventListener('click',()=>pending($('doPurge'),async()=>{const result=await api('/api/sites/purge',{id:purgeId,days:Number($('purgeDays').value)});$('purgeDialog').close();await refresh();await loadPosts();notify('已删除 '+result.deleted+' 篇存档'+(result.failed?'，'+result.failed+' 篇失败，请查看日志':'')+'。');},'purgeError'));
  $('accountForm').addEventListener('submit',event=>{event.preventDefault();pending($('accountForm').querySelector('button'),async()=>{if($('newPass').value!==$('newConfirm').value)throw new Error('两次输入的新密码不一致。');await api('/api/account',{username:$('accountName').value.trim(),current_password:$('currentPass').value,password:$('newPass').value,confirm:$('newConfirm').value});$('accountForm').reset();location.assign(prefix+'/');},'accountError');});
  $('logout').addEventListener('click',()=>pending($('logout'),async()=>{await api('/api/logout',{});location.assign(prefix+'/login');}));
  $('filter').addEventListener('change',()=>{page=1;loadPosts();});$('search').addEventListener('input',()=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>{page=1;loadPosts();},250);});$('sort').addEventListener('click',()=>{ascending=!ascending;page=1;$('sort').textContent='发帖时间 '+(ascending?'↑':'↓');loadPosts();});$('pageSize').addEventListener('change',()=>{page=1;loadPosts();});$('previousPage').addEventListener('click',()=>{if(page>1){page--;loadPosts();}});$('nextPage').addEventListener('click',()=>{page++;loadPosts();});$('crawlAll').addEventListener('click',()=>run('all',$('crawlAll')));$('stopCrawl')?.addEventListener('click',()=>pending($('stopCrawl'),async()=>{const result=await api('/api/sites/stop',{id:'all'});notify(result.message||'已请求中断当前抓取任务。');await refresh();}));
  function retryForm(path,item){const form=el('form');form.method='post';form.action=path.startsWith(prefix+'/')?path:prefix+path;const hidden=el('input');hidden.type='hidden';hidden.name='csrf';hidden.value=csrf;form.append(hidden);const button=el('button',item?'重试':'重试所有','primary');button.type='submit';form.append(button);if(!item)form.addEventListener('submit',event=>{event.preventDefault();pending(button,async()=>{const result=await api('/api/failures/retry-all',{});$('failuresDialog').close();notify(result.message||'全部重试任务已提交。');await refresh();});});return form;}
  $('closeFailures').addEventListener('click',()=>$('failuresDialog').close());$('failed').addEventListener('click',async()=>{$('failuresDialog').showModal();$('failureError').textContent='';$('failureRows').replaceChildren();$('retryAllWrap').replaceChildren();try {const payload=await api('/api/failures');const items=Array.isArray(payload)?payload:payload.items||[];if(items.length)$('retryAllWrap').append(retryForm('/api/failures/retry-all'));for(const item of items){const tr=el('tr'),td=el('td'),link=el('a',item.title,'failure-link');try {const url=new URL(item.url);if(['http:','https:'].includes(url.protocol)){link.href=url.href;link.target='_blank';link.rel='noreferrer noopener';}}catch {}td.append(link);const action=el('td');action.append(retryForm(item.action||(item.kind==='images'?'/api/post/'+encodeURIComponent(item.id)+'/retry-images':'/api/failures/post/'+encodeURIComponent(item.id)+'/retry'),item));tr.append(td,el('td',item.reason),action);$('failureRows').append(tr);}if(!items.length){const td=el('td','没有待重试的帖子。','empty');td.colSpan=3;const tr=el('tr');tr.append(td);$('failureRows').append(tr);}}catch(error){$('failureError').textContent=message(error);}});
  let favPage = 1;
  async function loadFavorites(){
    $('favoritesError').textContent='';
    try {
      const data=await api('/api/favorites?page='+favPage+'&size=60');
      const total=Number(data.count)||0, pages=Math.max(1,Math.ceil(total/60));
      if(favPage>pages){favPage=pages;return loadFavorites();}
      if($('favCountBadge'))$('favCountBadge').textContent=String(total);
      $('favoritesGrid').replaceChildren();
      for(const item of data.items||[]){
        const card=el('div',undefined,'fav-card'), wrap=el('div',undefined,'fav-thumb-wrap');
        const img=el('img'); img.src=item.image_url; img.loading='lazy'; img.alt=item.post_title||'收藏图片';
        img.addEventListener('click',()=>{$('favLightboxImg').src=item.image_url;$('favLightboxLink').href=item.post_url||'#';$('favLightboxLink').hidden=!item.post_url;$('favLightboxLink').textContent=item.post_title?('原帖：'+item.post_title):'查看原帖存档';$('favLightbox').showModal();});
        const rm=el('button','★','fav-card-remove'); rm.type='button'; rm.title='取消收藏'; rm.setAttribute('aria-label','取消收藏');
        rm.addEventListener('click',e=>{e.stopPropagation();pending(rm,async()=>{await api('/api/favorites/delete',{id:item.id});notify('已取消收藏');await loadFavorites();},'favoritesError');});
        wrap.append(img,rm);
        const meta=el('div',undefined,'fav-card-meta');
        if(item.post_url){const a=el('a',item.post_title||'未命名帖子','fav-card-title');a.href=item.post_url;a.title=item.post_title||'';meta.append(a);}
        else{const s=el('span',(item.post_title||'未命名帖子')+(item.post_exists===false?'（原帖已删除）':''),'fav-card-title muted');s.title=item.post_title||'';meta.append(s);}
        meta.append(el('span',[item.site_name,bytes(item.size)].filter(Boolean).join(' · '),'muted'));
        card.append(wrap,meta); $('favoritesGrid').append(card);
      }
      if(!(data.items||[]).length){const empty=el('div','还没有收藏的图片。在帖子页面悬浮图片点击 ☆ 或点击「收藏全部」即可收藏。','empty');empty.style.gridColumn='1/-1';$('favoritesGrid').append(empty);}
      $('favShown').textContent=total?'共 '+total+' 张收藏图片':'共 0 张';
      $('favPageNum').textContent=favPage+' / '+pages;
      $('favPrev').disabled=favPage<=1; $('favNext').disabled=favPage>=pages;
    }catch(error){$('favoritesError').textContent=message(error);}
  }
  $('openFavorites').addEventListener('click',()=>{favPage=1;$('favoritesDialog').showModal();loadFavorites();});
  $('closeFavorites').addEventListener('click',()=>$('favoritesDialog').close());
  $('favPrev').addEventListener('click',()=>{if(favPage>1){favPage--;loadFavorites();}});
  $('favNext').addEventListener('click',()=>{favPage++;loadFavorites();});
  $('closeLightbox').addEventListener('click',()=>$('favLightbox').close());
  $('favLightbox').addEventListener('click',e=>{if(e.target===$('favLightbox'))$('favLightbox').close();});
  if('serviceWorker' in navigator)navigator.serviceWorker.register(prefix+'/sw.js',{scope:prefix+'/'}).catch(()=>{});
  Promise.all([refresh(),loadPosts()]).catch(error=>$('pageError').textContent=message(error));
  setInterval(async()=>{if(document.hidden)return;try {await refresh();if(!sites.some(site=>site.running))await loadPosts();}catch(error){$('pageError').textContent=message(error);}},5000);
})();
'''

def hub_page(prefix, csrf, setup=False, login=False):
    """Authenticated management UI; all live data is supplied by JSON endpoints."""
    mode = 'setup' if setup else 'login' if login else 'home'
    body = HUB_BODY
    for view in ('setup', 'login', 'home'):
        if view == 'home':
            body = body.replace('<main id="home" hidden>', '<main id="home"'+(' hidden' if view != mode else '')+'>')
        else:
            old = '<section id="'+view+'" class="auth"'+(' hidden' if view == 'login' else '')+'>'
            body = body.replace(old, '<section id="'+view+'" class="auth"'+(' hidden' if view != mode else '')+'>')
    esc = lambda value: html.escape(str(value), quote=True)
    title = '首次初始化' if setup else '登录' if login else '你的存档'
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="theme-color" content="#236750"><title>'+title+' · 存档</title>'
            '<link rel="stylesheet" href="'+esc(prefix)+'/hub.css">'
            '<link rel="manifest" href="'+esc(prefix)+'/manifest.webmanifest">'
            '<link rel="icon" href="'+esc(prefix)+'/icon.svg">'
            '<script src="'+esc(prefix)+'/hub.js" defer></script></head>'
            '<body data-mode="'+mode+'" data-prefix="'+esc(prefix)+'" data-csrf="'+esc(csrf)+'"'
            '>'+body+'</body></html>').encode('utf-8')

def make_hub_server(config):
    from http.cookies import SimpleCookie
    hub=Hub(config);prefix=config.web_base_path
    base_config=replace(config,managed=False,web_host='127.0.0.1',web_token_file=None)
    Base=make_web_server(base_config,handler_only=True,shared_disks=hub.disks)
    cookie_name='da_'+hashlib.sha256(prefix.encode()).hexdigest()[:12]

    class Handler(Base):
        def json(self,value,status=200,extra=None):
            self.send_data(json.dumps(value,ensure_ascii=False).encode(),'application/json; charset=utf-8',status,extra)

        def cookie(self,raw,clear=False):
            return cookie_name+'='+raw+'; Path='+prefix+'/; HttpOnly; SameSite=Strict; Max-Age='+('0' if clear else '43200')+('; Secure' if config.secure_cookie else '')

        def get_session(self,create=False):
            try:
                jar=SimpleCookie();jar.load(self.headers.get('Cookie',''))
                raw=jar[cookie_name].value if cookie_name in jar else ''
                session=hub.session(raw)
            except (ValueError,KeyError):raw,session='',None
            extra={}
            if not session and create:
                raw,session=hub.new_session();extra={'Set-Cookie':self.cookie(raw)}
            self.hub_session=session
            return raw,session,extra

        def authenticated(self):
            return bool(getattr(self,'hub_session',None) and self.hub_session['authenticated'])

        def do_HEAD(self):self.do_GET()

        def do_GET(self):
            try:self.hub_get()
            except (ArchiveError,sqlite3.Error,OSError,ValueError) as error:
                LOG.warning('hub_read_failed type=%s',type(error).__name__)
                self.json({'error':'本地数据暂不可用，请查看服务器日志'},503)

        def hub_get(self):
            parts=urlsplit(self.path)
            if prefix and parts.path==prefix:
                return self.send_data(b'','text/plain',308,{'Location':prefix+'/'})
            if prefix and not parts.path.startswith(prefix+'/'):
                return self.send_data(b'Not found','text/plain',404)
            path=parts.path[len(prefix):] if prefix else parts.path
            # Static shell assets are neutral and contain no user data.
            if path=='/hub.css':return self.send_data(HUB_STYLE.encode(),'text/css; charset=utf-8')
            if path=='/hub.js':return self.send_data(HUB_JS.encode(),'text/javascript; charset=utf-8')
            if path in {'/icon.svg','/manifest.webmanifest','/sw.js','/offline'}:
                delegate=object.__new__(Base);delegate.__dict__=self.__dict__;return Base.route(delegate)
            raw,session,extra=self.get_session(create=path in {'/','/login','/setup'})
            if path in {'/','/login','/setup'}:
                ready=hub.initialized()
                if not ready:
                    return self.send_data(hub_page(prefix,session['csrf'],setup=True),extra=extra)
                if path=='/setup':return self.send_data(b'','text/plain',303,dict(extra,Location=prefix+'/'))
                return self.send_data(hub_page(prefix,session['csrf'],login=not self.authenticated()),extra=extra)
            if not self.authenticated():
                if path.startswith('/api/'):return self.json({'error':'请先登录'},401)
                return self.send_data(b'','text/plain',303,{'Location':prefix+'/login'})
            if path=='/api/sites':
                with hub.db() as db:username=db.execute('SELECT username FROM admin').fetchone()[0]
                return self.json(dict(sites=hub.public_sites(),csrf=session['csrf'],username=username,preferences={'hide_post_text':hub.hide_post_text()},limits=hub.size_limits()))
            if path in {'/api/hub/state','/api/debug/state'}:
                state=hub.snapshot();state.pop('rows',None);state.pop('failure_items',None)
                state.update(disk=hub.disks.snapshot(),favorites=hub.favorites.count())
                return self.json(state)
            if path=='/api/favorites':
                q=parse_qs(parts.query)
                try:
                    page=int(q.get('page',['1'])[0]);size=int(q.get('size',['60'])[0])
                    if page<1 or size not in {20,40,60,100}:raise ValueError()
                except ValueError:return self.json({'error':'无效的分页参数'},400)
                total,rows=hub.favorites.list_items(page,size)
                live_ids={row['id'] for row in hub.snapshot()['rows']}
                items=[]
                for r in rows:
                    key=(str(r['site_id'])+'-'+str(r['archive_id'])) if r['site_id'] and r['archive_id'] else ''
                    exists=bool(key and key in live_ids)
                    items.append(dict(r,image_url=prefix+'/api/favorites/'+str(r['id'])+'/image',
                                      post_exists=exists,post_url=(prefix+'/post/'+key) if exists else ''))
                return self.json(dict(count=total,items=items))
            fav_img=re.fullmatch(r'/api/favorites/(\d+)/image',path)
            if fav_img:
                opened=hub.favorites.open_image(int(fav_img[1]))
                if not opened:return self.send_data(b'Not found','text/plain',404)
                fav_row,img_src=opened
                with img_src:
                    length=os.fstat(img_src.fileno()).st_size
                    self.send_headers(200,fav_row['mime'],length,{'Cache-Control':'private, max-age=86400'})
                    if self.command!='HEAD':shutil.copyfileobj(img_src,self.wfile,length=128*1024)
                return
            if path=='/api/failures':return self.json(hub.snapshot()['failure_items'])
            if path=='/api/disk':return self.json(hub.disks.snapshot())
            if path=='/api/archives':
                q=parse_qs(parts.query)
                try:
                    page=int(q.get('page',['1'])[0]);size=int(q.get('size',['20'])[0]);site=q.get('site',[''])[0];search=q.get('q',[''])[0];author_q=q.get('author',[''])[0]
                    if page<1 or size not in {20,50,100} or len(search)>200 or len(author_q)>200:raise ValueError()
                    rows=hub.snapshot()['rows']
                    sf=search.casefold();af=author_q.casefold()
                    rows=[r for r in rows if (not site or str(r['site_id'])==site)
                          and (not sf or sf in r['title'].casefold() or sf in (r.get('author') or '').casefold())
                          and (not af or af in (r.get('author') or '').casefold())]
                    sort=q.get('sort',['newest'])[0]
                    if sort not in {'newest','oldest','published_desc','published_asc','archived_desc'}:raise ValueError()
                    ascending=sort in {'oldest','published_asc'}
                    if sort=='archived_desc':rows.sort(key=lambda r:(r['archived_at'],r['id']),reverse=True)
                    else:
                        known=[r for r in rows if r['published_at']];unknown=[r for r in rows if not r['published_at']]
                        known.sort(key=lambda r:(r['published_at'],r['id']),reverse=not ascending);rows=known+unknown
                    return self.json(dict(count=len(rows),rows=rows[(page-1)*size:page*size]))
                except ValueError:return self.json({'error':'无效的列表选项'},400)
            return self.delegate(path,parts.query,False)

        def delegate(self,path,query,post):
            match=re.fullmatch(r'/post/(\d+)-(\d+)(/delete)?',path)
            if match:path='/s/'+match[1]+'/post/'+match[2]+(match[3] or '')
            match=re.fullmatch(r'/s/(\d+)(/.*)',path)
            if not match:return self.send_data(b'Not found','text/plain',404)
            site=hub.site(int(match[1]));c=hub.site_config(site)
            if match[2]=='/':return self.send_data(b'','text/plain',303,{'Location':prefix+'/?site='+str(site['id'])})
            if not c.db_path.exists():return self.send_data(b'Archive not found','text/plain',404)
            handler=make_web_server(c,handler_only=True,session_csrf=self.hub_session['csrf'],shared_disks=hub.disks,shared_manual=HubManual(hub,site['id']),hide_text=not post and hub.hide_post_text(),shared_favorites=hub.favorites,site_id=site['id'],site_name=site['name'])
            self.path=c.web_base_path+match[2]+('?' + query if query else '')
            delegate=object.__new__(handler);delegate.__dict__=self.__dict__
            if not post:return handler.route(delegate)
            result=handler.do_POST(delegate)
            deleted=re.fullmatch(r'/api/post/(\d+)/delete',match[2])
            if deleted:
                try:
                    with readonly_db(c) as db:
                        if archive_deleted(db,int(deleted[1])):hub.hide_rows(site['id'],[int(deleted[1])])
                except (ArchiveError,sqlite3.Error):pass
            return result

        def do_POST(self):
            self.close_connection=True
            try:self.hub_post()
            except ArchiveError as error:self.json({'error':str(error)},400)
            except (sqlite3.Error,OSError,ValueError,TypeError):
                LOG.warning('hub_write_failed');self.json({'error':'操作未完成，请检查输入或服务器日志'},503)

        def hub_post(self):
            if prefix and not self.path.startswith(prefix+'/'):return self.json({'error':'Not found'},404)
            path=self.path[len(prefix):] if prefix else self.path
            raw,session,_=self.get_session()
            public=path in {'/api/setup','/api/login'}
            if not session or (not public and not session['authenticated']):return self.json({'error':'请先登录'},401)
            origin=self.headers.get('Origin')
            try:
                parsed=urlsplit(origin) if origin else None
                valid=not parsed or parsed.scheme in {'http','https'} and parsed.netloc==self.headers.get('Host') and not parsed.path and not parsed.query and not parsed.fragment and not parsed.username
            except ValueError:valid=False
            if not valid or self.headers.get('Sec-Fetch-Site','') not in {'','same-origin','none'}:return self.json({'error':'请求来源不允许'},403)
            if path.startswith('/s/'):
                return self.delegate(path,'',True)
            if self.headers.get('Transfer-Encoding'):return self.json({'error':'不支持分块请求'},400)
            try:length=int(self.headers.get('Content-Length','-1'))
            except ValueError:length=-1
            if not 0<length<=32768 or self.headers.get('Content-Type','').split(';')[0]!='application/json':return self.json({'error':'请求格式或大小错误'},400)
            self.connection.settimeout(5)
            try:
                body=self.rfile.read(length)
                if len(body)!=length:raise ValueError()
                values=json.loads(body.decode('utf-8'))
                if not isinstance(values,dict):raise ValueError()
            except (ValueError,UnicodeError,OSError):return self.json({'error':'无效 JSON'},400)
            csrf=values.get('csrf','')
            if not isinstance(csrf,str) or not hmac.compare_digest(csrf.encode(),session['csrf'].encode()):return self.json({'error':'会话验证已失效，请刷新页面'},403)
            if path=='/api/setup':
                hub.create_admin(values.get('token',''),values.get('username'),values.get('password'),values.get('confirm'))
                raw,new=hub.new_session(True)
                return self.json({'ok':True,'csrf':new['csrf']},extra={'Set-Cookie':self.cookie(raw)})
            if path=='/api/login':
                raw,new=hub.login(values.get('username'),values.get('password'),self.client_address[0],session['hash'])
                return self.json({'ok':True,'csrf':new['csrf']},extra={'Set-Cookie':self.cookie(raw)})
            if path=='/api/logout':
                with hub.db() as db:db.execute('DELETE FROM sessions WHERE hash=?',(session['hash'],))
                return self.json({'ok':True},extra={'Set-Cookie':self.cookie('',True)})
            if path=='/api/account':
                hub.update_account(session['hash'],values.get('username'),values.get('current_password'),values.get('password'),values.get('confirm'))
                return self.json({'ok':True,'csrf':hub.session(raw)['csrf']})
            if path=='/api/preferences':
                hub.set_hide_post_text(values.get('hide_post_text'))
                return self.json({'ok':True,'preferences':{'hide_post_text':hub.hide_post_text()}})
            if path=='/api/limits':
                limits=hub.set_size_limits(values.get('max_post_bytes'),values.get('max_image_bytes'))
                return self.json({'ok':True,'limits':limits})
            if path=='/api/favorites/delete':
                fav_id=values.get('id')
                if type(fav_id)is not int or fav_id<1:raise ArchiveError('无效的收藏 ID')
                removed=hub.favorites.remove_by_id(fav_id)
                if removed:hub.disks.refresh()
                return self.json({'ok':True,'removed':removed,'count':hub.favorites.count()})
            if path=='/api/sites/save':return self.json({'ok':True,'id':hub.save_site(values)})
            if path=='/api/sites/delete':
                hub.remove_site(values.get('id'));return self.json({'ok':True})
            if path=='/api/sites/purge':
                result=hub.purge_site(values.get('id'),values.get('days'),values.get('preview',False))
                return self.json(dict(result,ok=True))
            if path=='/api/sites/stop':
                result=hub.stop_tasks(values.get('id','all'))
                active=len(result['stopped'])+result['cleared_queue']
                result['message']='已发送中断请求，正在停止当前抓取…' if active else '当前没有运行中或排队中的抓取任务。'
                return self.json(result)
            if path in {'/api/sites/run','/api/failures/retry-all'}:
                target=values.get('id','all');accepted=[];busy=[]
                if target!='all' and (type(target)is not int or target<1):raise ArchiveError('无效的网站 ID')
                sites=hub.sites() if target=='all' else [hub.site(target)]
                for site in sites:
                    if target=='all' and (not site['enabled'] or site['removed']):continue
                    try:
                        if path=='/api/failures/retry-all':
                            c=hub.site_config(site)
                            if not c.db_path.exists():continue
                            with readonly_db(c) as db:items=failure_items(db,c)
                            if not items:continue
                            hub.enqueue(site['id'],'failures',items=items) if target=='all' else hub.start(site['id'],'failures',items=items)
                        elif target=='all':hub.enqueue(site['id'])
                        else:hub.start(site['id'])
                        accepted.append(site['id'])
                    except ArchiveError:busy.append(site['id'])
                return self.json({'ok':bool(accepted),'accepted':accepted,'busy':busy,'message':f'已提交 {len(accepted)} 个网站任务'+(f'，{len(busy)} 个忙碌或冲突未提交' if busy else ''),'error':'部分任务忙碌，请稍后重试' if busy else '没有可执行的任务'},202 if accepted else 409)
            return self.json({'error':'Not found'},404)

    class Server(ThreadingHTTPServer):
        daemon_threads=True;allow_reuse_address=True
        if ':' in config.web_host:address_family=socket.AF_INET6
        def server_close(self):
            hub.close();super().server_close()
    try:server=Server((config.web_host,config.web_port),Handler)
    except BaseException:hub.close();raise
    server.hub=hub
    hub.background()
    return server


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
                run_user: str, calendar: str, web_enabled: bool, managed: bool = False) -> dict[str, str]:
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
    if managed:
        files.pop('discuz-archive.timer')
        files['discuz-archive.service'] = (f'{UNIT_MARKER}\n[Unit]\nDescription=Discuz multi-site scheduler\nWants=network-online.target\nAfter=network-online.target\n\n[Service]\nType=exec\n'+common+f'ExecStart={command} \"--scheduler\"\nRestart=on-failure\nRestartSec=5s\n\n[Install]\nWantedBy=multi-user.target\n')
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
                                               config.schedule, config.web_enabled, getattr(config,'managed',False))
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
            _systemctl('disable', '--now', 'discuz-archive.service')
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
        result = subprocess.run([analyze, 'calendar', config.schedule], capture_output=True, timeout=15) if not getattr(config,'managed',False) else None
        if result and result.returncode:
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
    if getattr(config,'managed',False):
        if 'discuz-archive.timer' in existing:
            _systemctl('disable','discuz-archive.timer')
            existing['discuz-archive.timer'].unlink()
            _systemctl('daemon-reload')
        _systemctl('enable','--now','discuz-archive.service')
    else:
        _systemctl('enable', '--now', 'discuz-archive.timer')
        _systemctl('restart', 'discuz-archive.timer')
    if config.web_enabled:
        _systemctl('enable', '--now', 'discuz-archive-web.service')
    print(f'Installed '+('multi-site scheduler and reader' if getattr(config,'managed',False) else 'daily archive timer and optional reader')+f' as {user}.')


if __name__ == "__main__":
    raise SystemExit(main())
