import unittest
from test_gitradar import load_module

class RankVectorTests(unittest.TestCase):
    def test_fresh_and_stored_document_match(self):
        m = load_module('local_vector_format', 'scripts/gitradar-index.py', argv=['probe'])
        row = {'full_name': 'owner/project', 'description': 'CLI', 'topics': 'tui cli'}
        self.assertEqual(m.repo_text(row, row['full_name']), m.rank_text(row))

    def test_reuse_is_limited_to_validated_index_candidates(self):
        m = load_module('local_vector_reuse', 'scripts/gitradar-index.py', argv=['probe'])
        calls = []
        class Model:
            def encode(self, text, timeout=None):
                calls.append(text)
                return [0., 1.]
        q = Model()
        row = {'full_name': 'A/Repo', 'description': 'CLI', 'topics': 'tui cli'}
        cached = {'a/repo': (m.rank_text(row), [1., 0.])}
        with self.subTest(change=None):
            self.assertEqual(m.candidate_vector(q, dict(row), cached, 3), [1., 0.])
            self.assertFalse(calls)
        for change in ({'description': 'Web app'}, {'topics': 'web ui'}):
            with self.subTest(change=change):
                changed = dict(row, **change)
                self.assertEqual(m.candidate_vector(q, changed, cached, 3), [0., 1.])
                self.assertEqual(calls, [m.rank_text(changed)])
                calls.clear()
        self.assertEqual(m.candidate_vector(q, {'full_name': 'b/live'}, cached, 3), [0., 1.])
        self.assertEqual(calls, ['b/live'])
        self.assertEqual(m.candidate_vector(q, {'full_name': 'a/repo'}, None, 1), [0., 1.])
