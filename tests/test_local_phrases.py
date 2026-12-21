import unittest, json, io
from test_gitradar import load_module

class LocalPhrases(unittest.TestCase):
    def setUp(self):
        mod = load_module('local_phrase_test', 'scripts/gitradar-meaning.py', argv=['probe'])
        self.f = mod.Phrases('http://127.0.0.1:8080/v1/chat/completions', 'gitradar-local-phrases')

    def test_local_generation(self):
        def answer(req, timeout):
            payload=json.loads(req.data)
            self.assertEqual(payload['messages'][-1]['content'], 'example public request')
            self.assertIn('response_format', payload)
            return io.BytesIO(json.dumps({'choices':[{'message':{'content':'{"queries":["local search", "search index"]}'}}]}).encode())
        self.f.opener=answer
        self.assertEqual(self.f.ask('example public request')['phrases'], ['local search','search index'])

    def test_local_never_sends_to_remote(self):
        self.f.endpoint='https://example.org/v1/chat/completions'
        calls=[]
        self.f.opener=lambda *a,**k:calls.append(True)
        self.assertFalse(self.f.ask('public test')['phrases'])
        self.assertEqual(calls,[])

    def test_malformed_output_triggers_fallback(self):
        self.f.opener=lambda *a,**k:io.BytesIO(b'{"choices":[{"message":{"content":"bad prose output"}}]}')
        self.assertFalse(self.f.ask('public test')['phrases'])
