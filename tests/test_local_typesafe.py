import json
import unittest
from unittest.mock import patch
from test_gitradar import load_module
from test_idea_judge import load_judge


class TypeSafeTests(unittest.TestCase):
    def setUp(self):
        self.j = load_judge()
        self.settings = {'judge.enabled':True, 'judge.token_env':'TYPESAFE_API_KEY',
                         'judge.url':'https://api.typesafe.ai/v1/systemone',
                         'judge.model':'jev-1.16.0', 'judge.batch':10,
                         'judge.top':10, 'judge.timeout':5, 'judge.workers':1}
        self.rows = [dict(full_name='org/project',description='test',topics=['csv'],private_note='omit')]

    def test_disabled_and_wrong_destination(self):
        index = load_module('local_judge_index','scripts/gitradar-index.py')
        self.assertIsNone(index.open_judge({'judge.enabled':False}))
        with patch('subprocess.run') as worker:
            for url in ['https://other.invalid/v1/systemone','https://api.typesafe.ai.invalid/v1/systemone','http://api.typesafe.ai/v1/systemone']:
                judge = index.open_judge(dict(self.settings,**{'judge.url':url}),{'TYPESAFE_API_KEY':'fixture'})
                self.assertEqual(judge.judge('csv',self.rows,20)[0],{})
            worker.assert_not_called()

    def test_limits(self):
        with patch('subprocess.run') as worker:
            worker.return_value.stdout = '[0.85]'
            judge = self.j.TypeSafe(self.settings)
            self.assertEqual(judge.judge('csv',self.rows,12)[0],{'org/project':0.85})
            self.assertEqual(worker.call_args.kwargs['timeout'],5)
            self.assertNotIn('omit',worker.call_args.kwargs['input'])
            self.assertEqual(set(worker.call_args.kwargs['env']),{'HOME','LANG'})
            for data in ['[true]','[2]','[NaN]','[]','{}','not JSON']:
                worker.return_value.stdout=data
                self.assertEqual(judge.judge('csv',self.rows,12)[0],{})
            worker.reset_mock()
            for rows,seconds in [(self.rows*11,12),(self.rows,0.1)]:
                self.assertEqual(judge.judge('csv',rows,seconds)[0],{})
            worker.assert_not_called()

    def test_wire(self):
        with patch('http.client.HTTPSConnection') as conn:
            api=conn.return_value
            resp=api.getresponse.return_value
            resp.status=200
            resp.read.return_value=b'{"answers":{"r1":{"noul":0.87}}}'
            self.assertEqual(self.j.typesafe_post('Idea: csv',1,'fixture'),[0.87])
            self.assertEqual(conn.call_args.args[0],'api.typesafe.ai')
            method,path,body,headers=api.request.call_args.args
            self.assertEqual((method,path,headers['Authorization']),('POST','/v1/systemone','Bearer fixture'))
            self.assertEqual(json.loads(body)['questions']['r1']['type'],'noul')
            for code in [307,401,429,500]:
                resp.status=code
                with self.assertRaises(ValueError):
                    self.j.typesafe_post('Idea: csv',1,'fixture')
            self.assertEqual(api.request.call_count,5)
