import os
import unittest
from unittest.mock import patch
from test_gitradar import load_module

class IdeaAuth(unittest.TestCase):
    def setUp(self):
        self.idx = load_module('local_idea_auth', 'scripts/gitradar-index.py', argv=['probe'])

    def test_existing_login_only_for_default_variable(self):
        with patch.dict(os.environ, {}, clear=True):
            s = {'github.search_token_env': 'GITRADAR_GITHUB_TOKEN'}
            self.assertEqual(self.idx.search_token(s, 'existing-login'), 'existing-login')
            self.assertIsNone(self.idx.search_token({'github.search_token_env': 'CUSTOM'}, 'existing-login'))
            os.environ['GITRADAR_GITHUB_TOKEN'] = 'preferred'
            self.assertEqual(self.idx.search_token(s, 'existing-login'), 'preferred')

    def test_bearer_not_forwarded_on_redirect(self):
        with patch.object(self.idx.urllib.request, 'urlopen', side_effect=OSError) as send:
            self.idx.search_github(None, 'test', token='test-only')
            self.idx._fetch_repo('example/repo', 'test-only')
            self.assertEqual(send.call_count, 2)
            for call in send.call_args_list:
                request = call.args[0]
                self.assertEqual(request.host, 'api.github.com')
                self.assertIn('Authorization', request.unredirected_hdrs)
                self.assertNotIn('Authorization', request.headers)
