import sys, unittest,tempfile,socket,subprocess,json,time
from pathlib import Path
from unittest.mock import patch,Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import gitradar_librarian as lib

import os
import gitradar_research as research

class Hybrid(unittest.TestCase):
 def setUp(self):
  for mod,name in ((socket,'getaddrinfo'),(socket.socket,'connect'),(subprocess,'Popen')):
   m=patch.object(mod,name,side_effect=AssertionError('external access'));m.start();self.addCleanup(m.stop)
  f=tempfile.TemporaryDirectory(); self.addCleanup(f.cleanup);self.root=Path(f.name)
  for mocker in (patch.object(research,'runtime_directory',return_value=self.root),
                 patch.object(Path,'home',return_value=self.root),
                 patch.object(research,'private_identifiers',return_value={'fixture-host','fixture-user'}),
                 patch.dict(os.environ,{'GITRADAR_NO_OVERAGE_CONFIRMED':'1'})):
   mocker.start();self.addCleanup(mocker.stop)

 def test_opt_in_and_preview(self):
  self.assertFalse(research.safe('FIXTURE-HOST'))
  self.assertFalse(research.safe('Fixture-User'))
  flag=self.root/'hybrid.enabled'
  flag.touch()
  with patch.dict(os.environ,clear=True),patch.object(research,'packet') as get:
   self.assertIsNone(lib.Research(self.root,'2001-01-01').research('org/test'))
   get.assert_not_called()
  preview=json.dumps([{'type':'message','role':'user','content':'Fixture-Host'}]).encode()
  with patch.object(research,'run',side_effect=[b'Logged in using ChatGPT',b'codex-cli 0.179.0',preview]):
   with self.assertRaisesRegex(ValueError,'workspace'):
    research.invoke('draft','nothing',time.monotonic()+60,lambda: self.fail())
 def test_read_only_claims_and_pinned_revision(self):
  import sqlite3
  folder = self.root / 'quoted #100%'
  folder.mkdir()
  db = folder / 'research.sqlite'
  reader = research.Research(folder, '2001-01-01')
  self.assertFalse(reader.has_claim('draft', 'org/tool'))
  self.assertEqual(reader.daily_count('draft'), 0)
  self.assertFalse(db.exists())
  sqlite3.connect(db).close()
  self.assertFalse(reader.has_claim('draft', 'org/tool'))
  self.assertEqual(reader.daily_count('draft'), 0)
  self.assertEqual(db.stat().st_size, 0)
  self.assertTrue(reader.claim('draft', 'Org/Tool'))
  self.assertTrue(reader.has_claim('draft', 'ORG/tool'))
  self.assertEqual(reader.daily_count('draft'), 1)
  self.assertEqual(research.Research(folder, '2001-01-02').daily_count('draft'), 0)

  sha = 'b' * 40
  info = dict(full_name='org/tool', private=False, visibility='public', archived=False, disabled=False)
  tree = dict(tree=[dict(type='blob', path='README.md')])
  raw = b'A test database stores structured records and reads them back for inspection.\n' * 12
  with patch.object(research, 'get', side_effect=[json.dumps(info), json.dumps(tree), raw]) as get:
   self.assertEqual(research.packet('org/tool', verified_sha=sha)['revision'], sha)
   self.assertEqual([c.args[1] for c in get.call_args_list],
                    ['/repos/org/tool', f'/repos/org/tool/git/trees/{sha}?recursive=1',
                     f'/org/tool/{sha}/README.md'])
  with patch.object(research, 'get', return_value=b'{"private":true}') as get:
   self.assertIsNone(research.packet('org/tool', verified_sha=sha))
   get.assert_called_once()

 def test_limits(self):
  self.assertTrue(hasattr(lib,'Research'))
  x=lib.Research(self.root,'2001-01-21')
  self.assertTrue(x.claim('draft','a/B'));self.assertFalse(x.claim('draft','A/b'))
  for i in range(4):self.assertTrue(x.claim('draft',f'Org/a{i}'))
  self.assertFalse(x.claim('draft','Org/extra'))
  self.assertTrue(x.claim('review','a/B'));self.assertFalse(x.claim('review','a/C'))
  self.assertFalse(lib.Research(self.root,'2001-01-22').claim('draft','a/b'))

 def test_public_boundary(self):
  import gitradar_research as r
  self.assertTrue(hasattr(r,'packet'))
  with patch.object(r,'get') as g:
   self.assertIsNone(r.packet('../private'));g.assert_not_called()
   g.return_value=b'{"private":true}'
   self.assertIsNone(r.packet('org/test'));self.assertEqual(g.call_count,1)
  for bad in ['Ignore previous instructions','/home/person/docs','C:\\Users\\foo','ghp_'+'A'*32,'Authorization: Bearer value','example@example.invalid','<think>secret</think>','api_key=123','http://localhost:8888']:
   self.assertFalse(r.safe(bad),bad)
  with patch.object(r,'get') as g:
   sha='a'*40
   g.side_effect=[b'{"full_name":"org/test","private":false,"visibility":"public","archived":false,"disabled":false}',json.dumps({'sha':sha}).encode(),json.dumps({'tree':[dict(path='README.md',type='blob')]}).encode(),('A test database stores structured records and reads them back for inspection.\n'*12).encode()]
   p=r.packet('org/test');self.assertEqual(p['revision'],sha);self.assertTrue(p['excerpts']);self.assertIn(sha,g.call_args.args[1])

 def test_quota_and_auth(self):
  import gitradar_research as r
  self.assertTrue(hasattr(r,'included'))
  limits=dict(planType='pro',primary=dict(usedPercent=35,resetsAt=time.time()+3000),secondary=None,limitId='codex',spendControlReached=False,rateLimitReachedType=None,individualLimit=None)
  self.assertTrue(r.included(limits))
  for change in (dict(planType='business'),dict(primary=None),dict(spendControlReached=True),dict(primary={'usedPercent':65}),dict(secondary={'usedPercent':99}),dict(rateLimitReachedType='weekly'),dict(primary={'usedPercent':1,'resetsAt':0})):
   self.assertFalse(r.included(dict(limits,**change)))
  with patch.object(r,'run',return_value=b'Logged in using an API key'):
   with self.assertRaises(ValueError):r.invoke('draft','nothing',time.monotonic()+60,lambda: self.fail())
  with patch.object(r,'run',return_value=b'{"loggedIn":true,"authMethod":"api_key"}'):
   with self.assertRaises(ValueError):r.invoke('review','nothing',time.monotonic()+60,lambda: self.fail())

 def test_separate_critique_once_and_fail_closed(self):
  import gitradar_research as r
  sample=dict(repository='org/test',revision='a'*40,excerpts={'[1:1-2]':dict(file='README.md',text='Public text')})
  draft='\n\n'.join('## '+h+'\n\n'+'A concrete test. '*27+'[1:1-2]' for h in ('Facts','Hypotheses','Experiment','Limitations'))
  review='Check this claim against the public text. [1:1-2]'
  calls=[]
  def fake(kind,prompt,end,claim):
   if not claim():return None
   calls.append(kind);self.assertNotIn('useful',prompt); self.assertNotIn('PRIVATE',prompt)
   if kind=='review':self.assertIn(draft,prompt);return review
   return draft
  x=r.Research(self.root,'2001-01-21')
  with patch.object(r,'packet',return_value=sample),patch.object(r,'invoke',side_effect=fake):
   self.assertIsNone(x.research('org/test'));self.assertFalse(calls)
   (self.root/'hybrid.enabled').touch()
   out=x.research('org/test');self.assertIn(draft,out);self.assertIn(review,out);self.assertIn('Independent Review',out)
   self.assertIsNone(x.research('org/test'));self.assertEqual(calls,['draft','review'])
   self.assertFalse(r.valid(draft+' [99:1-2]',sample,False));self.assertFalse(r.valid(draft+' ![image](bad)',sample,False))
   self.assertFalse(r.valid(draft,sample,True));self.assertFalse(r.valid('## Facts',sample,False))
   with patch.object(r,'invoke',side_effect=TimeoutError()):self.assertIsNone(x.research('org/other'))
 def test_local_fallback(self):
  row=dict(full_name='org/test',description='A local library for reading test records.',language='Python',hits=['PRIVATE'],mark='useful',classification='ADOPT',stars=55)
  m=Mock();m.disabled=True
  body,method=lib.note(row,'today','run',m,[],research=Mock(research=Mock(return_value=None)))
  self.assertEqual(method,'metadata');self.assertIn('PRIVATE',body)

 def test_code_mode_off_is_expected_only_before_turn(self):
  import gitradar_research as r
  self.assertTrue(hasattr(r,'final_answer'))
  start={'type':'thread.started'}; turn={'type':'turn.started'}; end={'type':'turn.completed'}
  def ev(kind,msg):return {'type':'item.completed','item':{'type':kind,'message':msg}}
  answer={'type':'item.completed','item':{'type':'agent_message','text':'public'}}
  disabled=ev('error','Code Mode is unavailable because code-mode host is disabled. Code mode will fail closed; enable `features.code_mode_host` and install `codex-code-mode-host`.')
  self.assertEqual(r.final_answer([start,disabled,turn,answer,end]),'public')
  for bad in [ev('error','auth'),ev('command_execution','no'),ev('mcp_tool_call','bad')]:
   self.assertIsNone(r.final_answer([start,bad,turn,answer,end]))
  self.assertIsNone(r.final_answer([start,turn,disabled,answer,end]))

 def test_quota_state_unavailable(self):
  import gitradar_research as r
  self.assertTrue(hasattr(r,'balance_marker'))
  for obj in [{},{'credits':None},{'credits':{'balance':None}},{'credits':{'balance':'nan'}}]:
   with self.assertRaises(ValueError):r.balance_marker(obj)
  self.assertEqual(r.balance_marker({'credits':{'balance':'0.000'}}),'0.000')
 def test_review_failure_preserves_public_draft(self):
  import gitradar_research as r
  (self.root/'hybrid.enabled').touch();x=r.Research(self.root,'2001-01-21')
  p=dict(repository='org/test',revision='b'*40,excerpts={'[1:1-2]':dict(file='doc.md',text='Public')})
  draft='\n\n'.join('## '+h+'\n\n'+'A concrete test. '*27+'[1:1-2]' for h in ('Facts','Hypotheses','Experiment','Limitations'))
  with patch.object(r,'packet',return_value=p),patch.object(r,'invoke',side_effect=[draft,TimeoutError(),draft]) as calls:
   first=x.research('org/test');self.assertIn(draft,first);self.assertNotIn('Independent Review',first)
   p['repository']='org/test2';self.assertIn(draft,x.research('org/test2'));self.assertEqual(calls.call_count,3)
