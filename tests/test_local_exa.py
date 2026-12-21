import json
import runpy
import unittest
from pathlib import Path
from unittest.mock import patch

W = runpy.run_path(str(Path(__file__).resolve().parents[1]/'scripts/gitradar-web.py'))

class ExaTest(unittest.TestCase):
    def test_only_model_terms(self):
        select = W['exa_term']
        for method in ['sentence','words']:
            self.assertIsNone(select('my idea',method,['csv sqlite']))
        self.assertIsNone(select('CSV sqlite!', 'model', ['csv sqlite','contact@example.invalid','http://localhost','a b c d e f','a\nb']))
        self.assertEqual(select('my idea','model',['bad','csv sqlite']), 'csv sqlite')

    def test_transport(self):
        with patch('http.client.HTTPSConnection') as conn:
            c = conn.return_value
            reply = c.getresponse.return_value
            reply.status = 200
            urls = ['github.com/X/One.js','github.com/x/one.js','github.com/topics/foo','github.com/o/n/issues','github.com.evil/a/b','other.com/x/y','github.com/a/..']
            reply.read.return_value = json.dumps({'results':[{'url':'https://'+url} for url in urls]}).encode()
            rows, state = W['exa_request']('csv sqlite',99,'dummy')
            self.assertEqual(state['state'],'ok')
            self.assertEqual([x['full_name'] for x in rows],['x/one.js'])
            self.assertEqual(conn.call_args.args[0],'api.exa.ai')
            method,path,body,headers = c.request.call_args.args
            self.assertEqual((method,path,headers['x-api-key']),('POST','/search','dummy'))
            self.assertEqual(json.loads(body),dict(query='csv sqlite',includeDomains=['github.com'],numResults=10,type='lite'))
            reply.status = 307
            self.assertEqual(W['exa_request']('csv sqlite',10,'dummy')[1]['state'],'refused')
            self.assertEqual(c.request.call_count,2)
            reply.status = 200
            reply.read.return_value = b'{}'
            self.assertEqual(W['exa_request']('csv sqlite',10,'dummy')[1]['state'],'failed')

    def test_limits(self):
        with patch('subprocess.run') as proc:
            proc.return_value.stdout='[[],{"state":"ok"}]'
            obj = W['ExaSearch'](99,10)
            obj.search('csv sqlite',timeout=3)
            obj.search('csv sqlite')
            self.assertEqual(proc.call_count,1)
            self.assertLessEqual(proc.call_args.kwargs['timeout'],3)
            self.assertEqual(set(proc.call_args.kwargs['env']),{'HOME','LANG'})
