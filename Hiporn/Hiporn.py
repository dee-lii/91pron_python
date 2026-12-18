#!/usr/bin/env python3
"""Hiporn crawler.v3: conservative, offline-testable tag crawler.

The live target currently returns Cloudflare HTTP 403 responses.  This worker
therefore only parses ordinary HTML and never attempts to bypass a challenge.
"""

CRAWLER_NAME = "Hiporn"
CRAWLER_PROTOCOL = "crawler.v3"
CRAWLER_FEEDS = '[{"id":"tag","label":"标签","default":true}]'

import argparse
import copy
import datetime
import html
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
import unicodedata
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from urllib3.util import Timeout

BASE_URL = "https://hiporn.net"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")
ERROR_CODES = {"not_found", "parse_failed", "auth_required", "rate_limited", "source_unavailable"}
MAX_BODY = 8 * 1024 * 1024
MAX_HTML_MARKERS = 20000
MAX_OUTPUT_LINE = 1024 * 1024
MAX_OUTPUT = 64 * 1024 * 1024
REQUEST_INTERVAL = 0.25


INVISIBLE_CHARS_RE = re.compile(r"[\u200b-\u200f\ufeff\ufe00-\ufe0f\U000e0100-\U000e01ef]")


def clean_text(value):
    return INVISIBLE_CHARS_RE.sub("", str(value or "")).strip()


def utf8_prefix(value, maximum):
    return clean_text(value).encode("utf-8")[:maximum].decode("utf-8", errors="ignore")


def identifier(value, name, maximum=512):
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value.encode("utf-8")) > maximum
            or any(unicodedata.category(char) == "Cc" for char in value)):
        raise ValueError(name + " must be a nonempty bounded identifier")
    return value


def tag_value(value):
    if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 512:
        raise ValueError("config.tag must be a nonempty string of at most 512 UTF-8 bytes")
    if any(unicodedata.category(char) == "Cc" for char in value):
        raise ValueError("config.tag must not contain control characters")
    return value


def http_url(value):
    if not isinstance(value, str) or len(value.encode("utf-8")) > 8192:
        raise ValueError("invalid HTTP(S) URL")
    parsed = urlparse(value)
    if (parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or any(char.isspace() or unicodedata.category(char) == "Cc" for char in value)):
        raise ValueError("invalid HTTP(S) URL")
    parsed.port
    return value


def protocol_headers(headers):
    if not isinstance(headers, dict) or len(headers) > 32:
        raise ValueError("headers must be an object with at most 32 entries")
    clean = {}
    forbidden = {"cookie", "authorization", "proxy-authorization", "x-api-key", "x-auth-token"}
    for name, value in headers.items():
        if (not isinstance(name, str) or len(name.encode("utf-8")) > 256
                or not re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", name)
                or name.lower() in forbidden
                or not isinstance(value, str) or len(value.encode("utf-8")) > 8192
                or any(char in value for char in "\r\n\0")):
            raise ValueError("invalid public HTTP header")
        clean[name] = value
    return clean


class ProtocolError(Exception):
    def __init__(self, scope, code, message, retryable=False, retry_after_seconds=None):
        super().__init__(message)
        if scope not in {"item", "source"} or code not in ERROR_CODES:
            raise ValueError("invalid protocol error")
        self.fields = {"scope": scope, "code": code,
                       "message": utf8_prefix(message, 8192) or "操作失败",
                       "retryable": bool(retryable)}
        if retry_after_seconds is not None:
            self.fields["retry_after_seconds"] = max(0, min(86400, int(retry_after_seconds)))


SourceError = ProtocolError


def retry_after(value):
    if not value:
        return None
    try:
        return max(0, min(86400, int(value)))
    except (TypeError, ValueError):
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=datetime.timezone.utc)
            return max(0, min(86400, int((when - datetime.datetime.now(datetime.timezone.utc)).total_seconds())))
        except (TypeError, ValueError, OverflowError):
            return None


