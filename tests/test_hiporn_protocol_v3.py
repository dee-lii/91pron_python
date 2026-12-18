"""Offline Hiporn crawler.v3 tests; no live target or CDN requests."""

import datetime as dt
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from requests import RequestException

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "Hiporn/Hiporn.py"
spec = importlib.util.spec_from_file_location("offline_hiporn", SCRIPT)
hiporn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hiporn)


def future(seconds=20):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds)).isoformat()


def expired():
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)).isoformat()


class FakeResponse:
    def __init__(self, status=200, body=b"ok", headers=None):
        self.status_code = status
        self.body = body
        self.headers = dict(headers or {})

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        return False

    def iter_content(self, unused):
        if self.body:
            yield self.body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}
        self.proxies = {}
        self.trust_env = True

    def mount(self, *unused):
        pass

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError("unexpected retry or extra request")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        return False


class HipornProtocolV3Tests(unittest.TestCase):
    def job(self, config=None, network=None):
        return {"protocol": "crawler.v3", "task_id": "task", "crawler_id": "crawler",
                "feed_id": "tag", "work_dir": tempfile.gettempdir(),
                "config": dict(config or {}), "network": dict(network or {})}

    def crawler(self, config=None, network=None):
        crawler = hiporn.CrawlerV3(self.job(config, network))
        self.addCleanup(crawler.close)
        return crawler

    @staticmethod
    def discover(cursor=None, limit=2, deadline_at=None):
        return {"type": "discover", "request_id": "d", "cursor": cursor, "limit": limit,
                "deadline_at": deadline_at or future()}

    @staticmethod
    def candidate(source_id="alpha", native="alpha", detail_url=None):
        return {"discovery_key": "video:" + native, "source_id": source_id,
                "locator": {"id": native, "detail_url": detail_url or "https://fixture.invalid/watch/" + native + "/"}}

    @staticmethod
    def listing(tag="对白", ids=("alpha", "beta"), next_page=2):
        encoded = hiporn.quote(tag, safe="")
        cards = "".join(
            '<article class="video-card"><a href="/watch/{0}/"><img data-src="https://img.invalid/{0}.jpg">'
            '<h2 class="video-title">Title {0}</h2><span class="duration">01:02</span>'
            '<span class="author">Actor {0}</span></a></article>'.format(value) for value in ids)
        duplicate = '<div class="post"><a href="/watch/alpha/"><span class="title">Duplicate</span></a></div>' if ids else ""
        following = ('<a rel="next" href="/tag/{0}/page/{1}/">Next</a>'.format(encoded, next_page)
                     if next_page is not None else "")
        return '<main class="video-list">' + cards + duplicate + '</main><nav class="pagination">' + following + '</nav>'

    def test_static_declarations_and_tag_urls(self):
        self.assertEqual(hiporn.CRAWLER_NAME, "Hiporn")
        self.assertEqual(hiporn.CRAWLER_PROTOCOL, "crawler.v3")
        self.assertEqual(json.loads(hiporn.CRAWLER_FEEDS), [{"id": "tag", "label": "标签", "default": True}])
        default = self.crawler()
        default._request = Mock(return_value=self.listing(next_page=None))
        default.discover(self.discover(limit=10))
        self.assertEqual(default._request.call_args.args[0], "https://hiporn.net/tag/%E5%AF%B9%E7%99%BD/")
        custom = self.crawler({"tag": "猫/狗"})
        custom._request = Mock(return_value=self.listing("猫/狗", (), None))
        custom.discover(self.discover(limit=10))
        self.assertEqual(custom._request.call_args.args[0], "https://hiporn.net/tag/%E7%8C%AB%2F%E7%8B%97/")

    def test_listing_selectors_ids_metadata_and_dedup(self):
        crawler = self.crawler()
        crawler._request = Mock(return_value=self.listing(next_page=None))
        result = crawler.discover(self.discover(limit=10))
        self.assertEqual([item["source_id"] for item in result["items"]], ["alpha", "beta"])
        self.assertEqual(crawler.rows["alpha"]["title"], "Title alpha")
        self.assertEqual(crawler.rows["alpha"]["thumbnail_url"], "https://img.invalid/alpha.jpg")
        self.assertEqual(crawler.rows["alpha"]["duration_seconds"], 62)
        self.assertEqual(crawler.rows["alpha"]["author"], "Actor alpha")
        crawler._request.assert_called_once()

    def test_page_overflow_empty_overlap_and_same_cursor_snapshot(self):
        crawler = self.crawler()
        pages = {1: self.listing(ids=("alpha", "beta"), next_page=2),
                 2: self.listing(ids=(), next_page=3),
                 3: self.listing(ids=("beta", "gamma"), next_page=None)}
        def fetch(url, *unused):
            number = 1 if "/page/" not in url else int(url.rstrip("/").rsplit("/", 1)[-1])
            return pages[number]
        crawler._request = Mock(side_effect=fetch)
        first = crawler.discover(self.discover(limit=1))
        self.assertEqual(first["next_cursor"], "page:1:1")
        self.assertEqual(first, crawler.discover(self.discover(limit=1)))
        second = crawler.discover(self.discover(first["next_cursor"], limit=10))
        self.assertEqual([x["source_id"] for x in second["items"]], ["beta"])
        empty = crawler.discover(self.discover(second["next_cursor"], limit=10))
        self.assertEqual(empty, {"items": [], "next_cursor": "page:3:0"})
        tail = crawler.discover(self.discover(empty["next_cursor"], limit=10))
        self.assertEqual([x["source_id"] for x in tail["items"]], ["gamma"])

    def test_real_hiporn_card_and_detail_shapes(self):
        crawler = self.crawler()
        listing = ('<main><div class="hiporn-page"><div class="hiporn-video-grid hiporn-video-grid--list">'
                   '<article class="hiporn-list-card"><a class="hiporn-video-card" href="/video/673024-liang-jia-ren-qi-zhang-xiang-qiang-lie-fan-cha-dui-bai-zhen-shi-ci-ji-bei-zhe-la">'
                   '<div class="hiporn-video-card-thumb"><img src="/dist/notfound.jpg" data-original="https://tmb.bdstatics.com/media/img/673024/1.jpg"><span class="hiporn-video-card-duration">17:14</span></div>'
                   '<h3 class="hiporn-video-card-title">真实对白视频</h3></a><div class="hiporn-list-card-meta"><a class="hiporn-list-card-author" href="/u/author1">甜甜花鳉</a></div></article>'
                   '</div></div></main>'
                   '<nav class="hiporn-pagination"><a href="/tag/%E5%AF%B9%E7%99%BD/page/2" rel="next">下一页</a></nav>')
        crawler._request = Mock(return_value=listing)
        page = crawler.discover(self.discover(limit=1))
        self.assertEqual(page["items"][0]["source_id"], "673024")
        self.assertEqual(page["items"][0]["locator"]["detail_url"], "https://hiporn.net/video/673024-liang-jia-ren-qi-zhang-xiang-qiang-lie-fan-cha-dui-bai-zhen-shi-ci-ji-bei-zhe-la")
        self.assertEqual(crawler.rows["673024"]["thumbnail_url"], "https://tmb.bdstatics.com/media/img/673024/1.jpg")
        self.assertEqual(crawler.rows["673024"]["duration_seconds"], 1034)
        detail = (
            '<html><head><link rel="canonical" href="https://hiporn.net/video/673024-liang-jia-ren-qi-zhang-xiang-qiang-lie-fan-cha-dui-bai-zhen-shi-ci-ji-bei-zhe-la">'
            '<script type="application/ld+json">'
            '{"@context":"https://schema.org","@type":"VideoObject","url":"https://hiporn.net/video/673024-liang-jia-ren-qi-zhang-xiang-qiang-lie-fan-cha-dui-bai-zhen-shi-ci-ji-bei-zhe-la",'
            '"name":"真实对白视频","description":"真实对白描述","duration":"PT17M14S",'
            '"thumbnailUrl":["https://tmb.bdstatics.com/media/img/673024/preview.jpg"],'
            '"contentUrl":"https://customer-hpnet.hlsdelivery.net/hls/mp4/sample.mp4/index.m3u8?sign=abc&t=1"}'
            '</script></head><body>'
            '<h1 class="hiporn-page-title hiporn-watch-title">真\ufe01\ufe03实对白视频</h1>'
            '<a class="hiporn-watch-author-name" href="/u/author1">甜\ufe00\ufe02甜花鳉</a>'
            '<div id="dplayer" class="hiporn-player-box"></div>'
            '<script>window.HIPORN_WATCH = { contentId: 673024, player: { url: "https://customer-hpnet.hlsdelivery.net/hls/mp4/sample.mp4/index.m3u8?sign=abc&t=1", pic: "https://tmb.bdstatics.com/media/img/673024/preview.jpg", durationSec: 1034, type: "hls" } };</script>'
            '</body></html>'
        )
        crawler._request = Mock(return_value=detail)
        item = crawler.resolve({"type": "resolve", "request_id": "r", "candidate": page["items"][0], "deadline_at": future()})
        self.assertEqual(item["title"], "真实对白视频")
        self.assertEqual(item["media"]["url"], "https://customer-hpnet.hlsdelivery.net/hls/mp4/sample.mp4/index.m3u8?sign=abc&t=1")
        self.assertEqual(item["thumbnail"]["url"], "https://tmb.bdstatics.com/media/img/673024/preview.jpg")
        self.assertEqual(item["author"], "甜甜花鳉")
        self.assertEqual(item["duration_seconds"], 1034)

    def test_detail_hls_thumbnail_metadata_and_different_source_id(self):
        crawler = self.crawler({"base_url": "https://fixture.invalid"})
        crawler.rows["alpha"] = {"id": "alpha", "title": "List title", "thumbnail_url": "https://img.invalid/list.jpg",
                                  "author": "List actor", "duration_seconds": 62}
        detail = ('<html><head><link rel="canonical" href="https://fixture.invalid/watch/alpha/">'
                  '<meta property="og:title" content="Meta title"><meta property="og:image" content="https://img.invalid/og.jpg">'
                  '<meta name="author" content="Detail actor"><meta property="video:duration" content="00:06:14">'
                  '<meta name="description" content="Description"></head><body><h1>Heading title</h1>'
                  '<video poster="https://img.invalid/poster.jpg"><source src="https://cdn.invalid/hls/alpha.m3u8" type="application/vnd.apple.mpegurl"></video></body></html>')
        crawler._request = Mock(return_value=detail)
        result = crawler.resolve({"type": "resolve", "request_id": "r", "candidate": self.candidate("backend-alpha"), "deadline_at": future()})
        self.assertEqual(result["source_id"], "backend-alpha")
        self.assertEqual(result["title"], "Heading title")
        self.assertEqual(result["media"]["url"], "https://cdn.invalid/hls/alpha.m3u8")
        self.assertEqual(result["thumbnail"]["url"], "https://img.invalid/poster.jpg")
        self.assertEqual(result["author"], "Detail actor")
        self.assertEqual(result["duration_seconds"], 374)
        self.assertEqual(result["description"], "Description")
        crawler._request.assert_called_once_with("https://fixture.invalid/watch/alpha/", unittest.mock.ANY, "item", preserve_path=True)

    def test_numbered_pagination_chooses_nearest_future_page(self):
        crawler = self.crawler()
        encoded = hiporn.quote("对白", safe="")
        html = (self.listing(next_page=None).replace(
            '</nav>', '<a href="/tag/{0}/page/2/">2</a><a href="/tag/{0}/page/3/">3</a></nav>'.format(encoded)))
        crawler._request = Mock(return_value=html)
        result = crawler.discover(self.discover(limit=10))
        self.assertEqual(result["next_cursor"], "page:2:0")
        self.assertEqual(crawler.page_urls[2], "https://hiporn.net/tag/%E5%AF%B9%E7%99%BD/page/2/")

    def test_detail_path_redirect_is_rejected(self):
        crawler = self.crawler({"base_url": "https://fixture.invalid"})
        fake = FakeSession([FakeResponse(302, headers={"Location": "/watch/beta/"})])
        with patch.object(hiporn.requests, "Session", return_value=fake):
            with self.assertRaises(hiporn.ProtocolError) as raised:
                crawler._request("https://fixture.invalid/watch/alpha/", hiporn.CommandDeadline(future(), "item"), "item", preserve_path=True)
        self.assertEqual(raised.exception.fields["code"], "parse_failed")
        same_id_redirect = FakeSession([
            FakeResponse(301, headers={"Location": "/video/673024-slug-here"}),
            FakeResponse(200, body=b"<html></html>"),
        ])
        with patch.object(hiporn.requests, "Session", return_value=same_id_redirect):
            body = crawler._request("https://fixture.invalid/video/673024", hiporn.CommandDeadline(future(), "item"), "item", preserve_path=True)
        self.assertEqual(body, "<html></html>")

    def test_iframe_is_not_treated_as_direct_media_and_identity_is_checked(self):
        crawler = self.crawler({"base_url": "https://fixture.invalid"})
        crawler._request = Mock(return_value='<h1>A</h1><iframe src="https://player.invalid/embed/alpha"></iframe>')
        with self.assertRaises(hiporn.ProtocolError) as raised:
            crawler.resolve({"type": "resolve", "request_id": "r", "candidate": self.candidate(), "deadline_at": future()})
        self.assertEqual(raised.exception.fields["code"], "parse_failed")
        crawler._request = Mock(return_value='<link rel="canonical" href="https://fixture.invalid/watch/beta/"><h1>A</h1><video src="https://cdn.invalid/a.mp4"></video>')
        with self.assertRaises(hiporn.ProtocolError):
            crawler.resolve({"type": "resolve", "request_id": "r", "candidate": self.candidate(), "deadline_at": future()})

    def test_cloudflare_fixture_rejected(self):
        crawler = self.crawler()
        crawler._request = Mock(return_value='<html><title>Just a moment...</title><div class="cf-chl-widget"></div></html>')
        with self.assertRaises(hiporn.ProtocolError) as raised:
            crawler.discover(self.discover())
        self.assertEqual(raised.exception.fields["code"], "parse_failed")
        self.assertEqual(raised.exception.fields["scope"], "source")

    def test_http_status_mapping_and_no_retry(self):
        crawler = self.crawler()
        for status, code, retryable in ((403, "auth_required", False), (404, "not_found", False),
                                        (429, "rate_limited", True), (500, "source_unavailable", True)):
            fake = FakeSession([FakeResponse(status=status, headers={"Retry-After": "3"})])
            with self.subTest(status=status), patch.object(hiporn.requests, "Session", return_value=fake):
                with self.assertRaises(hiporn.ProtocolError) as raised:
                    crawler._request("https://hiporn.net/tag/%E5%AF%B9%E7%99%BD/", hiporn.CommandDeadline(future(), "source"), "source")
                self.assertEqual(raised.exception.fields["code"], code)
                self.assertEqual(raised.exception.fields["retryable"], retryable)
                self.assertEqual(len(fake.calls), 1)

    def test_deadline_rejects_before_request(self):
        crawler = self.crawler()
        crawler._request = Mock(side_effect=AssertionError("deadline should prevent request"))
        with self.assertRaises(hiporn.ProtocolError) as raised:
            crawler.discover(self.discover(deadline_at=expired()))
        self.assertEqual(raised.exception.fields["code"], "source_unavailable")
        crawler.close()

    def test_validation_rejects_bad_tag_headers_and_external_detail(self):
        for value in ("", " \t", "bad\nvalue"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.crawler({"tag": value})
        with self.assertRaises(ValueError):
            self.crawler({"media_headers": {"Cookie": "secret"}})
        crawler = self.crawler()
        with self.assertRaises(ValueError):
            crawler.resolve({"type": "resolve", "request_id": "r", "candidate": self.candidate(detail_url="https://evil.invalid/watch/alpha/"), "deadline_at": future()})

    def test_persistent_malformed_json_then_stop(self):
        job_file = Path(tempfile.mkstemp(prefix="hiporn-job-", suffix=".json")[1])
        self.addCleanup(lambda: job_file.unlink(missing_ok=True))
        job_file.write_text(json.dumps(self.job()), encoding="utf-8")
        stdin = io.StringIO('{bad json\n{"type":"stop","request_id":"done"}\n')
        stdout = io.StringIO()
        with patch.object(hiporn.sys, "stdin", stdin), patch.object(hiporn.sys, "stdout", stdout):
            hiporn.serve_job(str(job_file))
        responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(responses[0]["type"], "error")
        self.assertEqual(responses[0]["request_id"], "invalid-request")
        self.assertEqual(responses[1], {"type": "stopped", "request_id": "done"})

    def test_serve_job_discover_resolve_stop(self):
        job_file = Path(tempfile.mkstemp(prefix="hiporn-serve-", suffix=".json")[1])
        self.addCleanup(lambda: job_file.unlink(missing_ok=True))
        job_file.write_text(json.dumps(self.job()), encoding="utf-8")
        pages = [
            self.listing(ids=("alpha",), next_page=None),
            '<html><head><link rel="canonical" href="https://hiporn.net/watch/alpha/"></head>'
            '<body><h1>Alpha Title</h1><video src="https://cdn.invalid/alpha.m3u8"></video></body></html>',
        ]
        commands = [
            {"type": "discover", "request_id": "d1", "cursor": None, "limit": 5, "deadline_at": future()},
            {"type": "resolve", "request_id": "r1",
             "candidate": {"discovery_key": "video:alpha", "source_id": "alpha",
                           "locator": {"id": "alpha", "detail_url": "https://hiporn.net/watch/alpha/"}},
             "deadline_at": future()},
            {"type": "stop", "request_id": "s1", "reason": "done", "deadline_at": future()},
        ]
        stdin = io.StringIO("".join(json.dumps(c) + "\n" for c in commands))
        stdout = io.StringIO()
        with patch.object(hiporn.CrawlerV3, "_request", side_effect=pages), \
                patch.object(hiporn.sys, "stdin", stdin), \
                patch.object(hiporn.sys, "stdout", stdout):
            hiporn.serve_job(str(job_file))
        responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual([r["type"] for r in responses], ["page", "item", "stopped"], responses)
        self.assertEqual(responses[1]["title"], "Alpha Title")

    def test_transport_request_exception_is_retryable_once(self):
        crawler = self.crawler()
        fake = FakeSession([RequestException("offline")])
        with patch.object(hiporn.requests, "Session", return_value=fake):
            with self.assertRaises(hiporn.ProtocolError) as raised:
                crawler._request("https://hiporn.net/tag/%E5%AF%B9%E7%99%BD/", hiporn.CommandDeadline(future(), "source"), "source")
        self.assertEqual(raised.exception.fields["code"], "source_unavailable")
        self.assertTrue(raised.exception.fields["retryable"])
        self.assertEqual(len(fake.calls), 1)


if __name__ == "__main__":
    unittest.main()
