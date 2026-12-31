"""Offline checks for the anonymous directory refresh."""

import asyncio
import json
import os
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import directory_load as d

A, B, C, D = (c * 32 for c in "abcd")
GOOD = {"status": "ok", "catalog": ["one"], "hours": ["09-10"]}
PART = {"status": "partial", "catalog": [], "hours": ["09-10"]}


def page(*keys, number=1, more=False):
    return {
        "status": "ok",
        "laboratories": [{"branch_key": k} for k in keys],
        "page_number": number,
        "next_page": more,
    }


class RefreshTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.calls = []
        self.sessions = 0
        self.responses = []
        self.sleep = AsyncMock()

        @asynccontextmanager
        async def session():
            self.sessions += 1
            yield object()

        async def call(client, name, args):
            self.calls.append(args.get("branch_key", args.get("page_number")))
            if not self.responses:
                raise AssertionError("unexpected request")
            data = self.responses.pop(0)
            if isinstance(data, Exception):
                raise data
            return data

        for mocked in (
            patch.object(d, "ROOT", self.root),
            patch.object(d, "CITY", "עיר בדויה"),
            patch.object(d, "public_client", session),
            patch.object(d, "call", call),
            patch.object(d.asyncio, "sleep", self.sleep),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)

    def refresh(self, *responses):
        self.responses = list(responses)
        self.calls.clear()
        outcome = asyncio.run(d.refresh())
        self.assertEqual(outcome, json.loads((self.root / "refresh.json").read_text()))
        self.assertFalse(self.responses)
        return outcome

    def cache(self, name, value, age):
        if name.startswith("pages-"):
            value = dict(value, catalog_city=d.CITY)
        d.publish(name, value)
        path = self.root / name
        os.utime(path, (time.time() - age,) * 2)
        return path

    def test_single_worker_and_resume(self):
        result = self.refresh(
            page(A, B, more=True), page(A.upper(), C, number=2), GOOD, TimeoutError(), GOOD
        )
        self.assertEqual(self.calls, [1, 2, A, B, C])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(self.sessions, 1)
        waits = [c.args[0] for c in self.sleep.await_args_list]
        self.assertEqual(len(waits), 4)
        self.assertGreater(waits[-1], waits[0] * 1.8)
        self.assertEqual(self.refresh()["deferred"], 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.sessions, 1)
        for f in self.root.glob(".retry-*"):
            os.utime(f, (time.time() - d.RETRY - 10,) * 2)
        self.assertEqual(self.refresh(GOOD)["status"], "ok")
        self.assertEqual(self.calls, [B])
        self.assertEqual(self.refresh()["requests"], 0)
        self.assertEqual(self.sessions, 2)

    def test_preserve_fallback(self):
        old = self.cache(f"branch-{A}.json", GOOD, d.FRESH + 2)
        before = old.stat().st_mtime_ns
        report = self.refresh(page(A, B), PART, PART)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(json.loads(old.read_text()), GOOD)
        self.assertEqual(old.stat().st_mtime_ns, before)
        self.assertEqual(json.loads((self.root / f"branch-{B}.json").read_text()), PART)
        self.assertEqual(self.refresh()["requests"], 0)

    def test_no_invalid_page_overwrite(self):
        good = page(A)
        target = self.cache("pages-1.json", good, d.FRESH + 1)
        self.assertEqual(self.refresh(dict(page(B), truncated=True), GOOD)["status"], "partial")
        self.assertEqual(self.calls, [1, A])
        self.assertEqual(json.loads(target.read_text()), dict(good, catalog_city=d.CITY))

    def test_interrupted_pagination(self):
        self.assertEqual(
            self.refresh(page(A, more=True), RuntimeError(), GOOD)["status"], "partial"
        )
        self.assertEqual(self.calls, [1, 2, A])
        self.assertFalse((self.root / "pages-2.json").exists())
        self.assertTrue((self.root / f"branch-{A}.json").is_file())

    def test_breaks_after_repeated_errors(self):
        report = self.refresh(page(A, B, C, D), *[{"status": "unavailable"}] * 3)
        self.assertEqual(self.calls, [1, A, B, C])
        self.assertEqual(report["deferred"], 1)
        self.assertEqual(report["missing"], 4)
        self.assertEqual(report["status"], "partial")

    def test_corrupt_file_and_max_key(self):
        key = "a" * 243
        self.cache("pages-1.json", page(key), 10)
        (self.root / f"branch-{key}.json").write_text("bad data")
        self.assertEqual(self.refresh(GOOD)["status"], "ok")
        self.assertEqual(self.calls, [key])


if __name__ == "__main__":
    unittest.main()