class CommandDeadline:
    def __init__(self, deadline_at, scope):
        if not isinstance(deadline_at, str):
            raise ValueError("deadline_at must be a timezone-aware string")
        try:
            deadline = datetime.datetime.fromisoformat(deadline_at.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError("invalid deadline_at") from error
        if deadline.tzinfo is None or deadline.utcoffset() is None:
            raise ValueError("deadline_at must include a timezone")
        self.end = time.monotonic() + (deadline - datetime.datetime.now(datetime.timezone.utc)).total_seconds() - 0.05
        self.scope = scope
        self.cancelled = threading.Event()

    def remaining(self):
        seconds = self.end - time.monotonic()
        if self.cancelled.is_set() or seconds <= 0:
            raise ProtocolError(self.scope, "source_unavailable", "操作截止时间已到", True)
        return seconds

    def timeout(self, cap=30):
        total = min(float(cap), self.remaining())
        return Timeout(connect=min(10.0, total), read=total, total=total)


def url_origin(value):
    parsed = urlparse(http_url(value))
    return parsed.scheme.lower(), parsed.hostname.lower(), parsed.port or (443 if parsed.scheme.lower() == "https" else 80)


def parse_duration(value):
    text = str(value or "").strip()
    if re.fullmatch(r"[0-9]+(?::[0-5][0-9]){1,2}", text):
        total = 0
        for part in text.split(":"):
            total = total * 60 + int(part)
        return total if total <= 604800 else None
    match = re.fullmatch(r"(?:PT)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?", text, re.I)
    if match and any(match.groups()):
        total = int(match.group(1) or 0) * 3600 + int(match.group(2) or 0) * 60 + int(match.group(3) or 0)
        return total if total <= 604800 else None
    if text.isdigit():
        total = int(text)
        return total if total <= 604800 else None
    return None


def validate_job(job):
    if not isinstance(job, dict):
        raise ValueError("job must be an object")
    if job.get("protocol") != CRAWLER_PROTOCOL:
        raise ValueError("unsupported protocol")
    for field in ("task_id", "crawler_id"):
        identifier(job.get(field), field)
    feeds = {entry["id"] for entry in json.loads(CRAWLER_FEEDS)}
    if job.get("feed_id") not in feeds:
        raise ValueError("unsupported feed_id")
    if not isinstance(job.get("work_dir"), str) or not os.path.isabs(job["work_dir"]):
        raise ValueError("work_dir must be an absolute path")
    for field in ("config", "network"):
        if field not in job:
            job[field] = {}
        if not isinstance(job[field], dict):
            raise ValueError(field + " must be an object")
    proxy = job["network"].get("proxy_url")
    if proxy is not None and (not isinstance(proxy, str) or not proxy.strip()
                              or len(proxy.encode("utf-8")) > 8192
                              or any(char in proxy for char in "\r\n\0")):
        raise ValueError("network.proxy_url must be a nonempty string")
    return job


def load_object(text):
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError("duplicate JSON key: " + key)
            result[key] = value
        return result
    def constant(value):
        raise ValueError("invalid JSON constant: " + value)
    result = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    if not isinstance(result, dict):
        raise ValueError("JSON value must be an object")
    return result


def run_before_deadline(operation, deadline, launched=None):
    outcomes = queue.Queue(maxsize=1)

    def execute():
        try:
            outcomes.put((operation(), None))
        except Exception as error:
            outcomes.put((None, error))

    deadline.remaining()
    threading.Thread(target=execute, daemon=True).start()
    if launched is not None:
        launched.set()
    try:
        value, error = outcomes.get(timeout=deadline.remaining())
    except queue.Empty:
        deadline.cancelled.set()
        raise ProtocolError(deadline.scope, "source_unavailable", "操作截止时间已到", True)
    deadline.remaining()
    if error is not None:
        raise error
    return value


class CrawlerV3:
    def __init__(self, job):
        self.job = validate_job(job)
        self.config = job["config"]
        self.feed_id = job["feed_id"]
        self.base_url = http_url(self.config.get("base_url", BASE_URL)).rstrip("/")
        parsed = urlparse(self.base_url)
        if parsed.path or parsed.params or parsed.query or parsed.fragment:
            raise ValueError("config.base_url must be an HTTP(S) origin")
        self.origin = url_origin(self.base_url)
        self.tag = tag_value(self.config.get("tag", "对白"))
        self.media_headers = self._download_headers("media_headers")
        self.thumbnail_headers = self._download_headers("thumbnail_headers")
        self.pages, self.rows, self.page_urls = {}, {}, {}
        self._operation_lock = threading.Lock()
        self._rate_lock = threading.Lock()
        self._rate_time = [0.0]
        self._prepared_line = None

    def _download_headers(self, name):
        headers = {"User-Agent": USER_AGENT}
        overrides = protocol_headers(self.config.get(name, {}))
        for key, value in overrides.items():
            headers = {old: old_value for old, old_value in headers.items() if old.lower() != key.lower()}
            headers[key] = value
        return protocol_headers(headers)

    def close(self):
        pass

    def _same_origin(self, url):
        return url_origin(url) == self.origin

    def _request(self, url, deadline, scope, preserve_path=False):
        url = http_url(url)
        if not self._same_origin(url):
            raise ValueError("source requests must stay on config.base_url")
        original_path = urlparse(url).path.rstrip("/") or "/"
        original_native = self._native_from_url(url) if preserve_path else None
        with self._rate_lock:
            deadline.remaining()
            delay = REQUEST_INTERVAL - (time.monotonic() - self._rate_time[0])
            if delay > 0:
                if deadline.remaining() <= delay + 0.01:
                    raise ProtocolError(scope, "source_unavailable", "截止时间不足以等待请求间隔", True)
                if deadline.cancelled.wait(delay):
                    deadline.remaining()
            deadline.remaining()
            self._rate_time[0] = time.monotonic()
        return run_before_deadline(
            lambda: self._fetch(url, deadline, scope, original_path if preserve_path else None, original_native),
            deadline,
        )

    def _fetch(self, url, deadline, scope, preserve_path=None, preserve_native=None):
        current, visited = url, set()
        with requests.Session() as session:
            session.mount("http://", requests.adapters.HTTPAdapter(max_retries=0))
            session.mount("https://", requests.adapters.HTTPAdapter(max_retries=0))
            session.headers.update({"User-Agent": USER_AGENT, "Accept": "text/html", "Accept-Language": "zh-CN,zh;q=0.9"})
            proxy = self.job["network"].get("proxy_url")
            if proxy:
                session.trust_env = False
                session.proxies.update({"http": proxy, "https": proxy})
            for _ in range(10):
                deadline.remaining()
                if current in visited:
                    raise ProtocolError(scope, "source_unavailable", "源站重定向循环", True)
                visited.add(current)
                try:
                    with session.get(current, timeout=deadline.timeout(), allow_redirects=False, stream=True) as response:
                        deadline.remaining()
                        status = response.status_code
                        if status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location:
                                raise ProtocolError(scope, "parse_failed", "重定向缺少 Location")
                            target = http_url(urljoin(current, location))
                            if not self._same_origin(target):
                                raise ProtocolError(scope, "parse_failed", "重定向离开源站")
                            if preserve_path is not None:
                                target_path = urlparse(target).path.rstrip("/") or "/"
                                target_native = self._native_from_url(target)
                                same_native = preserve_native is not None and target_native == preserve_native
                                if target_path != preserve_path and not same_native:
                                    raise ProtocolError(scope, "parse_failed", "重定向改变了内容地址")
                            current = target
                            continue
                        if status >= 400:
                            code = {401: "auth_required", 403: "auth_required", 404: "not_found", 410: "not_found", 429: "rate_limited"}.get(status, "source_unavailable")
                            error_scope = "source" if code in {"auth_required", "rate_limited"} else scope
                            retryable = code in {"rate_limited", "source_unavailable"}
                            raise ProtocolError(error_scope, code, "源站返回 HTTP %d" % status, retryable,
                                                retry_after(response.headers.get("Retry-After")) if retryable else None)
                        chunks, size = [], 0
                        for chunk in response.iter_content(65536):
                            deadline.remaining()
                            size += len(chunk)
                            if size > MAX_BODY:
                                raise ProtocolError(scope, "parse_failed", "源站响应超过 8 MiB")
                            chunks.append(chunk)
                        return b"".join(chunks).decode("utf-8", errors="replace")
                except requests.RequestException as error:
                    raise ProtocolError(scope, "source_unavailable", "源站网络请求失败", True) from error
        raise ProtocolError(scope, "source_unavailable", "源站重定向过多", True)

    def _encoded_tag(self):
        return quote(self.tag, safe="")

    def _page_url(self, page):
        if page == 1:
            return self.base_url + "/tag/" + self._encoded_tag() + "/"
        return self.base_url + "/tag/" + self._encoded_tag() + "/page/%d/" % page

    def _listing_page_number(self, value):
        url = http_url(value)
        parsed = urlparse(url)
        if not self._same_origin(url) or parsed.params or parsed.fragment:
            raise ValueError("pagination link must stay on the same site")
        encoded = re.escape(self._encoded_tag())
        first = r"/tag/" + encoded + r"/?"
        paged = r"/tag/" + encoded + r"/page/([1-9][0-9]*)/?"
        if re.fullmatch(first, parsed.path):
            return 1
        match = re.fullmatch(paged, parsed.path)
        if match:
            return int(match.group(1))
        # Compare decoded paths as a compatibility concession for test fixtures
        # and servers that normalize percent escapes in Location headers.
        decoded = unquote(parsed.path)
        wanted = "/tag/" + self.tag
        if decoded.rstrip("/") == wanted:
            return 1
        match = re.fullmatch(re.escape(wanted) + r"/page/([1-9][0-9]*)/?", decoded)
        if match:
            return int(match.group(1))
        raise ValueError("pagination link is not this tag")

    @staticmethod
    def _is_cloudflare(text):
        lowered = text.lower()
        markers = ("just a moment...", "verify you are human", "cf-chl-", "cloudflare ray id",
                   "enable javascript and cookies to continue", "attention required")
        return any(marker in lowered for marker in markers)

    def _parse_html(self, text, scope):
        if len(text.encode("utf-8")) > MAX_BODY or text.count("<") > MAX_HTML_MARKERS:
            raise ProtocolError(scope, "parse_failed", "HTML 结构过于复杂或响应过大")
        if self._is_cloudflare(text):
            raise ProtocolError(scope, "parse_failed", "检测到 Cloudflare 挑战页面")
        return BeautifulSoup(text, "html.parser")

    @staticmethod
    def _clean_url(value, page_url):
        if not value:
            return ""
        value = html.unescape(str(value).strip().strip("'\""))
        if not value or value.startswith(("data:", "javascript:", "#")):
            return ""
        try:
            return http_url(urljoin(page_url, value))
        except ValueError:
            return ""

    def _native_from_url(self, value):
        url = http_url(value)
        parsed = urlparse(url)
        if not self._same_origin(url) or parsed.params or parsed.query or parsed.fragment:
            return None
        path = unquote(parsed.path).rstrip("/")
        if not path:
            return None
        last = path.rsplit("/", 1)[-1]
        last = re.sub(r"\.(?:html?|php)$", "", last, flags=re.I)
        normalized_path = path.rsplit("/", 1)[0] + "/" + last if "/" in path else last
        patterns = [r"^/video/([0-9]{1,32})(?:-[A-Za-z0-9][A-Za-z0-9._~-]{0,255})?$",
                    r"^(?:video|watch|post|p)[-_]([A-Za-z0-9][A-Za-z0-9._~-]{0,255})$",
                    r"^/(?:watch|post|p)/([A-Za-z0-9][A-Za-z0-9._~-]{0,255})$"]
        for pattern in patterns:
            for candidate in (last, normalized_path):
                match = re.fullmatch(pattern, candidate)
                if match:
                    return match.group(1)
        if re.fullmatch(r"[0-9]{1,32}", last) and path.count("/") == 1:
            return last
        return None

    def _card_link(self, card, page_url):
        href = card.get("href") if card.name == "a" else None
        candidates = ([href] if href else []) + [node.get("href") for node in card.select("a[href]")]
        for raw in candidates:
            target = self._clean_url(raw, page_url)
            if not target:
                continue
            native = self._native_from_url(target)
            if native:
                return native, target
        return None, None

    @staticmethod
    def _first_text(node, selectors):
        for selector in selectors:
            found = node.select_one(selector)
            if found:
                value = found.get("content") if found.name == "meta" else found.get_text(" ", strip=True)
                cleaned = clean_text(value)
                if cleaned:
                    return cleaned
        return ""

    def _thumbnail(self, node, page_url):
        image = node.select_one("img[data-original], img[data-src], img[data-lazy-src], img[src]")
        raw = ""
        if image:
            for key in ("data-original", "data-src", "data-lazy-src", "src"):
                candidate = (image.get(key) or "").strip()
                if candidate and not candidate.startswith("data:") and not candidate.endswith(("/notfound.jpg", "/notfound.png")):
                    raw = candidate
                    break
        if not raw:
            styled = node.select_one("[style*='background']")
            if styled:
                match = re.search(r"url\(\s*(?:'([^']+)'|\"([^\"]+)\"|([^)]*))\s*\)", styled.get("style", ""), re.I)
                if match:
                    raw = next((item for item in match.groups() if item), "").strip()
        return self._clean_url(raw, page_url)

    def _parse_listing(self, text, page, page_url):
        soup = self._parse_html(text, "source")
        canonical = soup.select_one("link[rel='canonical'][href]")
        if canonical:
            try:
                if self._listing_page_number(urljoin(page_url, canonical["href"])) != page:
                    raise ValueError("listing canonical URL does not match cursor")
            except ValueError as error:
                raise ProtocolError("source", "parse_failed", str(error)) from error
        next_page, next_url = self._pagination(soup, page, page_url)
        selectors = ("article", ".video-card", ".video-item", ".post-item", ".post", ".video", ".movie-item", ".item")
        cards = []
        seen_nodes = set()
        for selector in selectors:
            for card in soup.select(selector):
                marker = id(card)
                if marker not in seen_nodes:
                    seen_nodes.add(marker)
                    cards.append(card)
        if not cards:
            containers = soup.select(".video-list, .video-grid, .posts, .listing, .archive, main")
            for container in containers:
                for link in container.select("a[href]"):
                    if self._native_from_url(self._clean_url(link.get("href"), page_url) or ""):
                        cards.append(link)
        recognized = bool(cards or soup.select_one(".hiporn-page, .hiporn-video-grid, .hiporn-empty, .video-list, .video-grid, .posts, .listing, .archive, main, article, ul.pagination, nav.pagination"))
        if not recognized:
            raise ProtocolError("source", "parse_failed", "无法识别列表页结构")
        rows, native_seen = [], set()
        for card in cards:
            native, detail_url = self._card_link(card, page_url)
            if not native or native in native_seen:
                continue
            native_seen.add(native)
            title = self._first_text(card, (".hiporn-video-card-title", ".title", ".video-title", ".entry-title", ".post-title", "h1", "h2", "h3", "[itemprop='name']"))
            if not title and card.name == "a":
                title = card.get("title", "") or card.get_text(" ", strip=True)
            duration_node = card.select_one(".hiporn-video-card-duration, .duration, .video-duration, [itemprop='duration'], time")
            author = self._first_text(card, (".hiporn-list-card-author", ".author", ".video-author", "[itemprop='author']", ".metadata .user"))
            rows.append({"id": identifier(native, "source_id", 256), "detail_url": detail_url,
                         "title": utf8_prefix(title, 4096), "thumbnail_url": self._thumbnail(card, page_url),
                         "duration_seconds": parse_duration(duration_node.get("content") if duration_node and duration_node.name == "meta" else duration_node.get_text(" ", strip=True) if duration_node else ""),
                         "author": utf8_prefix(author, 1024)})
        if cards and not rows:
            raise ProtocolError("source", "parse_failed", "无法识别列表候选")
        return rows, next_page, next_url

    def _pagination(self, soup, page, page_url):
        explicit = []
        for selector in ("a[rel~='next'][href]", ".next a[href]", "a.next[href]", ".nav-next a[href]"):
            explicit.extend(soup.select(selector))
        if not explicit:
            for link in soup.select("a[href]"):
                text = link.get_text(" ", strip=True).lower()
                if text in {"next", "下一页", "下页", "older", "›", "»", "→", "下一頁"}:
                    explicit.append(link)
        links = explicit if explicit else soup.select(".pagination a[href], nav.pagination a[href]")
        targets = []
        for link in links:
            try:
                target = http_url(urljoin(page_url, link["href"]))
                number = self._listing_page_number(target)
                if number > page:
                    targets.append((number, target))
            except ValueError as error:
                if explicit:
                    raise ProtocolError("source", "parse_failed", str(error)) from error
        if not targets:
            return None, None
        # Explicit next links are authoritative. With numbered pagination,
        # select the nearest future page and leave later links for subsequent calls.
        return min(targets, key=lambda item: item[0])

    def _execute(self, command, scope, kind, operation):
        deadline = CommandDeadline(command.get("deadline_at"), scope)
        deadline.remaining()
        if not self._operation_lock.acquire(timeout=deadline.remaining()):
            deadline.remaining()
            raise ProtocolError(scope, "source_unavailable", "上一操作尚未结束", True)
        finished = threading.Event()
        released = threading.Lock()
        released_flag = [False]

        def release_once():
            with released:
                if not released_flag[0]:
                    released_flag[0] = True
                    self._operation_lock.release()

        def transaction():
            try:
                isolated = copy.copy(self)
                isolated.pages, isolated.rows, isolated.page_urls = dict(self.pages), dict(self.rows), dict(self.page_urls)
                result = operation(isolated, command, deadline)
                response = {"type": kind, "request_id": command.get("request_id", "invalid-request"), **result}
                line = json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
                size = len(line.encode("utf-8"))
                if size > MAX_OUTPUT_LINE:
                    raise ValueError("protocol response exceeds 1 MiB")
                deadline.remaining()
                return result, line, size, isolated
            finally:
                finished.set()
                if deadline.cancelled.is_set():
                    release_once()

        launched = threading.Event()
        try:
            result, line, size, isolated = run_before_deadline(transaction, deadline, launched)
            self.pages, self.rows, self.page_urls = isolated.pages, isolated.rows, isolated.page_urls
            self._prepared_line = (line, size)
            return result
        finally:
            deadline.cancelled.set()
            if finished.is_set() or not launched.is_set():
                release_once()

    def discover(self, command):
        return self._execute(command, "source", "page", CrawlerV3._discover)

    def _discover(self, command, deadline):
        for field in ("cursor", "limit", "deadline_at"):
            if field not in command:
                raise ValueError("discover requires cursor, limit and deadline_at")
        limit = command["limit"]
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer from 1 to 100")
        cursor = command["cursor"]
        if cursor is None:
            page, offset = 1, 0
        else:
            cursor = identifier(cursor, "cursor")
            match = re.fullmatch(r"page:([1-9][0-9]*):(0|[1-9][0-9]*)", cursor)
            if not match:
                raise ValueError("invalid cursor")
            page, offset = map(int, match.groups())
        if page not in self.pages:
            page_url = self.page_urls.get(page, self._page_url(page))
            rows, next_page, next_url = self._parse_listing(self._request(page_url, deadline, "source"), page, page_url)
            previous = {key for number, state in self.pages.items() if number < page for key in state["source_ids"]}
            items, local = [], set()
            for row in rows:
                native = row["id"]
                if native not in previous and native not in local:
                    items.append({"discovery_key": identifier("video:" + native, "discovery_key"),
                                  "source_id": native, "locator": {"id": native, "detail_url": row["detail_url"]}})
                local.add(native)
            if next_page is not None:
                old = self.page_urls.get(next_page)
                if old is not None and old != next_url:
                    raise ProtocolError("source", "parse_failed", "下一页地址发生冲突")
                self.page_urls[next_page] = next_url
            for row in rows:
                self.rows.setdefault(row["id"], row)
            self.pages[page] = {"items": items, "source_ids": local, "next_page": next_page}
        state = self.pages[page]
        if offset > len(state["items"]):
            raise ValueError("cursor offset exceeds cached page")
        selected = state["items"][offset:offset + limit]
        end = offset + len(selected)
        next_cursor = "page:%d:%d" % (page, end) if end < len(state["items"]) else ("page:%d:0" % state["next_page"] if state["next_page"] else None)
        deadline.remaining()
        return {"items": selected, "next_cursor": next_cursor}

    def _media(self, url, thumbnail=False):
        return {"type": "url", "url": http_url(url), "headers": dict(self.thumbnail_headers if thumbnail else self.media_headers)}

    def _canonical_detail(self, native, supplied):
        if supplied:
            target = http_url(supplied)
            if not self._same_origin(target):
                raise ValueError("detail URL must stay on the source origin")
            if self._native_from_url(target) != native:
                raise ValueError("detail URL does not match locator.id")
            parsed = urlparse(target)
            return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, "", ""))
        return self.base_url + "/video/" + quote(native, safe="")

    @staticmethod
    def _extract_ld_video(soup):
        for node in soup.select("script[type='application/ld+json']"):
            raw = (node.string or node.get_text() or "").strip()
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            items = data if isinstance(data, list) else [data]
            for item in items:
                if isinstance(item, dict) and item.get("@type") == "VideoObject":
                    return item
        return {}

    @staticmethod
    def _extract_watch_player(text):
        result = {}
        if "HIPORN_WATCH" not in text and "playerCfg" not in text:
            return result
        cid = re.search(r"\bcontentId\s*:\s*['\"]?([0-9]{1,32})['\"]?", text)
        if cid:
            result["content_id"] = cid.group(1)
        player_block = re.search(r"\bplayer\s*:\s*\{([^}]{1,4096})\}", text)
        scope_text = player_block.group(1) if player_block else text
        url_match = re.search(r"\burl\s*:\s*(?:playerCfg\.url\s*\|\|\s*)?['\"](https?://[^'\"\s]+)['\"]", scope_text)
        if url_match:
            result["media_url"] = url_match.group(1)
        pic_match = re.search(r"\bpic\s*:\s*(?:playerCfg\.pic\s*\|\|\s*)?['\"](https?://[^'\"\s]+)['\"]", scope_text)
        if pic_match:
            result["thumbnail_url"] = pic_match.group(1)
        dur_match = re.search(r"\bdurationSec\s*:\s*([0-9]{1,10})\b", scope_text)
        if dur_match:
            result["duration_seconds"] = parse_duration(dur_match.group(1))
        return result

    def resolve(self, command):
        return self._execute(command, "item", "item", CrawlerV3._resolve)

    def _resolve(self, command, deadline):
        candidate = command.get("candidate")
        if not isinstance(candidate, dict):
            raise ValueError("candidate must be an object")
        key = identifier(candidate.get("discovery_key"), "discovery_key")
        locator = candidate.get("locator")
        if not isinstance(locator, dict) or len(json.dumps(locator, ensure_ascii=False).encode("utf-8")) > 16384:
            raise ValueError("locator must be an object no larger than 16 KiB")
        native = identifier(locator.get("id"), "locator.id", 256)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,255}", native):
            raise ValueError("locator.id must be a stable native ID")
        source_id = identifier(candidate.get("source_id", native), "source_id")
        supplied = locator.get("detail_url", locator.get("url"))
        detail = self._canonical_detail(native, supplied)
        raw_html = self._request(detail, deadline, "item", preserve_path=True)
        soup = self._parse_html(raw_html, "item")
        ld_video = self._extract_ld_video(soup)
        watch_player = self._extract_watch_player(raw_html)

        def meta(*names):
            for name in names:
                node = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
                if node and node.get("content"):
                    return node.get("content", "").strip()
            return ""

        if watch_player.get("content_id") and watch_player["content_id"] != native:
            raise ProtocolError("item", "parse_failed", "详情 contentId 与候选不匹配")
        identity = (
            meta("og:url")
            or (soup.select_one("link[rel='canonical'][href]") or {}).get("href", "")
            or (ld_video.get("url") if isinstance(ld_video.get("url"), str) else "")
        )
        if identity:
            try:
                identity_url = http_url(urljoin(detail, identity))
                if not self._same_origin(identity_url) or self._native_from_url(identity_url) != native:
                    raise ValueError("detail identity does not match locator.id")
                detail = identity_url
            except ValueError as error:
                raise ProtocolError("item", "parse_failed", str(error)) from error
        source = soup.select_one("video source[src], video[src], source[src]")
        raw_media = (
            (source.get("src") if source is not None else "")
            or (ld_video.get("contentUrl") if isinstance(ld_video.get("contentUrl"), str) else "")
            or watch_player.get("media_url", "")
        )
        if not raw_media:
            raise ProtocolError("item", "parse_failed", "详情缺少原生视频源")
        media_url = self._clean_url(raw_media, detail)
        if not media_url:
            raise ProtocolError("item", "parse_failed", "详情媒体 URL 无效")
        try:
            media = self._media(media_url)
        except ValueError as error:
            raise ProtocolError("item", "parse_failed", "详情媒体 URL 无效") from error
        row = self.rows.get(native, {})
        ld_title = ld_video.get("name") if isinstance(ld_video.get("name"), str) else ""
        title = (
            self._first_text(soup, (".hiporn-page-title", "h1", ".entry-title", ".post-title", ".video-title", "[itemprop='name']"))
            or meta("og:title", "twitter:title")
            or ld_title
            or row.get("title", "")
        )
        title = utf8_prefix(title.strip(), 4096)
        if not title:
            raise ProtocolError("item", "parse_failed", "详情缺少标题")
        result = {"discovery_key": key, "source_id": source_id, "title": title, "detail_url": detail, "media": media}
        video = soup.select_one("video")
        ld_thumb = ld_video.get("thumbnailUrl")
        if isinstance(ld_thumb, list):
            ld_thumb = next((item for item in ld_thumb if isinstance(item, str) and item.strip()), "")
        elif not isinstance(ld_thumb, str):
            ld_thumb = ""
        for raw_thumb in (
            (video.get("poster") if video else ""),
            meta("og:image", "twitter:image"),
            ld_thumb,
            watch_player.get("thumbnail_url", ""),
            row.get("thumbnail_url"),
        ):
            thumb = self._clean_url(raw_thumb, detail)
            if thumb and not thumb.endswith(("/notfound.jpg", "/notfound.png")):
                result["thumbnail"] = self._media(thumb, thumbnail=True)
                break
        author = (
            meta("author", "article:author", "og:video:actor")
            or self._first_text(soup, (".hiporn-watch-author-name", ".hiporn-list-card-author", ".author", ".video-author", "[itemprop='author']"))
            or row.get("author", "")
        )
        if author:
            result["author"] = utf8_prefix(author, 1024)
        ld_desc = ld_video.get("description") if isinstance(ld_video.get("description"), str) else ""
        description = meta("description", "og:description") or ld_desc
        if description:
            result["description"] = utf8_prefix(description, 64 * 1024)
        duration = parse_duration(meta("video:duration")) or parse_duration(ld_video.get("duration")) or watch_player.get("duration_seconds")
        if duration is None:
            node = soup.select_one("[itemprop='duration'], .dplayer-dtime, .duration, .video-duration")
            duration = parse_duration(node.get("content") if node and node.name == "meta" else node.get_text(" ", strip=True) if node else "")
        if duration is None:
            duration = row.get("duration_seconds")
        if type(duration) is int and 0 <= duration <= 604800:
            result["duration_seconds"] = duration
        deadline.remaining()
        return result


