#!/usr/bin/env python3
"""Lost-ack integration using real HTTP/APU processes and a deterministic harness.

No model credentials or real model calls. Four isolated queue instances test receipt
recovery, identical retry, committed-before-ack worker death, and duplicate detection.
The negative deliberately bypasses FIVE independent server guards on replay: stored
receipt, execution-generation record, terminal state, expired lease, expected revision.
It is a detector control, not a single-defect regression or production modification.
"""
from __future__ import annotations
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from g032_joint import APU_ROOT, APUQ_HEAD, command, protected

ACCEPTANCE = [{'check': 'one durable response and child'}, {'check': 'duplicate publication detected', 'known_negative': True}]
# This is loaded only in a disposable server process, never written into product code.
FAULT = '''from apuq.core import APUQ
_original = APUQ.commit_execution
def faulty(self, actor, goal_ref, **body):
    with self.store.transaction():
        key = goal_ref + ':' + body['commit_id']
        old = self.store.get_record('commit', key)
        if old is not None:
            g = self.get(goal_ref)
            # Intentional faulty-server replay: bypass every independent replay fence.
            self.store._conn.execute("DELETE FROM records WHERE kind='commit' AND key=?", (key,))
            self.store._conn.execute("DELETE FROM records WHERE kind='execution' AND key=?", (goal_ref + ':' + str(body['claim_generation']),))
            self._move(g, {'state':'in_progress', 'lease_expires':self._epoch()+60}, [])
            body['expected_revision'] = self._conversation(g.conversation)['revision']
        return _original(self, actor, goal_ref, **body)
APUQ.commit_execution = faulty
'''


