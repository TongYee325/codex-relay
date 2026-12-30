import unittest, tempfile, time, json, os, uuid, sys, sqlite3
from pathlib import Path
import relay as r
from engine import RPC

class Fake:
    def __init__(self,test):self.test=test
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def last(self,sid):return dict(id=self.test.tid,status='interrupted')
    def call(self,method,**args):
        t=self.test
        if method=='account/rateLimits/read':return t.info
        if method=='thread/resume':
            if t.change:t.emit('task_started',turn_id='other')
            return dict(thread=dict(id=t.sid,cwd=t.d,status=dict(type='idle')))
        if method=='turn/start':
            t.sent+=1
            if t.fail:raise RuntimeError('lost response')
            return dict(turn=dict(id='new'))
        raise AssertionError(method)
    def wait(self,*a):return dict(status='completed')

class Test(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.d=self.tmp.name
        self.old=r.HOME,r.ROOT
        r.HOME=Path(self.d)
        r.ROOT=r.HOME/'state'
        self.sid,self.tid=str(uuid.uuid4()),str(uuid.uuid4())
        self.path=r.HOME/'sessions/2026/12/31'/('rollout-test-'+self.sid+'.jsonl')
        self.path.parent.mkdir(parents=True)
        self.emit('session_meta',id=self.sid,cwd=self.d,source='cli')
        self.emit('task_started',turn_id=self.tid)
        self.emit('error',codex_error_info='usage_limit_exceeded')
        self.sent=0
        self.change=self.fail=False
        self.info=dict(rateLimits=dict(primary=dict(usedPercent=30,resetsAt=123)))
        r.arm(next(r.sessions()),1)
    def tearDown(self):
        r.HOME,r.ROOT=self.old
        self.tmp.cleanup()
    def emit(self,kind,**kw):
        with self.path.open('a') as f:
            print(json.dumps(dict(type='session_meta' if kind=='session_meta' else 'event_msg',payload=dict(type=kind,**kw))),file=f)
        os.utime(self.path,(1,1))
    def go(self):r.process(r.jobs()[0],lambda:Fake(self))
    def test_reset(self):
        self.info['rateLimits']['primary']['usedPercent']=100
        self.go()
        self.assertEqual(self.sent,0)
        self.assertGreater(r.jobs()[0]['due'],time.time())
        self.info['rateLimits']['primary']['usedPercent']=0
        r.update(self.sid,'监控中')
        self.go()
        self.assertEqual(self.sent,1)
    def test_week(self):
        self.info['rateLimits']['secondary']=dict(usedPercent=100,resetsAt=2000)
        self.assertEqual(r.delay(self.info,1),2045)
    def test_complete(self):
        self.emit('task_complete')
        self.go()
        self.assertEqual(self.sent,0)
    def test_abort(self):
        self.emit('turn_aborted')
        self.go()
        self.assertEqual(self.sent,0)
    def test_new(self):
        self.change=True
        self.go()
        self.assertEqual(self.sent,0)
    def test_duplicate(self):
        self.go()
        r.arm(next(r.sessions()),1)
        self.go()
        self.assertEqual(self.sent,1)
    def test_lost(self):
        self.fail=True
        self.go()
        self.go()
        self.assertEqual(self.sent,1)
        self.assertEqual(r.jobs()[0]['active'],0)
    def test_stopped(self):
        r.stop(self.sid)
        self.go()
        self.assertEqual(self.sent,0)
    def test_network(self):
        self.emit('error',message='429 Too Many Requests')
        self.go()
        self.assertEqual(self.sent,0)
    def test_content(self):
        self.emit('task_started',turn_id='other')
        self.emit('agent_message',message="You've hit your usage limit")
        self.assertIsNone(r.local(self.path,self.sid))
    def test_db(self):
        self.emit('task_complete')
        with sqlite3.connect(r.HOME/'thread_history_1.sqlite') as db:
            db.execute('CREATE TABLE thread_turns(thread_id,turn_id,status,error_json,rollout_ordinal)')
            db.execute('INSERT INTO thread_turns VALUES(?,?,?,?,1)',(self.sid,self.tid,'failed',json.dumps(dict(codexErrorInfo='usageLimitExceeded'))))
        db.close()
        self.go()
        self.assertEqual(self.sent,1)
    def test_pipe(self):
        code="""import sys,json
for l in sys.stdin:
 m=json.loads(l)
 if 'id' not in m:continue
 if m['method']=='turn/start':
  print(json.dumps(dict(method='turn/completed',params=dict(threadId='a',turn=dict(id='b',status='completed')))),flush=True)
 print(json.dumps(dict(id=m['id'],result={})),flush=True)
"""
        with RPC([sys.executable,'-u','-c',code]) as rpc:
            rpc.call('turn/start')
            self.assertEqual(rpc.wait('a','b')['status'],'completed')

    def test_names(self):
        f=r.HOME/'session_index.jsonl'
        f.write_text('bad\n'+'\n'.join(json.dumps(dict(id=self.sid,thread_name=n)) for n in ['old','新标题\n测试','']),encoding='utf8')
        self.assertEqual(r.titles([self.sid])[self.sid],'新标题 测试')
    def test_fallback(self):
        db=sqlite3.connect(r.HOME/'state_5.sqlite')
        db.execute('create table threads(id,title)')
        db.execute('insert into threads values(?,?)',(self.sid,'fallback'))
        db.commit()
        db.close()
        self.assertEqual(r.titles([self.sid])[self.sid],'fallback')
    def test_short(self):
        self.assertEqual(r.label({},self.sid,'project'),'未命名会话 · project  ['+self.sid[:8]+']')
    def test_cancel(self):
        from unittest.mock import patch
        with patch('sys.argv',['relay.py']),patch('builtins.input',side_effect=['2','1','q']),patch('builtins.print'):
            r.main()
        self.assertEqual(r.jobs()[0]['active'],0)

if __name__=='__main__':unittest.main()
