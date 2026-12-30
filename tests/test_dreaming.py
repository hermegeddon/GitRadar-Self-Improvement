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

    def test_distinct_deterministic_slug_prefixes_with_long_labels(self):
        import re

        slugs = set()
        for owner in ("one", "two"):
            for right in ("second", "second" + "x" * 90):
                names = ["org/first", f"{owner}/{right}"]
                pair = dict(id=dreams._identity(names), region_labels=["Sensors " * 40, "Charts " * 40],
                            building_blocks=[dict(repo=name) for name in names])
                title = dreams._deterministic(pair)["title"]
                self.assertLessEqual(len(title), 80)
                self.assertIn("first", title)
                self.assertIn("second", title)
                slugs.add(re.sub("[^a-z0-9]+", "-", title.lower()).strip("-")[:50])
        self.assertEqual(len(slugs), 4)

    def test_malformed_region_sims_use_distance_fallback(self):
        left, right = self.level["groups"][:2]
        fallback = dreams._similarity({}, left, right)
        for scores in (5, None, [], "0:1", {"0:1": True}, {"0:1": "0.1"}, {"0:1": float("nan")},
                       {"0:1": float("inf")}, {"0:1": -float("inf")}, {"0:1": 10 ** 400}):
            with self.subTest(scores=scores):
                self.assertEqual(dreams._similarity(dict(region_sims=scores), left, right), fallback)
        for key in ("0:1", "0,1", (0, 1)):
            self.assertEqual(dreams._similarity(dict(region_sims={key: 0}), left, right), 0)

    def test_eligibility_and_distance(self):
        result = self.generate()
        self.assertEqual(result["method"], "deterministic")
        pairs = result["proposals"]
        self.assertEqual([p["region_pair"] for p in pairs], [[0, 1], [1, 2], [0, 2]])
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

    def test_dismissal_survives_region_renumbering(self):
        original = self.generate(count=1)["proposals"][0]
        for point in self.points:
            point["g"][1] = 10 - point["g"][1]
        for group in self.level["groups"]:
            group["id"] = 10 - group["id"]
        self.level["region_sims"] = {"9:10": .21, "8:10": .75, "8:9": .39}
        self.assertEqual(self.generate(count=1)["proposals"][0]["id"], original["id"])
        after = self.generate(dismissed_ids=[original["id"]])["proposals"]
        self.assertNotIn([9, 10], [p["region_pair"] for p in after])

    def test_large_map_fills_outside_distance_band(self):
        points = [dict(n=f"o/r{i}", g=[i], src=["library"]) for i in range(12)]
        scores = {f"{a}:{b}": .65 for a in range(12) for b in range(a + 1, 12)}
        level = dict(count=32, groups=[dict(id=i, words=[]) for i in range(12)], region_sims=scores)
        proposals = dreams.generate_dream_proposals(points, [level], count=5)["proposals"]
        self.assertEqual(len(proposals), 5)
        scores.update({"0:1": .4, "2:3": .6, "4:5": .14})
        proposals = dreams.generate_dream_proposals(points, [level], count=2)["proposals"]
        self.assertEqual([p["region_sim"] for p in proposals], [.4, .6])
        self.level["region_sims"] = {"0:1": .1, "1:2": .14, "0:2": .01}
        self.assertEqual(self.generate(count=1)["proposals"][0]["region_sim"], .14)

    def test_all_five_holdings_and_mixed_dismissal_records(self):
        points = [dict(n=f"o/r{i}", g=[i // 5], src=["library"]) for i in range(10)]
        level = dict(count=2, groups=[dict(id=i, words=[]) for i in range(2)], region_sims={"0:1": .3})
        dismissed = [None, {}, {"id": []}]
        for _ in range(25):
            result = dreams.generate_dream_proposals(points, [level], dismissed_ids=dismissed)
            dismissed.append({"id": result["proposals"][0]["id"]})
        self.assertFalse(dreams.generate_dream_proposals(points, [level], dismissed_ids=dismissed)["proposals"])

    def test_diversity_before_distance_outside_band(self):
        for first, other in ((.61, .82), (.12, .02)):
            repeated = dict(region_sim=first, region_pair=[0, 1])
            fresh = dict(region_sim=other, region_pair=[2, 3])
            self.assertLess(dreams._pair_rank((0, fresh), {0}), dreams._pair_rank((0, repeated), {0}))
            self.assertLess(dreams._pair_rank((0, fresh), set()), dreams._pair_rank((.3, repeated), set()))

    def test_holding_priority_and_dismissal_variety(self):
        self.points.insert(0, dict(n="o/library", g=[0, 0], src=["library"]))
        self.points.extend([dict(n="o/clone", g=[0, 0]), dict(n="o/active", g=[0, 0])])
        self.marks["o/active"] = dict(verdict="useful")
        self.installs["repos"]["o/clone"] = dict(status="cloned")
        self.signals["o/active"] = dict(vitality_tier="maintained")
        dismissed = []
        for expected in ("o/active", "o/0", "o/clone"):
            proposal = self.generate(count=1, dismissed_ids=dismissed)["proposals"][0]
            self.assertEqual(proposal["building_blocks"][0]["repo"], expected)
            dismissed.append(proposal["id"])

    def test_unprintable_fields_and_oversized_role(self):
        for key in ("title", "pitch", "gap", "role", "long_role"):
            with self.subTest(key=key):
                row = dict(self.valid)
                if key.endswith("role"):
                    role = "x" * 9000 if key == "long_role" else "a\x00b"
                    row["building_blocks"] = [dict(repo="o/0", role=role), dict(repo="o/1")]
                else:
                    row[key] = "bad\u202etext"
                result = self.generate(settings=self.settings, opener=Mock(return_value=reply(row)))
                self.assertEqual(result["method"], "deterministic")

    def test_header_time_consumes_remaining_budget(self):
        response = reply(self.valid)
        opener = Mock(return_value=response)
        with patch.object(dreams.time, "monotonic", side_effect=[10, 12, 36]), \
                patch.object(dreams, "_read_body", side_effect=AssertionError):
            result = self.generate(settings=self.settings, opener=opener)
        self.assertEqual(opener.call_args.kwargs["timeout"], 23)
        self.assertEqual(result["method"], "deterministic")
        self.assertTrue(response.closed)

    def test_no_network(self):
        opener = Mock(side_effect=AssertionError)
        for options in ({}, {"settings": self.settings, "deterministic": True},
                        {"settings": {**self.settings, "dreaming.endpoint": "https://example.org/"}}):
            self.assertEqual(self.generate(opener=opener, **options)["method"], "deterministic")
        with self.assertRaises(urllib.error.HTTPError) as redirect:
            dreams._NoRedirect().redirect_request(Mock(), None, 301, "", {}, "https://example.org/")
        redirect.exception.close()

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
