#!/usr/bin/env python3
"""Offline regression tests for collector safety primitives."""
from __future__ import annotations

import gzip
import json
from pathlib import Path
import tempfile
import unittest

from collector_common import (
    CollectionError, Fatwa, atomic_state, div_by_id, load_state, news_payload,
)

SOURCE = {
    "id": "test",
    "name": "اختبار",
    "kind": "official-site",
    "official_url": "https://example.test/fatwa",
    "scope": "test",
    "identity_scheme": "test:<id>",
}


class CollectorSafetyTests(unittest.TestCase):
    def test_nested_div_extraction(self) -> None:
        page = '<div id="fatawa-content"><p>الجواب:</p><div>نص <div>داخلي</div></div></div><div>بعد</div>'
        self.assertEqual(div_by_id(page, "fatawa-content"), '<p>الجواب:</p><div>نص <div>داخلي</div></div>')

    def test_deterministic_gzip_state_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json.gz"
            atomic_state(p, {"schema": 2, "source": "test", "known": ["b", "a", "b"]})
            self.assertEqual(load_state(p, "test")["known"], ["a", "b"])
            self.assertEqual(gzip.open(p, "rt", encoding="utf8").read().count('"known"'), 1)

    def test_news_uses_stable_identity_and_deduplicates(self) -> None:
        x = Fatwa("test:42", "عنوان فتوى", "السؤال: س\nالجواب: جواب صحيح ومفصل", "https://example.test/f/42")
        x.validate(source_hosts=("example.test",), audio_hosts=("example.test",))
        first = news_payload(SOURCE, {"I": [], "X": []}, [x])
        second = news_payload(SOURCE, first, [x])
        self.assertEqual(first["I"][0][5], "test:42")
        self.assertEqual(len(second["I"]), 1)
        self.assertEqual(second["source"]["official_url"], "https://example.test/fatwa")

    def test_rejects_untrusted_audio_url(self) -> None:
        x = Fatwa("test:1", "عنوان جيد", "جواب مفصل يكفي للتحقق من النص المنشور", "https://example.test/f/1", audio_url="https://bad.test/x.mp3")
        with self.assertRaises(CollectionError):
            x.validate(source_hosts=("example.test",), audio_hosts=("example.test",))

    def test_rejects_corrupt_state(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json.gz"
            with gzip.open(p, "wt", encoding="utf8") as f:
                json.dump({"schema": 1, "source": "test", "known": []}, f)
            with self.assertRaises(CollectionError):
                load_state(p, "test")


if __name__ == "__main__":
    unittest.main(verbosity=2)
