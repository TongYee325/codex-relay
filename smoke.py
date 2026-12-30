import tempfile,os,json,uuid
from engine import RPC,Path
for src in ('vscode','cli'):
 with tempfile.TemporaryDirectory() as d:
  os.environ['CODEX_HOME']=d
  sid,tid=str(uuid.uuid4()),str(uuid.uuid4())
  folder=Path(d)/'sessions/2026/12/31'
  folder.mkdir(parents=True)
  stamp='2026-12-31T01:00:00.000Z'
  f=folder/('rollout-2026-12-31T01-00-00-'+sid+'.jsonl')
  with f.open('w') as out:
   def emit(kind,**p):print(json.dumps(dict(timestamp=stamp,type=kind,payload=p)),file=out)
   emit('session_meta',id=sid,timestamp=stamp,cwd=d,originator='Codex Desktop' if src=='vscode' else 'codex_cli_rs',cli_version='0.180.0',source=src,model_provider='openai')
   emit('event_msg',type='task_started',turn_id=tid)
   emit('event_msg',type='user_message',message='test',images=[],local_images=[],text_elements=[])
   emit('event_msg',type='error',message="You've hit your usage limit",codex_error_info='usageLimitExceeded')
  with RPC() as r:
   assert r.last(sid)['id']==tid
   assert r.call('thread/resume',threadId=sid,cwd=d,approvalPolicy='on-request',sandbox='workspace-write',approvalsReviewer='user')['thread']['id']==sid
   assert r.last(sid)['id']==tid
   print(src,'OK')