def scenario(source, head, mode):
    with tempfile.TemporaryDirectory(prefix='g032-ambiguous-') as folder:
        root = Path(folder); root.chmod(0o700)
        queue = root / 'queue'
        command(['git', 'clone', '--quiet', '--no-hardlinks', source, str(queue)])
        command(['git', 'checkout', '--quiet', '--detach', head], cwd=queue)
        assert command(['git', 'rev-parse', 'HEAD'], cwd=queue) == head
        text = (queue / 'apuq/conversations.py').read_text()
        for guard in ('if previous:', 'execution already published', 'execution lease is not live', 'expected_revision != c["revision"]'):
            assert guard in text, 'fault assumptions no longer match queue source'
        tokens = {actor: secrets.token_urlsafe(48) for actor in ('owner', 'w/1', 'w/2')}
        protected(root / 'hashes.json', json.dumps({'version':1, 'identities':{k:hashlib.sha256(v.encode()).hexdigest() for k,v in tokens.items()}}))
        protected(root / 'worker.token', tokens['w/1'])
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        def api(method, path, body=None, identity='owner', expected=200):
            req = urllib.request.Request(base + path, method=method, headers={'Authorization':'Bearer '+tokens[identity], 'Content-Type':'application/json'}, data=None if body is None else json.dumps(body).encode())
            try:
                result = urllib.request.urlopen(req, timeout=10)
            except urllib.error.HTTPError as error:
                result = error
            with result:
                diagnostic_ok = bool(result.status == expected)
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:74'
                return json.load(result)
        server_log = (root / 'server.log').open('w+')
        launch = root / 'launch.py'
        launch.write_text((FAULT if mode == 'faulty_retry' else '') + "import runpy\nrunpy.run_module('apuq',run_name='__main__')\n")
        env = {**os.environ, 'PYTHONPATH':str(queue)}
        server = subprocess.Popen([sys.executable,str(launch),'serve','--db',str(root/'queue.db'),'--tokens',str(root/'hashes.json'),'--host','127.0.0.1','--port',str(port)],cwd=queue,env=env,stdout=server_log,stderr=subprocess.STDOUT)
        proxy = worker = None
        committed, release_ack = threading.Event(), threading.Event()
        durable_receipts = []
        try:
            deadline = time.monotonic()+90
            while True:
                assert server.poll() is None, 'server exited during startup'
                try:
                    assert api('GET','/whoami')['identity']=='owner';break
                except (OSError, urllib.error.URLError):
                    assert time.monotonic()<deadline, 'server readiness timeout';time.sleep(.1)
            api('POST','/queues',{'name':'ack','apu_type':'w','protocol':'conversation'}, expected=201)
            api('POST','/queues/ack/conversations',{'id':'c','objective':'one response and one child'}, expected=201)
            goal=api('POST','/queues/ack/goals',{'goal':'parent','conversation':'ack:c','acceptance':ACCEPTANCE}, expected=201)
            counts={'posts':0,'receipt_reads':0,'dropped':0,'masked_receipts':0}
            bodies=[]
            class Proxy(BaseHTTPRequestHandler):
                def log_message(self,*args): pass
                def do_GET(self): self.forward()
                def do_POST(self): self.forward()
                def forward(self):
                    body=self.rfile.read(int(self.headers.get('Content-Length','0')))
                    if '/commits/' in self.path:
                        counts['receipt_reads']+=1
                        if mode in ('identical_retry', 'faulty_retry') and counts['masked_receipts']==0:
                            counts['masked_receipts']+=1
                            payload=b'{"error":"NotFound","detail":"test proxy masks one receipt"}'
                            self.send_response(404);self.send_header('Content-Length',str(len(payload)));self.end_headers();self.wfile.write(payload);return
                    upstream=http.client.HTTPConnection('127.0.0.1',port,timeout=10)
                    try:
                        upstream.request(self.command,self.path,body,{'Authorization':self.headers['Authorization'],'Content-Type':'application/json'})
                        response=upstream.getresponse();status=response.status;payload=response.read()
                    finally: upstream.close()
                    if self.command=='POST' and self.path.endswith('/commit'):
                        counts['posts']+=1;bodies.append(body)
                        if counts['posts']==1:
                            assert status==200, 'first commit not accepted upstream'
                            diagnostic_ok = bool(json.loads(payload)['state']=='testing')
                            assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:119'
                            durable_receipts.append(json.loads(payload))
                            if mode == 'killed_before_ack':
                                committed.set()
                                assert release_ack.wait(45), 'worker kill controller never released held ack'
                            counts['dropped']+=1
                            self.close_connection=True
                            self.connection.shutdown(socket.SHUT_RDWR);self.connection.close();return
                    self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(payload)));self.end_headers();self.wfile.write(payload)
            proxy=ThreadingHTTPServer(('127.0.0.1',0),Proxy)
            thread=threading.Thread(target=proxy.serve_forever,daemon=True);thread.start()
            repo=root/'fixture';command(['git','init','--quiet',str(repo)])
            (repo/'README').write_text('deterministic fixture\n');command(['git','add','README'],cwd=repo)
            command(['git','-c','user.name=fixture','-c','user.email=fixture@example.invalid','commit','--quiet','-m','fixture'],cwd=repo)
            spec=root/'agent.yaml';spec.write_text(json.dumps({'name':'ack','model':{'provider':'anthropic','id':'claude-test'},'harness':{'name':'claude-code'},'repos':[{'url':repo.as_uri(),'path':'fixture'}]}))
            bins=root/'bin';bins.mkdir();trace=root/'calls.jsonl'
            answer={'response':'persisted-answer','followups':[{'queue':'ack','goal':'child','acceptance':ACCEPTANCE}],'compaction':None}
            if mode == 'killed_before_ack':
                answer['followups'][0]['assignee'] = 'w/2'
            fake=bins/'claude';fake.write_text(f'#!{sys.executable}\nimport json,sys\nfrom pathlib import Path\n' +
                "data=json.loads(sys.stdin.read().split('CONVERSATION INPUT:\\n',1)[1])\nassert data['goal']=='parent' and data['revision']==0\n"+
                f"with Path({str(trace)!r}).open('a') as f: f.write(json.dumps(data)+'\\n')\nprint(json.dumps({{'result':json.dumps({answer!r})}}))\n")
            fake.chmod(0o700)
            worker_log=root/'worker.log'
            with worker_log.open('w') as stream:
                worker=subprocess.Popen([sys.executable,'-m','apu','work',str(spec),'--queue',f'http://127.0.0.1:{proxy.server_port}/queues/ack','--token-file',str(root/'worker.token'),'--max-tasks','1','--idle-timeout','2','--poll-interval','.1','--heartbeat-interval','.2','--task-timeout','20'],cwd=APU_ROOT,env={**os.environ,'PYTHONPATH':str(APU_ROOT),'PATH':str(bins)+os.pathsep+os.environ.get('PATH',''),'APU_HOME':str(root/'home'),'TMPDIR':str(root)},stdout=stream,stderr=subprocess.STDOUT)
                if mode == 'killed_before_ack':
                    assert committed.wait(40), 'proxy never observed durable commit before worker death'
                    assert worker.poll() is None and counts['dropped'] == 0
                    assert api('GET', '/goals/' + goal['ref'])['state'] == 'testing'
                    worker.kill()
                    assert worker.wait(timeout=10) == -signal.SIGKILL
                    release_ack.set()
                status=worker.wait(timeout=60)
            output=worker_log.read_text()
            diagnostic_ok = bool(all(token not in output for token in tokens.values()))
            assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:153'
            model_calls=len(trace.read_text().splitlines()) if trace.exists() else 0
            crash_checks = {}
            if mode == 'killed_before_ack':
                diagnostic_ok = bool(status == -signal.SIGKILL and '"event": "submitted"' not in output)
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:159'
                # Restart the actual queue process against the same durable database.
                server.terminate();server.wait(timeout=10)
                server=subprocess.Popen(server.args,cwd=queue,env=env,stdout=server_log,stderr=subprocess.STDOUT)  # launch: restarts the apu server argv this scenario launched above
                deadline=time.monotonic()+60
                while True:
                    assert server.poll() is None
                    try:
                        assert api('GET','/whoami')['identity']=='owner';break
                    except (OSError, urllib.error.URLError):
                        assert time.monotonic()<deadline, 'queue restart timeout';time.sleep(.1)
                request_body=json.loads(bodies[0])
                commit_path='/goals/'+goal['ref']+'/commit'
                receipt_path='/goals/'+goal['ref']+'/commits/'+request_body['commit_id']
                assert api('GET',receipt_path,identity='w/1') == durable_receipts[0]
                diagnostic_ok = bool(api('POST',commit_path,request_body,identity='w/1') == durable_receipts[0])
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:174'
                diagnostic_ok = bool(api('POST',commit_path,{**request_body,'response':'changed'},identity='w/1',expected=409)['error']=='Conflict')
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:175'
                # w/2 has actual queue write rights: rejection must be identity binding, not missing grant.
                assert 'write' in api('GET','/queues/ack',identity='w/2')['my_rights']
                diagnostic_ok = bool(api('POST',commit_path,request_body,identity='w/2',expected=409)['error']=='Conflict')
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:178'
                assert api('POST','/goals/'+goal['ref']+'/claim',identity='w/1',expected=409)['error']=='StateRefused'
                # A replacement worker polls the real queue; child belongs to w/2, so it must idle.
                replacement=subprocess.run(worker.args,cwd=APU_ROOT,env={**os.environ,'PYTHONPATH':str(APU_ROOT),'PATH':str(bins)+os.pathsep+os.environ.get('PATH',''),'APU_HOME':str(root/'home'),'TMPDIR':str(root)},capture_output=True,text=True,timeout=30)  # launch: reruns the apu worker argv this scenario launched above
                diagnostic_ok = bool(replacement.returncode==0 and '"event": "idle", "processed": 0' in replacement.stdout)
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:180'
                diagnostic_ok = bool(all(token not in replacement.stdout+replacement.stderr for token in tokens.values()))
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:181'
                assert len(trace.read_text().splitlines())==1
                crash_checks={'worker_sigkill':True,'ack_held_until_death':True,'queue_restarts':1,
                    'receipt_survived_restart':True,'exact_replay_equal':True,'changed_body_status':409,
                    'changed_authorized_actor_status':409,'parent_reclaim_status':409,
                    'replacement_worker_processed':0}
            history=api('GET','/queues/ack/conversations/c');goals=api('GET','/queues/ack/goals')['goals']
            events=api('GET','/goals/'+goal['ref']+'/log')['log']
            commits=sum(e['event']=='execution_committed' for e in events)
            children=sum(g['origin']==goal['ref'] for g in goals)
            unique=(model_calls==1 and history['revision']==1 and len(history['commits'])==1 and commits==1 and children==1)
            assert counts['dropped']==1 and model_calls==1, 'fault not exercised or model executed twice'
            if mode=='killed_before_ack':
                assert counts['posts']==1 and counts['receipt_reads']==0
            elif mode=='receipt':
                assert counts['posts']==1 and counts['receipt_reads']==1
            else:
                diagnostic_ok = bool(counts['posts']==2 and counts['masked_receipts']==1 and bodies[0]==bodies[1])
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:202'
            if mode=='faulty_retry':
                assert not unique and commits==2 and children==2 and len(history['commits'])==2
                diagnostic_ok = bool(status!=0 and 'commit receipt mismatch' in output)
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:205'
            else:
                diagnostic_ok = bool(status==(-signal.SIGKILL if mode=='killed_before_ack' else 0))
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:203'
                diagnostic_ok = bool(unique)
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:204'
                assert history['commits'][0]['response']=='persisted-answer'
            return {'mode':mode,'worker_exit':status,'model_calls':model_calls,'publications':commits,'followups':children,'unique_publication':unique,'duplicate_detector_rejected':not unique,**counts,**crash_checks}
        finally:
            release_ack.set()
            if worker is not None and worker.poll() is None:
                worker.terminate();worker.wait(timeout=10)
            if proxy is not None: proxy.shutdown();proxy.server_close()
            if server.poll() is None: server.terminate();server.wait(timeout=10)
            server_log.flush();server_log.seek(0);logs=server_log.read();server_log.close()
            diagnostic_ok = bool(all(token not in logs for token in tokens.values()))
            assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_ambiguous.py:214'


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--apuq-source',required=True);parser.add_argument('--apuq-head',default=APUQ_HEAD)
    args=parser.parse_args();assert re.fullmatch('[0-9a-f]{40}',args.apuq_head)
    results=[scenario(args.apuq_source,args.apuq_head,mode) for mode in ('receipt','identical_retry','faulty_retry','killed_before_ack')]
    print(json.dumps({'result':'pass','apuq_head':args.apuq_head,'apu_head':command(['git','rev-parse','HEAD'],cwd=APU_ROOT),'scenarios':results,'fault_sha256':hashlib.sha256(FAULT.encode()).hexdigest(),'fault_scope':'test-only bypass of receipt dedup, execution dedup, terminal state, live lease and expected revision; detector control, not single-defect regression','harness':'deterministic fake Claude; no real-model acceptance'},sort_keys=True))
if __name__=='__main__':main()
