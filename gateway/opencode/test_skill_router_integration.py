"""Exercise skill recommendations and native permission enforcement using local fixtures."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json, os, re, secrets, shutil, socket, subprocess, tempfile, threading, time
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, build_opener, ProxyHandler

SOURCE = Path(__file__).resolve().parent
BINARY = Path(os.environ.get('OPENCODE_TEST_BINARY', Path.home() / '.local/bin/opencode'))
requests = []
failed_outages = set()
def content_text(value):
    if isinstance(value, str): return value
    if isinstance(value, list):
        return "".join(part.get("text", "") for part in value
                       if isinstance(part, dict) and part.get("type") == "text")
    return ""
class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path == '/v1/systemone':
            questions = data['questions']
            requests.append(('classifier', data['state'], list(questions)))
            if 'outage fixture' in data['state'] and data['state'] not in failed_outages:
                failed_outages.add(data['state'])
                self.send_response(503); self.send_header('Content-Length', '0'); self.end_headers(); return
            result = {'answers': {key: {'choice': 'yes', 'abstain': 'abstain fixture' in data['state']} for key in questions}}
            self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(json.dumps(result).encode()); return
        messages = data['messages']
        latest = str(next((m.get('content') for m in reversed(messages) if m['role'] == 'user'), ''))
        system = json.dumps([m for m in messages if m['role'] == 'system'])
        requests.append(('model', latest, system, messages))
        match = re.search(r'Local skill selector recommendations: ([a-z0-9, -]+)\.', system)
        ids = match.group(1).split(', ') if match else []
        # Execute recommendations once per current user turn, including denied IDs.
        last_user = max(i for i, m in enumerate(messages) if m['role'] == 'user')
        used = json.dumps(messages[last_user + 1:])
        pending = next((name for name in ids if name not in used), None)
        if pending:
            delta = {'role':'assistant','tool_calls':[{'index':0,'id':'call_'+pending,'type':'function','function':{'name':'skill','arguments':json.dumps({'id':pending})}}]}; finish = 'tool_calls'
        else: delta = {'role':'assistant','content':'Fixture complete.'}; finish = 'stop'
        self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
        meta = {'id':'fixture','object':'chat.completion.chunk','created':1,'model':data['model']}
        for payload in ({'choices':[{'index':0,'delta':delta,'finish_reason':None}]}, {'choices':[{'index':0,'delta':{},'finish_reason':finish}]}, {'choices':[],'usage':{'prompt_tokens':100,'completion_tokens':10,'total_tokens':110}}):
            self.wfile.write(('data: '+json.dumps({**meta,**payload})+'\n\n').encode())
        self.wfile.write(b'data: [DONE]\n\n')

def find_session(value):
    if isinstance(value, dict):
        if isinstance(value.get("id"), str) and value["id"].startswith("ses_"): return value["id"]
        return next((v for item in value.values() if (v := find_session(item))), None)
    if isinstance(value, list): return next ( (v for item in value if (v := find_session(item))), None)
    return None

def poll(fn, seconds=25):
    end = time.monotonic()+seconds
    while time.monotonic()<end:
        try:
            result=fn()
            if result: return result
        except (URLError, FileNotFoundError): pass
        time.sleep(.2)
    raise AssertionError(('timeout', requests[-10:]))

def main():
    with tempfile.TemporaryDirectory(prefix='opencode-skills-') as tmp, ThreadingHTTPServer(('127.0.0.1',0), Fixture) as server:
        root=Path(tmp)
        for name in ('home','config/opencode','project','data','cache','state','gateway/opencode/plugins','gateway/opencode/upstream-skills'): (root/name).mkdir(parents=True)
        shutil.copytree(SOURCE/'plugins/local-skill-router',root/'gateway/opencode/plugins/local-skill-router')
        skills=root/'gateway/opencode/upstream-skills'
        entries=[]
        for name, words in [('alpha','database corruption inspection'),('beta','database corruption recovery'),('blocked','database corruption audit'),('gamma','release packaging deployment')]:
            (skills/name).mkdir(); (skills/name/'SKILL.md').write_text(f'---\nname: {name}\ndescription: {words}\n---\n\n{name.upper()}_WORKFLOW {words}\n'); entries.append({'id':name,'triggers':[words]})
        (skills/'catalog.json').write_text(json.dumps(entries))
        config=json.loads((SOURCE/'opencode.json').read_text()); config['plugins']=[{'package':str(root/'gateway/opencode/plugins/local-skill-router')}]; config['instructions']=[]
        config['permissions']=[{'action':'*','resource':'*','effect':'allow'},{'action':'skill','resource':'blocked','effect':'deny'}]
        config['providers']['local-gateway']['settings']={'baseURL':f'http://127.0.0.1:{server.server_port}/v1','apiKey':'fixture'}
        (root/'config/opencode/opencode.json').write_text(json.dumps(config))
        password=secrets.token_urlsafe(24); env={'PATH':os.environ['PATH'],'HOME':str(root/'home'),'OPENCODE_PASSWORD':password,'OPENCODE_SKILL_CLASSIFIER_URL':f'http://127.0.0.1:{server.server_port}/v1/systemone'}
        env.update({f'XDG_{x.upper()}_HOME':str(root/x) for x in ('config','data','cache','state')})
        with socket.socket() as sock: sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
        opener=build_opener(ProxyHandler({})); auth='Basic '+base64.b64encode(('opencode:'+password).encode()).decode()
        def api(path,data=None):
            req=Request(f'http://127.0.0.1:{port}'+path,None if data is None else json.dumps(data).encode(),{'Content-Type':'application/json','Authorization':auth})
            with opener.open(req,timeout=10) as response: return json.loads(response.read())
        threading.Thread(target=server.serve_forever,daemon=True).start()
        with (root/'server.log').open('w+') as log:
            process=subprocess.Popen([str(BINARY),'serve','--hostname','127.0.0.1','--port',str(port)],cwd=root/'project',env=env,stdout=log,stderr=subprocess.STDOUT)
            try:
                session=poll(lambda:find_session(api('/api/session',{'title':'Skill fixture'}))); ref='/api/session/'+session
                complete_count=lambda: json.dumps(api(ref+'/message')).count('Fixture complete.')
                shared_guidance="When skill recommendations follow, load each exact ID using the native skill tool before following its workflow, unless already loaded or the task now has different requirements. Respect permission denials and explicit user choices."
                recommendation=re.compile(r'Local skill selector recommendations: ([a-z0-9-]+(?:, [a-z0-9-]+)*)\.')
                def system_text(record):
                    return "\n".join(content_text(m.get('content')) for m in json.loads(record[2]))
                def system_lines(record):
                    return [line for message in json.loads(record[2])
                            for line in content_text(message.get('content')).splitlines()]
                def plugin_system(record):
                    lines=system_lines(record)
                    guidance=[i for i, line in enumerate(lines) if line==shared_guidance]
                    assert len(guidance)==1, lines[-30:]
                    markers=[i for i, line in enumerate(lines) if 'Local skill selector recommendations:' in line]
                    if not markers:
                        return lines[guidance[0]], None
                    assert len(markers)==1, lines[-30:]
                    last=max(i for i, line in enumerate(lines) if line.strip())
                    assert markers[0]==last, lines[-30:]
                    assert markers[0]==guidance[0]+1, lines[-30:]
                    match=recommendation.fullmatch(lines[last])
                    assert match, lines[last]
                    return lines[guidance[0]], match
                def shared_system(record):
                    return plugin_system(record)[0]
                api(ref+'/prompt',{'text':'Inspect database corruption and recovery audit.'})
                first=poll(lambda: (v if 'Fixture complete.' in json.dumps(v) else None) if (v:=api(ref+'/message')) else None)
                first_model=next(r for r in requests if r[0]=='model')
                first_system=system_text(first_model).strip()
                shared_prefix, first_match=plugin_system(first_model)
                assert first_system.count(shared_guidance)==1 and shared_prefix==shared_guidance, first_system[-1500:]
                assert first_match and {'alpha','beta','blocked'} <= set(first_match.group(1).split(', ')), first_system[-1500:]
                assert shared_prefix.endswith(shared_guidance) and 'Local skill selector recommendations:' not in shared_prefix
                assert 'release packaging deployment' not in next(r[2] for r in requests if r[0]=='model')
                raw=json.dumps(first); assert 'ALPHA_WORKFLOW' in raw and 'BETA_WORKFLOW' in raw, raw; assert 'BLOCKED_WORKFLOW' not in raw and 'denied' in raw.lower(), raw
                completed=complete_count()
                api(ref+'/prompt',{'text':'Now perform release packaging deployment.'})
                poll(lambda: 'GAMMA_WORKFLOW' in json.dumps(api(ref+'/message')))
                poll(lambda: complete_count() > completed)
                completed=complete_count(); before = len([r for r in requests if r[0] == 'model'])
                api(ref+'/prompt',{'text':'database corruption abstain fixture'})
                poll(lambda: any(r[0] == 'model' and 'abstain fixture' in r[1] for r in requests[before:]))
                poll(lambda: complete_count() > completed)
                after = [r for r in requests if r[0] == 'model' and 'abstain fixture' in r[1]]
                assert after and 'Local skill selector recommendations:' not in after[-1][2], after[-1][2][-1000:]
                assert shared_system(after[-1])==shared_prefix==shared_guidance, (after[-1][2][-1000:], shared_prefix[-1000:])
                assert plugin_system(after[-1])[1] is None, after[-1][2][-1000:]
                outage_prompt='database corruption outage fixture'
                completed=complete_count(); before = len(requests)
                api(ref+'/prompt',{'text':outage_prompt})
                failed_model=poll(lambda: next((r for r in requests[before:] if r[0]=='model' and outage_prompt in r[1]), None))
                assert 'Local skill selector recommendations:' not in failed_model[2], failed_model[2][-1000:]
                assert len([r for r in requests[before:] if r[0]=='classifier' and r[1]==outage_prompt]) == 1
                poll(lambda: complete_count() > completed)
                completed=complete_count(); before = len(requests)
                api(ref+'/prompt',{'text':outage_prompt})
                recovered_model=poll(lambda: next((r for r in requests[before:] if r[0]=='model' and outage_prompt in r[1]), None))
                assert 'Local skill selector recommendations:' in recovered_model[2], recovered_model[2][-1000:]
                assert len([r for r in requests[before:] if r[0]=='classifier' and r[1]==outage_prompt]) == 1
                poll(lambda: complete_count() > completed)
                for prompt in ('database corruption Authorization: Bearer fixture-token', 'database corruption Authorization: Basic Zml4dHVyZQ==', 'database corruption @alpha'):
                    before = len(requests)
                    api(ref+'/prompt', {'text': prompt})
                    poll(lambda: any(r[0] == 'model' and prompt in r[1] for r in requests[before:]))
                    assert not any(r[0] == 'classifier' for r in requests[before:]), prompt
                model_records=[r for r in requests if r[0]=='model']
                for record in model_records:
                    text=system_text(record).strip()
                    assert text.count(shared_guidance)==1, text[-1500:]
                    shared, match=plugin_system(record)
                    if not match:
                        assert 'Local skill selector recommendations:' not in text, text[-1500:]
                    assert shared==shared_prefix, (text[-1500:], shared_prefix[-1500:])
                    messages=record[3]
                    users=[content_text(m.get('content')) for m in messages if m.get('role')=='user']
                    assert users and all(text.strip() for text in users), users
                    assert all('Local skill selector recommendations:' not in text
                               and 'native skill tool' not in text
                               and 'Respect permission denials' not in text for text in users), users
                print('Native OpenCode loaded two recommended workflows, denied a third, reassessed on a new stage, abstained, and retried after a classifier outage.')
            except BaseException:
                log.seek(0); print(log.read()[-6000:]); print([(x[0],x[1],str(x[2])[-300:]) for x in requests]); raise
            finally:
                process.terminate()
                try: process.wait(timeout=5)
                except subprocess.TimeoutExpired: process.kill(); process.wait()
                server.shutdown()
if __name__=='__main__': main()