Crawler = CrawlerV3


class ProtocolWriter:
    def __init__(self):
        self.total = 0

    def write(self, response, prepared=None):
        if prepared is None:
            line = json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
            size = len(line.encode("utf-8"))
        else:
            line, size = prepared
        if size > MAX_OUTPUT_LINE or self.total + size > MAX_OUTPUT:
            raise ValueError("protocol stdout exceeds its bound")
        sys.stdout.write(line)
        sys.stdout.flush()
        self.total += size


def _error_response(request_id, scope, error):
    if isinstance(error, ProtocolError):
        fields = error.fields
    else:
        traceback.print_exc(file=sys.stderr)
        fields = {"scope": scope, "code": "parse_failed", "message": utf8_prefix(error, 8192) or "命令解析失败", "retryable": False}
    return {"type": "error", "request_id": request_id, **fields}


def serve_job(job_path):
    with open(job_path, "r", encoding="utf-8") as handle:
        job = validate_job(load_object(handle.read()))
    proxy = job["network"].get("proxy_url")
    if proxy:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ[name] = proxy
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = ""
    crawler = CrawlerV3(job)
    writer = ProtocolWriter()
    try:
        while True:
            line = sys.stdin.readline(MAX_OUTPUT_LINE + 1)
            if not line:
                raise EOFError("stdin closed before stop")
            if len(line.encode("utf-8")) > MAX_OUTPUT_LINE:
                while line and not line.endswith("\n"):
                    line = sys.stdin.readline(MAX_OUTPUT_LINE + 1)
                writer.write(_error_response("invalid-request", "source", ValueError("command exceeds 1 MiB")))
                continue
            command = None
            try:
                command = load_object(line)
                request_id = identifier(command.get("request_id"), "request_id")
            except Exception as error:
                raw_id = command.get("request_id") if isinstance(command, dict) else "invalid-request"
                try:
                    raw_id = identifier(raw_id, "request_id")
                except ValueError:
                    raw_id = "invalid-request"
                writer.write(_error_response(raw_id, "source", error))
                continue
            kind = command.get("type")
            if kind == "stop":
                writer.write({"type": "stopped", "request_id": request_id})
                return
            scope = "source" if kind == "discover" else "item"
            try:
                if kind == "discover":
                    response = {"type": "page", "request_id": request_id, **crawler.discover(command)}
                elif kind == "resolve":
                    response = {"type": "item", "request_id": request_id, **crawler.resolve(command)}
                else:
                    raise ValueError("unknown command type")
                prepared = crawler._prepared_line
            except Exception as error:
                response, prepared = _error_response(request_id, scope, error), None
            writer.write(response, prepared=prepared)
    finally:
        crawler.close()


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Hiporn crawler.v3")
    parser.add_argument("--job", required=True, help="crawler.v3 job JSON absolute path")
    serve_job(parser.parse_args().job)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, BrokenPipeError):
        os._exit(0)
