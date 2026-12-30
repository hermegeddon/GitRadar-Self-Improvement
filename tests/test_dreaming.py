import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import gitradar_dreaming as dreams


def reply(*rows, status=200):
    message = dict(content=json.dumps(dict(proposals=rows)))
    body = io.BytesIO(json.dumps(dict(choices=[dict(message=message)])).encode())
    body.status = status
    return body


class DreamTests(unittest.TestCase):
    def setUp(self):
        self.points = [dict(n=f"o/{i}", t="Title /tmp/private", s="Public\nNote: withheld", g=[0, i])
                       for i in range(6)]
        groups = [dict(id=i, words=[word], at=[i / 6, 0])
                  for i, word in enumerate(["maps", "weather", "seismic", "logs", "audio", "graphs"])]
        self.level = dict(count=32, groups=groups, region_sims={"0:1": .21, "0:2": .75, "1:2": .39})
        self.settings = {"dreaming.enabled": True}
        self.marks = {"o/0": dict(verdict="useful", note="secret", deferral=dict(reason="secret")),
                      "o/3": dict(verdict="irrelevant"), "o/4": dict(verdict="useful")}
        self.signals = {"o/4": dict(is_archived=1), "o/5": dict(lineage_kind="suspected_impersonator")}
        self.installs = {"repos": {"o/2": dict(status="cloned", path="secret"), "o/3": dict(status="installed")}}
        self.valid = dict(title="Weather maps", pitch="Map readings", gap="Projection",
                          building_blocks=[dict(repo="o/0"), dict(repo="o/1")])

    def generate(self, **kwargs):
        return dreams.generate_dream_proposals(
            self.points, [dict(count=8, groups=[]), self.level], marks=self.marks, signals_map=self.signals,
            installs=self.installs, library_pages=["o/1", "o/3", "o/5"], **kwargs)

    def test_eligibility_and_distance(self):
        result = self.generate()
        self.assertEqual(result["method"], "deterministic")
        pairs = result["proposals"]
        self.assertEqual([p["region_pair"] for p in pairs], [[0, 1], [1, 2]])
        self.assertEqual(pairs[0]["region_sim"], .21)
        self.assertEqual(pairs[0]["id"], self.generate(count=1)["proposals"][0]["id"])
        self.assertEqual(self.generate(dismissed_ids=[pairs[0]["id"]], count=1)["proposals"][0]["region_pair"], [1, 2])
        prior = [dict(title="maps", pitch="weather")]
        self.assertEqual(self.generate(existing_ideas=prior, count=1)["proposals"][0]["region_pair"], [1, 2])
        del self.level["region_sims"]
        self.assertEqual(self.generate(count=1)["proposals"][0]["region_pair"], [0, 2])

    def test_live_public_payload(self):
        self.level["groups"][0]["words"] = ["maps /tmp/confidential"]
        opener = Mock(return_value=reply(self.valid))
        result = self.generate(settings=self.settings, opener=opener)
        self.assertEqual(result["method"], "llm")
        self.assertEqual(result["proposals"][0]["provenance"], "llm_derived")
        body = opener.call_args.args[0].data.decode()
        for text in ("secret", "/tmp", "confidential", "withheld", "o/3", "o/4", "o/5"):
            self.assertNotIn(text, body)
        self.assertIn("o/2", body)
        self.assertFalse(json.loads(body)["chat_template_kwargs"]["enable_thinking"])

    def test_no_network(self):
        opener = Mock(side_effect=AssertionError)
        for options in ({}, {"settings": self.settings, "deterministic": True},
                        {"settings": {**self.settings, "dreaming.endpoint": "https://example.org/"}}):
            self.assertEqual(self.generate(opener=opener, **options)["method"], "deterministic")
        with self.assertRaises(urllib.error.HTTPError):
            dreams._NoRedirect().redirect_request(Mock(), None, 301, "", {}, "https://example.org/")

    def test_invalid_model_output_and_transport(self):
        outside = dict(self.valid, building_blocks=[dict(repo="o/0"), dict(repo="o/5")])
        for response in (reply(outside), reply(dict(self.valid, title="<b>")), reply(dict(self.valid, gap=">")),
                         reply(status=500), reply(self.valid, self.valid), io.BytesIO(b"{"), TimeoutError()):
            opener = Mock(side_effect=[response])
            result = self.generate(settings=self.settings, count=1, opener=opener)
            opener.assert_called_once()
            self.assertEqual(result["method"], "deterministic")

    def test_atomic_dreams(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(dreams.read_dreams(folder))
            doc = self.generate()
            dreams.write_dreams(folder, doc)
            with patch.object(dreams.os, "replace", side_effect=OSError), self.assertRaises(OSError):
                dreams.write_dreams(folder, {})
            self.assertEqual(dreams.read_dreams(folder), doc)
            (Path(folder) / "map-dreams.json").write_text("{")
            self.assertIsNone(dreams.read_dreams(folder))


if __name__ == "__main__":
    unittest.main()
