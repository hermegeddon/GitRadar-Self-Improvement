"""One verdict per repo, independent toggles beside it, and one private note.

The marks file keeps its old layout, so these prove two things about it: that each change touches its
own axis and nothing else, and that the learner, which reads the same file, sees no difference at all
when a toggle or a note changes.
"""

import copy
import json
import os
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from test_idea_marks import MarkCase
import test_studio
from test_studio import StudioCase

REPO = "owner/repo1"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
TOGGLES = ("investigate", "tried", "already-known")


def at(minutes):
    return (T0 + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def event(repo, state, when, *, count=1, source="studio", note=""):
    return {"finding": repo, "state": state, "count": count, "first_at": when, "last_at": when,
            "source": source, "note": note}


class StoreCase(StudioCase):
    def path(self):
        return self.radar.OUTCOMES_FILE

    def put(self, *events, notes=None):
        data = {"schema": 1, "events": {f"{e['finding']}|{e['state']}": e for e in events}}
        if notes is not None:
            data["notes"] = notes
        with open(self.path(), "w", encoding="utf-8") as handle:
            json.dump(data, handle)

    def stored(self):
        with open(self.path(), encoding="utf-8") as handle:
            return json.load(handle)

    def states(self, repo=REPO):
        return {key.split("|")[1] for key in self.stored()["events"] if key.startswith(repo + "|")}

    def resolved(self, repo=REPO):
        return self.radar.resolve_repo_marks(self.radar.load_outcomes(), repo)


class DeferralTests(StoreCase):
    def test_create_retry_edit_and_clear_only_the_watch(self):
        self.put(event(REPO, "tried", at(0)), notes={REPO: {"text": "untouched"}})
        original = self.stored()
        watch = {"until": " 2027-01-02 ", "reason": "\x00\ud800" + "a" * 510, "baseline_pushed_at": " 2026-12-01 "}
        saved = self.radar.set_outcome_deferral(REPO.upper(), watch, now=at(1))["deferral"]
        self.assertEqual(saved, dict(until="2027-01-02", reason="a" * 500, on_activity="none",
                                     baseline_pushed_at="2026-12-01", baseline_activity_changed_at=None,
                                     created_at=at(1), updated_at=at(1)))
        with mock.patch.object(self.radar, "atomic_write_json") as write:
            self.radar.set_outcome_deferral(REPO, saved, now=at(2))
            write.assert_not_called()
        changed = self.radar.set_outcome_deferral(REPO, {}, now=at(3))["deferral"]
        self.assertEqual((changed["created_at"], changed["updated_at"], changed["on_activity"]),
                         (at(1), at(3), "any_push"))
        self.assertIsNone(self.radar.set_outcome_deferral(REPO, None)["deferral"])
        self.assertEqual(self.stored(), dict(original, deferrals={}))

    def test_deferral_only_appears_in_resolved_marks_and_is_a_copy(self):
        self.radar.set_outcome_deferral(REPO, {}, now=at(2))
        data = self.stored()
        row = self.radar.resolve_all_marks(data)[REPO]
        self.assertEqual(row["at"], at(2))
        row["deferral"]["reason"] = "changed"
        self.assertEqual(data["deferrals"][REPO]["reason"], "")
        self.assertFalse(self.radar.read_outcomes())
        self.radar.set_outcome_deferral(REPO, None)
        self.assertFalse(self.studio.marks())

    def test_invalid_watches_block_all_writes(self):
        bad = [{"until": d} for d in ("20261201", "2026-02-29", "2026-1-01", 1)]
        bad.extend([{"on_activity": "none"}, {"on_activity": "other"}, {"reason": 2}, {"baseline_pushed_at": []}])
        for value in bad + [{"baseline_activity_changed_at": " "}, {"baseline_pushed_at": "x" * 65}, 1]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.radar.set_outcome_deferral(REPO, value)
        for watches in [[], {"": {"on_activity": "any_push"}}, {REPO.upper(): {"until": "2027-01-01"}},
                        *({REPO: v} for v in bad + [None, {}, {"until": "2027-01-01", "created_at": 42}])]:
            data = {"events": {}, "deferrals": watches}
            Path(self.path()).write_text(json.dumps(data))
            with self.subTest(watches=watches), self.assertRaises(self.radar.OutcomesUnreadable):
                self.radar.set_verdict(REPO, "useful")
            self.assertEqual(self.stored(), data)

    def test_weekly_collection_does_not_refresh_a_sticky_update_before_or_after_deferring(self):
        weekly = dict(activity_kind="substantive_update", pushed_at="2026-12-22", recorded_at="2026-12-27")
        daily = dict(activity_kind="substantive_update", activity_changed_at="2026-12-23")
        for start in ("2026-12-24", "2026-12-28"):
            watch = dict(on_activity="substantive_update", updated_at=start, baseline_pushed_at="2026-12-22",
                         baseline_activity_changed_at="2026-12-23")
            self.assertEqual(self.radar.evaluate_deferral(watch, **daily, weekly_activity=weekly)["state"], "active")
            fresh = dict(weekly, pushed_at="2026-12-29")
            self.assertEqual(self.radar.evaluate_deferral(watch, **daily, weekly_activity=fresh)["state"], "active")
            self.assertEqual(self.radar.evaluate_deferral(watch, weekly_activity=fresh)["state"], "due")

    def test_stale_baselines_and_restoring_due_watches(self):
        watch = self.radar.set_outcome_deferral(REPO, {"baseline_pushed_at": at(0)}, now=at(2))["deferral"]
        self.assertEqual(self.radar.evaluate_deferral(watch, pushed_at=at(1))["state"], "active")
        self.radar.set_outcome_deferral(REPO, None)
        prior = self.radar.set_outcome_deferral(REPO, {}, now=at(2))["deferral"]
        self.radar.set_outcome_deferral(REPO, None)
        restored = self.radar.set_outcome_deferral(REPO, prior, now=at(4))["deferral"]
        self.assertEqual(restored, prior)
        self.assertEqual(self.radar.evaluate_deferral(restored, pushed_at=at(3))["state"], "due")
        changed = self.radar.set_outcome_deferral(REPO, dict(created_at=at(0), reason="again"), now=at(5))
        self.assertEqual(changed["deferral"], dict(prior, updated_at=at(5), reason="again"))
        for stamp in ("", "invalid", "1" * 65, None):
            with self.assertRaises(ValueError):
                self.radar.set_outcome_deferral(REPO, {"updated_at": stamp})

    def test_undo_edit_restores_the_push_that_woke_the_watch(self):
        def save(fields, minute, expected):
            watch = self.radar.set_outcome_deferral(REPO, fields, now=at(minute))["deferral"]
            self.assertEqual(self.radar.evaluate_deferral(watch, pushed_at=at(2))["state"], expected)
            return watch

        fields = dict(on_activity="any_push", baseline_pushed_at=at(0))
        prior = save(fields, 1, "due")
        save(dict(fields, reason="Later"), 3, "active")
        self.assertEqual(save(prior, 4, "due"), prior)

        # Undo can also restore just the clock when the editable fields already match.
        save(dict(prior, updated_at=at(5)), 5, "active")
        self.assertEqual(save(prior, 6, "due"), prior)

    def test_late_poll_distinguishes_pre_watch_pushes_from_metadata_edits(self):
        cases = [(None, "2026-12-20", "active"),
                 ("2026-12-01", "2026-12-20", "active"),
                 ("2026-12-20", "2026-12-20", "due"),
                 (None, "2026-12-25", "due"),
                 (None, None, "due")]
        for trigger in ("any_push", "substantive_update"):
            for baseline, pushed, expected in cases:
                with self.subTest(trigger=trigger, baseline=baseline, pushed=pushed):
                    watch = dict(on_activity=trigger, baseline_pushed_at=baseline, updated_at="2026-12-24")
                    result = self.radar.evaluate_deferral(watch, pushed_at=pushed, activity_changed_at="2026-12-27",
                                                         activity_kind="substantive_update")
                    self.assertEqual(result["state"], expected)

    def test_utc_instants_dates_and_first_enrichment(self):
        evaluate = self.radar.evaluate_deferral
        self.assertIsNone(evaluate(None))
        watch = dict(on_activity="any_push", created_at=at(0), updated_at=at(3), until="2026-12-02")
        for stamp in (at(2), "2026-12-01", "2026-12-01T13:03:00+01:00"):
            self.assertEqual(evaluate(watch, today=at(4), pushed_at=stamp, activity_changed_at=stamp,
                                      weekly_activity={"pushed_at": stamp})["state"], "active")
        self.assertEqual(evaluate(watch, today="2026-12-02", pushed_at=at(4))["reasons"],
                         ["date_reached", "new_activity"])
        self.assertEqual(evaluate(watch, today=at(3), weekly_activity={"pushed_at": "2026-12-02"})["state"], "due")
        watch.update(on_activity="substantive_update", until=None)
        self.assertEqual(evaluate(watch, pushed_at=at(4), activity_changed_at=at(4))["state"], "active")
        for kwargs in ({"activity_kind": "substantive_update", "activity_changed_at": at(4)},
                       {"weekly_activity": {"activity_kind": "substantive_update", "pushed_at": at(4)}}):
            self.assertEqual(evaluate(watch, **kwargs)["reasons"], ["substantive_update"])


class VerdictTests(StoreCase):
    def test_toggle_cannot_reset_verdict_age(self):
        self.put(event(REPO, "irrelevant", at(1)), event(REPO, "tried", at(9)))
        record = self.resolved()
        self.assertEqual((record["verdict_at"], record["at"]), (at(1), at(9)))

    def test_subject_key_shapes(self):
        parse = self.radar.parse_subject_key
        self.assertEqual(parse("Owner/Repo"), ("owner/repo", None))
        self.assertEqual(parse("Owner/Repo::Tools/A"), ("owner/repo", "tools/a"))
        for key in (None, "Repo", "a/b/c", "a/b::", "a/b::/x", "a/b::x/", "a/b::x//y",
                    "a/b::x/./y", "a/b::x/../y", "a/b::.", "a/b::x\\y", "a/b::" + "a"*161):
            self.assertFalse(self.radar.is_subject_key(key), key)

    def test_metadata_update_clear_and_idempotence(self):
        key = "a/b::x"
        self.radar.set_verdict(key, "irrelevant", now=at(1), meta={"reason_code": "maturity"})
        before = self.stored()
        self.radar.set_verdict(key, "irrelevant", now=at(2))
        self.assertEqual(self.stored(), before)
        self.assertEqual(self.radar.resolve_verdict_meta(before, key.upper()),
                         dict(verdict="irrelevant", reason_code="maturity", recorded_at=at(1)))
        with self.assertRaises(ValueError):
            self.radar.record_mark(key, "useful", note="new", meta={"pushed_at": "bad"})
        self.assertEqual(self.stored(), before)
        self.radar.record_mark(key, "irrelevant", now=at(3))
        self.assertEqual(self.stored()["verdict_meta"][key], dict(before["verdict_meta"][key], recorded_at=at(3)))
        self.radar.record_mark(key, "useful", meta={"head_sha": "abcdef1"})
        self.assertEqual(self.stored()["verdict_meta"][key]["verdict"], "useful")
        self.radar.set_verdict(key, "irrelevant")
        self.assertNotIn(key, self.stored()["verdict_meta"])
        self.radar.record_mark(key, "irrelevant", meta={})
        self.radar.set_verdict(key, None)
        self.assertNotIn(key, self.radar.resolve_all_verdict_meta(self.stored()))

    def test_unreadable_metadata_prevents_edits(self):
        entry = dict(verdict="irrelevant", recorded_at=at(1))
        self.put(event("a/b", "irrelevant", at(1)))
        events = self.stored()["events"]
        for metadata in [[], None, {"a/b": 5}, {"x/orphan": entry}, {"a/b": dict(entry, verdict="useful")},
                         {"a/b": dict(entry, head_sha="zz not a sha")}, {"a/b": dict(entry, head_sha="abc")},
                         {"a/b": dict(entry, pushed_at="2025-01-01")}, {"a/b": dict(entry, recorded_at="2025-01-01T01:02:03")}, {"A/B": entry}, {"a/b": {}}, {"a/b": dict(entry, extra=1)},
                         {"a/b": dict(entry, recorded_at="never")}, {"a/b": dict(entry, head_sha="")},
                         {"a/b": dict(entry, reason_code="unknown")}, {"a/b": dict(entry, pushed_at=False)}]:
            data = dict(events=events, verdict_meta=metadata)
            self.assertEqual(self.radar.resolve_all_verdict_meta(data), {})
            self.assertIsNone(self.radar.resolve_verdict_meta(data, "a/b"))
            Path(self.path()).write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(self.radar.OutcomesUnreadable):
                self.radar.set_verdict("a/b", "useful")
            self.assertEqual(self.stored(), data)

    def test_legacy_writers_cannot_publish_orphaned_metadata(self):
        self.radar.set_verdict("a/b", "irrelevant", now=at(0), meta={"reason_code": "other"})
        self.radar.set_outcome_state("a/b", "useful", True, now=at(1))
        self.assertEqual(self.radar.load_outcomes_strict()["verdict_meta"], {})
        self.radar.set_verdict("a/b", "useful", now=at(1), meta={})
        with mock.patch.object(self.radar, "_outcome_stamp", return_value=at(2)):
            self.radar.record_outcome("a/b", "irrelevant", source="studio")
        self.assertEqual(self.radar.load_outcomes_strict()["verdict_meta"], {})

    def test_a_verdict_displaces_every_record_of_the_other(self):
        for chosen, displaced in (("useful", "irrelevant"), ("irrelevant", "useful")):
            with self.subTest(chosen=chosen):
                self.put(event(REPO, displaced, at(0), count=3), event(REPO, "tried", at(1)))
                record = self.radar.set_verdict(REPO, chosen, now=at(5))
                self.assertEqual(self.states(), {chosen, "tried"})
                self.assertEqual((record["verdict"], record["tried"]), (chosen, True))

    def test_clearing_the_verdict_clears_every_count_and_leaves_the_toggles(self):
        self.put(event(REPO, "useful", at(0), count=4), event(REPO, "investigate", at(1)))
        self.assertIsNone(self.radar.set_verdict(REPO, None)["verdict"])
        self.assertEqual(self.states(), {"investigate"})

    def test_a_flip_is_published_once(self):
        # A reader takes no lock, so two writes would let it see a repo with no verdict in between.
        self.put(event(REPO, "useful", at(0), count=2))
        with mock.patch.object(self.radar, "atomic_write_json", wraps=self.radar.atomic_write_json) as write:
            self.radar.set_verdict(REPO, "irrelevant")
        self.assertEqual(write.call_count, 1)

    def test_the_same_verdict_again_changes_nothing(self):
        self.radar.set_verdict(REPO, "useful", now=at(0))
        before = self.stored()
        self.radar.set_verdict("Owner/Repo1", "useful", now=at(9))
        self.assertEqual(self.stored(), before)

    def test_choosing_the_verdict_that_had_lost_dates_it_now(self):
        self.put(event(REPO, "useful", at(0)), event(REPO, "irrelevant", at(1)))
        self.assertEqual(self.radar.set_verdict(REPO, "useful", now=at(9))["verdict"], "useful")
        self.assertEqual(self.states(), {"useful"})
        kept = self.stored()["events"][f"{REPO}|useful"]
        self.assertEqual((kept["first_at"], kept["last_at"]), (at(0), at(9)))

    def test_an_unknown_verdict_or_state_is_refused(self):
        for call in (lambda: self.radar.set_verdict(REPO, "tried"),
                     lambda: self.radar.set_outcome_state(REPO, "wonderful", True),
                     lambda: self.radar.set_verdict(" ", "useful")):
            with self.assertRaises(ValueError):
                call()
        self.assertFalse(os.path.exists(self.path()))


class ToggleTests(StoreCase):
    def test_every_combination_of_toggles_stands_beside_the_verdict(self):
        self.radar.set_verdict(REPO, "useful", now=at(0))
        verdict = self.stored()["events"][f"{REPO}|useful"]
        for bits in range(8):
            wanted = {state for index, state in enumerate(TOGGLES) if bits >> index & 1}
            for state in TOGGLES:
                record = self.radar.set_outcome_state(REPO, state, state in wanted)
            with self.subTest(wanted=wanted):
                self.assertEqual(self.states(), {"useful"} | wanted)
                self.assertEqual({"investigate": record["want"], "tried": record["tried"],
                                  "already-known": record["known"]}, {s: s in wanted for s in TOGGLES})
                self.assertEqual(self.stored()["events"][f"{REPO}|useful"], verdict)

    def test_setting_twice_neither_counts_nor_moves_the_time(self):
        self.radar.set_outcome_state(REPO, "tried", True, now=at(0))
        before = self.stored()
        self.radar.set_outcome_state(REPO, "tried", True, now=at(9))
        self.assertEqual(self.stored(), before)

    def test_turning_off_removes_every_count(self):
        self.put(event(REPO, "tried", at(0), count=5))
        self.radar.set_outcome_state(REPO, "tried", False)
        self.radar.set_outcome_state(REPO, "tried", False)
        self.assertEqual(self.stored()["events"], {})


class NoteTests(StoreCase):
    def test_flipping_a_legacy_verdict_keeps_its_note_in_the_same_write(self):
        for flip in (self.radar.set_verdict, self.radar.record_mark):
            with self.subTest(flip=flip.__name__):
                self.put(event(REPO, "useful", at(0), note="keep me"))
                with mock.patch.object(self.radar, "atomic_write_json", wraps=self.radar.atomic_write_json) as write:
                    flip(REPO, "irrelevant", now=at(1))
                self.assertEqual(write.call_count, 1)
                self.assertEqual(self.stored()["notes"][REPO], {"text": "keep me", "updated_at": at(1)})
                self.assertEqual(self.resolved()["note"], "keep me")

    def test_clearing_a_toggle_keeps_the_latest_legacy_note(self):
        for older in ("", "stale"):
            with self.subTest(older=older):
                self.put(event(REPO, "already-known", at(0), note=older),
                         event(REPO, "tried", at(1), note="latest"))
                self.radar.set_outcome_state(REPO, "tried", False, now=at(2))
                self.assertEqual(self.stored()["notes"][REPO], {"text": "latest", "updated_at": at(2)})
                self.assertEqual(self.resolved()["note"], "latest")

    def test_withdrawing_the_final_count_keeps_the_legacy_note(self):
        self.put(event(REPO, "useful", at(0), count=2, note="remember"))
        self.radar.withdraw_outcome(REPO, "useful")
        self.assertNotIn("notes", self.stored())
        self.radar.withdraw_outcome(REPO, "useful")
        self.assertEqual(self.states(), set())
        self.assertEqual(self.resolved()["note"], "remember")

    def test_removing_a_legacy_event_respects_a_cleared_note(self):
        notes = {REPO: {"text": "", "updated_at": at(1)}}
        self.put(event(REPO, "tried", at(0), note="old"), notes=notes)
        self.radar.set_outcome_state(REPO, "tried", False, now=at(2))
        self.assertEqual(self.stored()["notes"], notes)
        self.assertEqual(self.resolved()["note"], "")

    def test_legacy_notes_follow_recorded_instants_including_first_at_only(self):
        earlier = event(REPO, "tried", "2026-01-01T10:00:00+02:00", note="earlier")
        later = event(REPO, "useful", "2026-01-01T09:00:00Z", note="later")
        self.put(later, earlier)
        self.assertEqual(self.resolved()["note"], "later")
        latest = event(REPO, "investigate", "2026-01-01T09:30:00Z", note="latest")
        del latest["last_at"]
        self.put(latest, later, earlier)
        self.assertEqual(self.resolved()["note"], "latest")
        self.assertEqual([e["note"] for e in self.radar.read_outcomes()], ["earlier", "later", "latest"])

    def test_a_note_survives_flips_and_clears_and_touches_no_event(self):
        self.put(event(REPO, "useful", at(0), count=2), event(REPO, "tried", at(1)))
        events = self.stored()["events"]
        self.radar.set_outcome_note(REPO, "try the proxy", now=at(5))
        self.assertEqual(self.stored()["events"], events)
        for verdict in ("irrelevant", "useful", None):
            self.assertEqual(self.radar.set_verdict(REPO, verdict)["note"], "try the proxy")
        self.radar.set_outcome_state(REPO, "tried", False)
        self.assertEqual(self.stored()["notes"], {REPO: {"text": "try the proxy", "updated_at": at(5)}})

    def test_a_repo_can_have_a_note_and_no_mark(self):
        record = self.radar.set_outcome_note("Owner/Quiet", "only a note", now=at(3))
        self.assertEqual(record, {"name": "owner/quiet", "verdict": None, "verdict_at": "", "want": False, "tried": False,
                                  "known": False, "note": "only a note", "deferral": None, "at": at(3)})
        self.assertEqual(self.studio.marks(), {"owner/quiet": record})
        self.radar.set_outcome_note("owner/quiet", "")
        self.assertEqual(self.studio.marks(), {})

    def test_a_cleared_note_does_not_come_back_from_an_older_event(self):
        self.put(event(REPO, "useful", at(0), note="older"), event(REPO, "tried", at(1), note="newest"),
                 event(REPO, "investigate", at(2)))
        self.assertEqual(self.resolved()["note"], "newest")
        self.assertEqual(self.radar.set_outcome_note(REPO, "")["note"], "")
        self.assertEqual(self.stored()["notes"][REPO]["text"], "")
        self.assertEqual(self.stored()["events"][f"{REPO}|tried"]["note"], "newest")
        self.assertEqual(self.radar.set_verdict(REPO, "irrelevant")["note"], "")

    def test_a_note_is_tidied_and_capped(self):
        self.assertEqual(self.radar.set_outcome_note(REPO, "  one\r\ntwo\x00\x1b[31m\ud800 ")["note"], "one\ntwo[31m")
        long = self.radar.set_outcome_note(REPO, "x" * 5000)["note"]
        self.assertEqual(len(long), self.radar.OUTCOME_NOTE_MAX_CHARS)
        with self.assertRaises(ValueError):
            self.radar.set_outcome_note(REPO, None)


class StrictWriteTests(StoreCase):
    def test_malformed_entries_block_even_an_unrelated_toggle(self):
        key = "other/repo|useful"
        bad_events = [{"count": value} for value in ("bad", True, False, 0, -1, 1.5)]
        bad_events.extend([{"finding": "a/b"}, {"state": "tried"}])
        bad_events.extend({field: 1} for field in ("finding", "state", "first_at", "last_at", "source", "note"))
        damaged = [{"events": {key: entry}} for entry in bad_events]
        damaged.extend({"events": {bad_key: {}}} for bad_key in
                       ("", "|useful", "other/repo", "other/repo|unknown", "Other/Repo|useful", " a/b|tried"))
        damaged.extend({"events": {}, "notes": {"other/repo": entry}} for entry in
                       ({}, {"text": 42}, {"text": "", "updated_at": None}))
        damaged.extend({"events": {}, "notes": {name: {"text": "x"}}} for name in ("", " ", "Other/Repo"))
        path = Path(self.path())
        for data in damaged:
            with self.subTest(data=data):
                original = json.dumps(data).encode()
                path.write_bytes(original)
                with self.assertRaises(self.radar.OutcomesUnreadable):
                    self.radar.set_outcome_state(REPO, "tried", True)
                self.assertEqual(path.read_bytes(), original)

    def test_key_only_events_are_read_and_counted_without_rewriting_them(self):
        path = Path(self.path())
        original = json.dumps({"events": {f"{REPO}|useful": {"count": 2, "last_at": at(1)},
                                          f"{REPO}|tried": {}, "other/repo|useful": {}}}).encode()
        path.write_bytes(original)
        self.assertEqual(self.radar.outcome_summary()["useful"], 3)
        self.assertEqual(self.radar.read_outcomes(ident=REPO.upper(), state="useful"),
                         [{"finding": REPO, "state": "useful", "count": 2, "last_at": at(1)}])
        self.assertEqual(self.resolved()["verdict"], "useful")
        self.assertEqual(path.read_bytes(), original)

    def writes(self):
        radar = self.radar
        return {"verdict": lambda: radar.set_verdict(REPO, "useful"),
                "toggle": lambda: radar.set_outcome_state(REPO, "tried", True),
                "clear": lambda: radar.set_outcome_state(REPO, "tried", False),
                "note": lambda: radar.set_outcome_note(REPO, "x"),
                "typed mark": lambda: radar.record_mark(REPO, "useful"),
                "record": lambda: radar.record_outcome(REPO, "useful"),
                "withdraw": lambda: radar.withdraw_outcome(REPO, "useful")}

    def test_a_damaged_file_is_refused_and_left_as_it_was(self):
        damaged = (b"", b"{not json", b"\xff\xfe", b"[]", b"{}", b'{"events": []}', b'{"events": {"a/b|useful": 1}}',
                   b'{"events": {}, "notes": []}', b'{"events": {}, "notes": {"a/b": "text"}}')
        for content in damaged:
            for name, write in self.writes().items():
                with self.subTest(content=content, write=name):
                    with open(self.path(), "wb") as handle:
                        handle.write(content)
                    with self.assertRaises(self.radar.OutcomesUnreadable):
                        write()
                    with open(self.path(), "rb") as handle:
                        self.assertEqual(handle.read(), content)

    def test_a_file_that_cannot_be_opened_is_refused(self):
        os.mkdir(self.path())
        with self.assertRaises(self.radar.OutcomesUnreadable):
            self.radar.set_verdict(REPO, "useful")

    def test_the_studio_says_so_and_changes_nothing(self):
        with open(self.path(), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with self.assertRaises(self.module.StudioError) as caught:
            self.studio.change_mark({"name": REPO, "verdict": "useful"})
        self.assertEqual(caught.exception.status, 500)
        self.assertIn("nothing was changed", str(caught.exception))

    def test_changes_made_at_the_same_time_are_all_kept(self):
        changes = [threading.Thread(target=self.radar.set_outcome_state, args=(f"a/r{n}", state, True))
                   for n in range(6) for state in TOGGLES]
        for thread in changes:
            thread.start()
        for thread in changes:
            thread.join()
        self.assertEqual(len(self.stored()["events"]), len(changes))


class LearnerParityTests(StoreCase):
    def learner_label(self):
        labels = {mark["repo"]: mark["label"] for mark in self.studio.learner.real_marks(self.radar)}
        return {1: "useful", 0: "irrelevant", None: None}[labels.get(REPO)]

    def test_a_repo_with_both_verdicts_reads_as_the_learner_reads_it(self):
        useful, irrelevant = event(REPO, "useful", at(0)), event(REPO, "irrelevant", at(0))
        offset = T0.astimezone(timezone(timedelta(hours=5))).isoformat()
        pairs = {
            "newer useful": (irrelevant, dict(useful, last_at=at(1))),
            "newer not useful": (useful, dict(irrelevant, last_at=at(1))),
            "tie, useful written last": (irrelevant, useful),
            "tie, not useful written last": (useful, irrelevant),
            "one instant in two zones": (dict(useful, last_at=offset), irrelevant),
            "one instant in two zones, swapped": (dict(irrelevant, last_at=offset), useful),
            "later text, earlier instant": (dict(useful, last_at=offset), dict(irrelevant, last_at=at(-60))),
            "only a first time": (dict(useful, last_at="", first_at=at(3)), dict(irrelevant, last_at=at(1))),
            "newer one the learner does not read": (useful, dict(irrelevant, last_at=at(9), source="local")),
        }
        for name, pair in pairs.items():
            for events in (pair, pair[::-1]):
                with self.subTest(name, first=events[0]["state"]):
                    self.put(*events)
                    before = self.stored()
                    self.assertIsNotNone(self.learner_label())
                    self.assertEqual(self.resolved()["verdict"], self.learner_label())
                    self.assertEqual(self.radar.resolve_all_marks(before)[REPO], self.resolved())
                    self.assertEqual(self.stored(), before)

    def test_reading_never_changes_the_loaded_data(self):
        self.put(event(REPO, "useful", at(0), note="n"), event(REPO, "irrelevant", at(1)), notes={})
        data = self.radar.load_outcomes()
        before = copy.deepcopy(data)
        self.radar.resolve_all_marks(data)
        self.assertEqual(data, before)


class LearnerIsolationTests(StoreCase):
    def learner_view(self):
        learner = self.studio.learner
        real = learner.real_marks(self.radar)
        joined, lost = learner.join_marks(self.radar, self.radar.SETTINGS, real)
        return {"marks": list(real), "event_times": sorted(real.event_times), "joined": joined, "lost": lost,
                "bulk": learner.looks_bulk_written(real), "summary": learner.learning_summary(self.radar)}

    def test_deferrals_preserve_real_marks_event_times_and_bulk_detection(self):
        self.put(*(event(f"a/r{n}", "useful", at(0)) for n in range(9)))
        before = self.learner_view()
        for n in range(12):
            self.radar.set_outcome_deferral(f"a/r{n}", {}, now=at(0))
        self.assertEqual(self.learner_view(), before)
        self.assertFalse(before["bulk"])

    def change_everything_but_verdicts(self, repos):
        for repo in repos:
            for state in TOGGLES:
                self.radar.set_outcome_state(repo, state, True)
            self.radar.set_outcome_note(repo, "a note")
            self.radar.set_outcome_state(repo, "tried", False)
            self.radar.set_outcome_note(repo, "")

    def test_toggles_and_notes_change_nothing_the_learner_reads(self):
        # The ninth verdict is one short of a bulk write, so one stray verdict time would show.
        repos = [f"owner/repo{n}" for n in range(1, 10)]
        self.put(*(event(repo, "useful" if n % 2 else "irrelevant", (T0 + timedelta(seconds=n)).isoformat())
                   for n, repo in enumerate(repos)))
        rows = [{"full_name": repo, "stars": 5, "sources": "library"} for repo in repos[:6]]
        self.radar.SETTINGS["learning.record_impressions"] = True
        self.studio.learner.record_impression(self.radar, "an idea", rows, T0 - timedelta(days=3))

        before = self.learner_view()
        self.assertEqual((len(before["marks"]), len(before["joined"]), before["bulk"]), (9, 6, False))
        self.change_everything_but_verdicts(repos + [f"new/repo{n}" for n in range(12)])
        self.assertEqual(self.learner_view(), before)

    def test_a_bulk_write_stays_one(self):
        self.put(*(event(f"a/r{n}", "useful", at(0)) for n in range(10)))
        self.assertTrue(self.learner_view()["bulk"])
        self.change_everything_but_verdicts([f"a/r{n}" for n in range(10)])
        self.assertTrue(self.learner_view()["bulk"])


class ApiTests(StoreCase):
    call = test_studio.ServerTests.call
    WRITE = {"Content-Type": "application/json", "X-GitRadar-Studio": "tok"}

    def setUp(self):
        super().setUp()
        self.server = self.module.make_server(self.studio, 0, token="tok")
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, **body):
        status, text = self.call("POST", "/api/mark", body, self.WRITE)
        return status, json.loads(text)

    def axes(self, answer):
        return tuple(answer["record"][axis] for axis in ("verdict", "want", "tried", "known", "note"))

    def test_restore_verdict_after_clear_preserves_original_evidence(self):
        name = "evil/tool::skills/a"
        meta = dict(verdict="irrelevant", reason_code="security_concern", head_sha="abc1234",
                    pushed_at=at(1), recorded_at=at(2))
        self.radar.set_verdict(name, "irrelevant", now=at(2), meta=meta)
        self.assertEqual(self.studio.data()["verdictMeta"][name], meta)
        self.assertIsNone(self.post(name=name, verdict=None)[1]["verdict_meta"])
        for bad in (None, [], {}, dict(meta, head_sha=[]), dict(meta, verdict="useful"),
                    dict(meta, verdict=[]), dict(meta, recorded_at="bad"), dict(meta, extra="bad")):
            self.assertEqual(self.post(name=name, verdict="notforme", verdict_meta=bad)[0], 400)
        for change in (dict(verdict=None), dict(note="other"), dict(verdict="notforme", reason_code="maturity")):
            self.assertEqual(self.post(name=name, verdict_meta=meta, **change)[0], 400)
        status, restored = self.post(name=name, verdict="notforme", verdict_meta=meta)
        self.assertEqual((status, restored["verdict_meta"], restored["record"]["verdict_at"]), (200, meta, at(2)))
        self.assertEqual(self.radar.load_outcomes_strict()["verdict_meta"][name], meta)
        changed = self.post(name=name, verdict="notforme", reason_code="maturity")[1]["verdict_meta"]
        self.assertEqual((changed["reason_code"], changed["head_sha"]), ("maturity", "abc1234"))
        flipped = self.post(name=name, verdict="useful")[1]["verdict_meta"]
        self.assertIsNone(flipped["reason_code"])

    def test_each_kind_of_change_touches_its_own_axis(self):
        steps = [({"verdict": "useful"}, ("useful", False, False, False, "")),
                 ({"toggle": "want", "value": True}, ("useful", True, False, False, "")),
                 ({"note": " mine "}, ("useful", True, False, False, "mine")),
                 ({"verdict": "notforme"}, ("irrelevant", True, False, False, "mine")),
                 ({"toggle": "known", "value": True}, ("irrelevant", True, False, True, "mine")),
                 ({"toggle": "tried", "value": True}, ("irrelevant", True, True, True, "mine")),
                 ({"toggle": "want", "value": False}, ("irrelevant", False, True, True, "mine")),
                 ({"verdict": None}, (None, False, True, True, "mine")),
                 ({"note": ""}, (None, False, True, True, ""))]
        for change, expected in steps:
            with self.subTest(change=change):
                status, answer = self.post(name="Owner/Repo1", **change)
                self.assertEqual((status, self.axes(answer)), (200, expected))
                self.assertEqual(answer["marks"], answer["summary"])

    def test_a_bad_request_is_refused_and_writes_nothing(self):
        bad = [{}, {"verdict": "irrelevant"}, {"verdict": ["useful"]}, {"verdict": False}, {"toggle": "useful", "value": True},
               {"toggle": "want"}, {"toggle": "want", "value": 1}, {"toggle": "want", "value": "true"},
               {"toggle": "want", "value": None}, {"toggle": {}, "value": True}, {"note": None}, {"note": 3},
               {"verdict": "useful", "note": "x"}, {"verdict": None, "mark": "useful"}, {"value": True},
               {"mark": None, "undo": None}, {"mark": "useful", "undo": "love-it"}, {"mark": "love-it", "undo": "useful"},
               {"mark": ["useful"]}]
        for change in bad:
            with self.subTest(change=change):
                status, answer = self.post(name=REPO, **change)
                self.assertEqual(status, 400, answer)
        for name in ("owner", "owner/repo1\n", "../repo", "owner/..", "./repo", "owner/.", "a/b/c", "", None, 7, ["a/b"]):
            with self.subTest(name=name):
                self.assertEqual(self.post(name=name, verdict="useful")[0], 400)
        self.assertFalse(os.path.exists(self.path()))
        self.assertEqual(self.post(name="owner/.github", verdict="useful")[0], 200)

    def test_an_older_page_changes_only_the_axis_it_names(self):
        self.post(name=REPO, mark="useful")
        _, answer = self.post(name=REPO, mark="tried", undo="useful")
        self.assertEqual(self.axes(answer)[:3], ("useful", False, True))
        _, answer = self.post(name=REPO, mark="notforme", undo="tried")
        self.assertEqual(self.axes(answer)[:3], ("irrelevant", False, True))
        _, answer = self.post(name=REPO, mark=None, undo="tried")
        self.assertEqual((self.axes(answer)[:3], answer["mark"]), (("irrelevant", False, False), None))

    def test_a_refused_undo_leaves_the_mark_unwritten(self):
        self.radar.record_outcome(REPO, "useful")
        before = self.stored()
        self.assertEqual(self.post(name=REPO, mark="love-it", undo="useful")[0], 400)
        self.assertEqual(self.stored(), before)

    def test_the_summary_counts_events_repos_and_verdicts_apart(self):
        self.put(event("a/one", "useful", at(0), count=3), event("a/one", "tried", at(1)),
                 event("a/two", "irrelevant", at(2)), event("a/both", "useful", at(3)),
                 event("a/both", "irrelevant", at(4)), event("a/local", "useful", at(5), source="local"),
                 notes={"a/note": {"text": "only", "updated_at": at(6)}, "a/gone": {"text": "", "updated_at": at(6)}})
        status, text = self.call("GET", "/api/marks", headers={"X-GitRadar-Studio": "tok"})
        self.assertEqual(status, 200)
        answer = json.loads(text)
        summary = answer["summary"]
        self.assertEqual((summary["event_count"], summary["count"], summary["repo_count"]), (8, 8, 5))
        self.assertEqual(summary["verdict_counts"], {"useful": 2, "irrelevant": 2})
        self.assertEqual(summary["learning"]["real"], 3)
        self.assertEqual(set(answer["marks"]), {"a/one", "a/two", "a/both", "a/local", "a/note"})
        self.assertEqual(set(answer["marks"]["a/one"]), {"name", "verdict", "verdict_at", "want", "tried", "known", "note", "deferral", "at"})
        data = self.studio.data()
        self.assertEqual((data["marks"], data["realMarks"]), (answer["marks"], summary))

    def test_a_note_cannot_end_the_script_it_is_embedded_in(self):
        self.radar.set_outcome_note(REPO, "</script><!--<script>")
        page = self.call("GET", "/")[1]
        embedded = page.split("window.GR_DATA=", 1)[1].split(";window.GR_ICONS=", 1)[0]
        self.assertNotIn("<", embedded)
        self.assertEqual(json.loads(embedded)["marks"][REPO]["note"], "</script><!--<script>")

    def test_the_agent_is_never_sent_a_note(self):
        sent = []

        def opener(request, timeout):
            sent.append(request.data.decode())
            raise OSError("stop here")

        agent = self.module.Agent({"studio.agent_url": "http://127.0.0.1:9/v1"})
        context = {"repo": {"name": REPO, "why": "kept", "marks": {"verdict": "useful", "note": "private words"}},
                   "repos": [{"note": "private words"}]}
        with self.assertRaises(self.module.StudioError):
            agent.ask("why?", REPO, context, opener=opener)
        self.assertIn("kept", sent[0])
        self.assertNotIn("private words", sent[0])


class CommandLineTests(MarkCase):
    def mark(self, *args, code=0):
        done = self.run_index("mark", *args)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout if code == 0 else done.stderr

    def states(self, repo="acme/tool"):
        return {key.split("|")[1] for key in self.outcomes()["events"] if key.startswith(repo + "|")}

    def test_the_words_and_their_aliases_reach_their_states(self):
        words = {"useful": "useful", "not-useful": "irrelevant", "tried": "tried", "want-to-try": "investigate",
                 "investigate": "investigate", "known": "already-known", "already-known": "already-known"}
        for word, state in words.items():
            with self.subTest(word=word):
                self.mark(f"acme/{word}", word)
                self.assertEqual(self.states(f"acme/{word}"), {state})

    def test_a_verdict_replaces_the_other_and_a_toggle_leaves_it_alone(self):
        self.mark("acme/tool", "useful")
        self.mark("acme/tool", "useful")
        verdict = self.event("acme/tool", "useful")
        self.mark("acme/tool", "want-to-try")
        self.assertEqual(self.event("acme/tool", "useful"), verdict)
        self.mark("acme/tool", "not-useful")
        self.assertEqual(self.states(), {"irrelevant", "investigate"})

    def test_clear_takes_back_one_mark_however_often_it_was_made(self):
        for word in ("useful", "useful", "tried"):
            self.mark("acme/tool", word)
        self.assertIn("nothing to clear", self.mark("acme/tool", "not-useful", "--clear"))
        self.assertEqual(self.states(), {"useful", "tried"})
        self.mark("acme/tool", "useful", "--clear")
        self.assertEqual(self.states(), {"tried"})

    def test_clearing_the_verdict_that_counts_does_not_bring_back_an_older_one(self):
        os.makedirs(self.data)
        with open(os.path.join(self.data, "outcomes.json"), "w", encoding="utf-8") as handle:
            json.dump({"schema": 1, "events": {
                "acme/tool|irrelevant": event("acme/tool", "irrelevant", at(0), count=2),
                "acme/tool|useful": event("acme/tool", "useful", at(1))}}, handle)
        self.mark("acme/tool", "useful", "--clear")
        self.assertEqual(self.states(), set())

    def test_one_note_per_repo_is_kept_shown_and_cleared(self):
        self.assertIn("note: first", self.mark("acme/tool", "useful", "--note", "first"))
        self.assertIn("note: first", self.mark("acme/tool", "tried"))
        self.assertIn("note: second", self.mark("acme/tool", "--note", "second"))
        self.mark("acme/quiet", "--note", "no mark here")
        listed = self.run_index("marks").stdout
        self.assertIn("second", listed)
        self.assertNotIn("first", listed)
        self.assertIn("no mark here", listed)
        self.assertIn("note: second", self.mark("acme/tool", "tried", "--clear"))
        self.assertNotIn("note:", self.mark("acme/tool", "--note", ""))
        self.assertEqual(self.outcomes()["notes"]["acme/tool"]["text"], "")
        self.assertNotIn("second", self.run_index("marks").stdout)

    def test_clear_with_an_empty_note_is_refused_before_either_write(self):
        self.mark(REPO, "useful", "--note", "keep")
        path = Path(self.data, "outcomes.json")
        before = path.read_bytes()
        error = self.mark(REPO, "useful", "--clear", "--note", "", code=2)
        self.assertIn("one or the other", error)
        self.assertNotIn("Traceback", error)
        self.assertEqual(path.read_bytes(), before)

    def test_marks_lists_key_only_events_as_text_and_json(self):
        os.makedirs(self.data)
        path = Path(self.data, "outcomes.json")
        original = json.dumps({"events": {f"{REPO}|useful": {"count": 2, "last_at": at(1)}}}).encode()
        path.write_bytes(original)
        text = self.run_index("marks")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertRegex(text.stdout, r"owner/repo1\s+useful\s+x2")
        result = self.run_index("marks", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        answer = json.loads(result.stdout)
        self.assertEqual(answer["events"], [{"finding": REPO, "state": "useful", "count": 2, "last_at": at(1)}])
        self.assertEqual(answer["summary"]["useful"], 2)
        self.assertEqual(path.read_bytes(), original)
        self.assertIn(f"marked {REPO} useful (x3)", self.mark(REPO, "useful"))

    def test_a_mistyped_or_contradictory_line_is_refused_and_writes_nothing(self):
        lines = {("acme/tool", "useful", "--claer"): "--claer",
                 ("acme/tool", "useful", "-x"): "-x",
                 ("acme/tool", "useful", "--json"): "--json",
                 ("acme/tool", "useful", "--clear", "--note", "why"): "one or the other",
                 ("acme/tool", "useful", "--note"): "--note needs a value",
                 ("acme/tool", "useful", "--note", "a", "--note", "b"): "once",
                 ("acme/tool", "--clear"): "owner/name",
                 ("acme/tool",): "owner/name",
                 ("acme/tool", "useful", "tried"): "owner/name",
                 ("../tool", "useful"): "owner/name"}
        for line, words in lines.items():
            with self.subTest(line=line):
                self.assertIn(words, self.mark(*line, code=2))
        self.assertEqual(self.outcomes()["events"], {})

    def test_a_damaged_marks_file_is_refused_without_a_traceback(self):
        os.makedirs(self.data)
        path = os.path.join(self.data, "outcomes.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        for line in (("acme/tool", "useful"), ("acme/tool", "useful", "--clear"), ("acme/tool", "--note", "x")):
            with self.subTest(line=line):
                said = self.mark(*line, code=2)
                self.assertIn("nothing was changed", said)
                self.assertNotIn("Traceback", said)
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "{not json")


if __name__ == "__main__":
    unittest.main()
