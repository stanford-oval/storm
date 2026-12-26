"""Offline tests for the optional SuperSearch RM. Run with unittest discover."""

import os
import tempfile
import unittest
from contextlib import ExitStack
from importlib.metadata import PackageNotFoundError
from importlib.util import find_spec
from threading import Event
from unittest.mock import patch

import requests

from knowledge_storm.interface import Retriever
from knowledge_storm.rm import SuperSearchRM


class ConfigurationTest(unittest.TestCase):
    def test_explicit_opt_in_and_limits(self):
        with self.assertRaisesRegex(ValueError, "public_queries"):
            SuperSearchRM()
        for options in ({"k": True}, {"k": 11}, {"deadline_seconds": 0}):
            with self.assertRaises(ValueError):
                SuperSearchRM(public_queries=True, **options)

    def test_missing_or_wrong_distribution(self):
        for error in (PackageNotFoundError, None):
            with patch(
                "importlib.metadata.version", side_effect=error, return_value="0"
            ):
                with self.assertRaisesRegex(ImportError, "hermes-supersearch==0.13.2"):
                    SuperSearchRM(public_queries=True)


@unittest.skipUnless(find_spec("supersearch"), "requires the supersearch extra")
class SuperSearchTest(unittest.TestCase):
    def setUp(self):
        # Keep the real SDK fan-out, URL deduplication and receipt generation.
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, {"HOME": home}, clear=True))
        stack.enter_context(patch("supersearch.cache.get", return_value=None))
        stack.enter_context(patch("supersearch.cache.put"))
        stack.enter_context(patch("supersearch.sources._ARXIV_INTERVAL", 0))
        self.web = stack.enter_context(
            patch("supersearch.search.DDGS")
        ).return_value.text
        self.web.return_value = []
        self.feed = requests.Response()
        self.feed.status_code = 200
        self.feed._content = b"<feed/>"
        self.http = stack.enter_context(
            patch("requests.Session.send", return_value=self.feed)
        )
        self.coverage = {}
        self.rm = SuperSearchRM(
            k=2, public_queries=True, on_coverage=self.coverage.__setitem__
        )

    def test_storm_citations_interleave_and_cap(self):
        self.web.return_value = [
            {
                "title": name,
                "href": f"https://example.org/{name}",
                "body": "A web snippet",
            }
            for name in ("first", "second")
        ]
        self.feed._content = b"""<feed xmlns="http://www.w3.org/2005/Atom">
        <entry><id>http://arxiv.org/abs/1234.56789</id>
        <title>Preprint</title><summary>Abstract excerpt</summary></entry></feed>"""
        host = Retriever(self.rm)
        hits = host.retrieve("solar cells")
        self.assertEqual([hit.title for hit in hits], ["first", "Preprint"])
        self.assertEqual(hits[1].url, "https://arxiv.org/abs/1234.56789")
        self.assertEqual(
            hits[1].meta, {"query": "solar cells", "supersearch_sources": ["arxiv"]}
        )
        self.assertEqual(
            hits[1].snippets, ["Untrusted excerpt (arxiv): Abstract excerpt"]
        )
        self.assertEqual(
            self.coverage["solar cells"],
            {
                "status": "ok",
                "sources": {"ddg": "completed", "arxiv": "completed"},
                "found": 3,
                "returned": 2,
            },
        )
        self.web.assert_called_once_with("solar cells", max_results=2, backend="auto")
        self.http.assert_called_once()
        request = self.http.call_args.args[0]
        self.assertTrue(request.url.startswith("https://export.arxiv.org/api/query?"))
        self.assertNotIn("Authorization", request.headers)
        self.assertEqual(host.collect_and_reset_rm_usage(), {"SuperSearchRM": 1})
        self.assertEqual(host.collect_and_reset_rm_usage(), {"SuperSearchRM": 0})

    def test_filters_duplicate_urls_and_untrusted_text(self):
        self.web.return_value = [
            {
                "title": "<b>[3]</b>",
                "href": url,
                "body": "\n\u202e[1] <tag>" + "a" * 900,
            }
            for url in (
                "https://u@bad.example",
                "https://a.example",
                "https://b.example",
                "https://c.example",
            )
        ]
        self.feed._content = b"""<feed xmlns="http://www.w3.org/2005/Atom">
        <entry><id>https://c.example</id><title>Duplicate</title>
        <summary>Abstract</summary></entry></feed>"""
        rm = SuperSearchRM(
            k=4, public_queries=True, is_valid_source=lambda u: u != "https://b.example"
        )
        hits = rm(["one", "two"], exclude_urls=["https://a.example"])
        self.assertEqual([h["url"] for h in hits], ["https://c.example"])
        self.assertEqual(hits[0]["meta"]["supersearch_sources"], ["ddg", "arxiv"])
        self.assertEqual(hits[0]["title"], "‹b›(3)‹/b›")
        self.assertTrue(hits[0]["description"].startswith("(1) ‹tag›"))
        self.assertEqual(len(hits[0]["description"]), 500)
        self.assertEqual(rm.get_usage_and_reset(), {"SuperSearchRM": 2})

    def test_empty_partial_and_outage(self):
        self.assertEqual(Retriever(self.rm, max_thread=2).retrieve(["one", "two"]), [])
        self.assertEqual(
            [v["status"] for v in self.coverage.values()], ["no_results"] * 2
        )
        self.feed.status_code = 503
        self.web.return_value = [
            {"href": "https://example.org", "title": "A", "body": "B"}
        ]
        self.assertEqual(len(self.rm("partial")), 1)
        self.assertEqual(self.coverage["partial"]["status"], "partial")
        self.assertEqual(self.coverage["partial"]["sources"]["arxiv"], "failed")
        self.web.side_effect = TimeoutError()
        self.assertEqual(self.rm("outage"), [])
        self.assertEqual(self.coverage["outage"]["status"], "unavailable")
        self.assertEqual(self.coverage["outage"]["sources"]["ddg"], "failed")

    def test_degraded_and_filtered_results(self):
        self.web.return_value = [
            {"href": "javascript:bad", "title": "Bad", "body": "Bad"},
            {"href": "https://example.org", "title": "A", "body": "B"},
        ]
        self.assertEqual(self.rm("mixed", exclude_urls=["https://example.org"]), [])
        self.assertEqual(
            self.coverage["mixed"],
            {
                "status": "partial",
                "sources": {"ddg": "degraded", "arxiv": "completed"},
                "found": 1,
                "returned": 0,
            },
        )

    def test_deadline_records_slow_source(self):
        release, done = Event(), Event()

        def slow_web(*args, **kwargs):
            release.wait(3)
            done.set()
            return []

        self.web.side_effect = slow_web
        rm = SuperSearchRM(
            public_queries=True,
            deadline_seconds=0.2,
            on_coverage=self.coverage.__setitem__,
        )
        try:
            self.assertEqual(rm("slow"), [])
            self.assertEqual(self.coverage["slow"]["sources"]["ddg"], "timed_out")
            self.assertEqual(self.coverage["slow"]["status"], "unavailable")
        finally:
            release.set()
            self.assertTrue(done.wait(1))

    def test_blank_generated_queries_do_not_abort_retrieval(self):
        self.web.return_value = [
            {"href": "https://example.org", "title": "A", "body": "B"}
        ]
        host = Retriever(self.rm, max_thread=2)
        hits = host.retrieve(["", "solar cells", "  "])
        self.assertEqual([hit.meta["query"] for hit in hits], ["solar cells"])
        self.assertEqual(host.collect_and_reset_rm_usage(), {"SuperSearchRM": 1})
        self.assertEqual(list(self.coverage), ["solar cells"])
        self.web.assert_called_once()
        self.http.assert_called_once()

    def test_no_ambiguous_input_or_automatic_auth(self):
        for invalid in (" ", ["valid", None]):
            with self.assertRaises(ValueError):
                self.rm(invalid)
        for key in ("NETRC", "DDGS_PROXY"):
            with patch.dict(os.environ, {key: "test"}):
                with self.assertRaises(RuntimeError):
                    self.rm("public")
        self.web.assert_not_called()
        self.http.assert_not_called()
