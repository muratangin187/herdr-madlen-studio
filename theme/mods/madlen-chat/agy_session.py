"""One ACP connection owned by one Herdr terminal. No TUI keystroke emulation."""
import argparse
from difflib import unified_diff
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from uuid import UUID, uuid4

ROOT = Path.home() / '.cache/herdr-agy'
MAX_REQUEST = 85 * 1024 * 1024


def socket_path(token):
    if not re.fullmatch('[0-9a-f]{32}', token):
        raise ValueError('Geçersiz Antigravity oturumu.')
    return ROOT / token / 's'


def encode(value):
    return (json.dumps(value, ensure_ascii=False) + '\n').encode()


def exchange(token, request):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(12)
        connection.connect(str(socket_path(token)))
        connection.sendall(encode(request))
        return json.loads(connection.makefile('rb').readline())


def blocks(content):
    """Project provider output without array indexes or terminal state as identity."""
    output = []
    for entry in content or []:
        if entry.get('type') == 'content':
            entry = entry.get('content') or {}
        if entry.get('type') == 'text':
            output.append(entry.get('text', ''))
        elif entry.get('type') in ('resource', 'resource_link'):
            resource = entry.get('resource', entry)
            output.append(resource.get('uri', ''))
        elif entry.get('type') == 'diff':
            path = entry.get('path', '')
            diff = unified_diff((entry.get('oldText') or '').splitlines(),
                                (entry.get('newText') or '').splitlines(),
                                fromfile=path, tofile=path, lineterm='')
            output.append('\n'.join(diff) or path)
    return '\n'.join(output)[:20000]


def form_fields(schema):
    if schema.get('type') != 'object' or not isinstance(schema.get('properties'), dict):
        raise ValueError('Antigravity bu soru biçimini desteklenen alanlarla göndermedi.')
    fields = []
    for key, prop in schema['properties'].items():
        kind = prop.get('type')
        source = prop.get('items', {}) if kind == 'array' else prop
        variants = source.get('oneOf') or source.get('anyOf') or []
        options = [{'value': v['const'], 'label': v.get('title', str(v['const']))} for v in variants]
        if not options:
            labels = source.get('enumNames') or []
            options = [{'value': value, 'label': labels[i] if i < len(labels) else str(value)}
                       for i, value in enumerate(source.get('enum', []))]
        if kind == 'boolean' and not options:
            options = [{'value': True, 'label': 'Evet'}, {'value': False, 'label': 'Hayır'}]
        if kind not in ('string', 'boolean', 'number', 'integer', 'array') or (kind == 'array' and not options):
            raise ValueError('Antigravity bu soru biçimini desteklenen alanlarla göndermedi.')
        fields.append(dict(key=key, title=prop.get('title', key), description=prop.get('description'),
                           kind=kind, options=options, required=key in schema.get('required', []),
                           minimum=prop.get('minimum'), maximum=prop.get('maximum'),
                           minLength=prop.get('minLength'), maxLength=prop.get('maxLength'),
                           minItems=prop.get('minItems'), maxItems=prop.get('maxItems')))
    return fields


def form_content(fields, submitted):
    def boundary(value, minimum, maximum):
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError('Yanıt izin verilen aralığın dışında.')

    if not isinstance(submitted, dict) or set(submitted) - {f['key'] for f in fields}:
        raise ValueError('Soru alanları değişti.')
    content = {}
    for field in fields:
        key, kind = field['key'], field['kind']
        if key not in submitted:
            if field['required']:
                raise ValueError(field['title'] + ' için yanıt gerekiyor.')
            continue
        value = submitted[key]
        choices = [o['value'] for o in field['options']]
        if kind == 'array':
            if not isinstance(value, list) or len(set(value)) != len(value) or any(v not in choices for v in value):
                raise ValueError('Geçersiz çoklu seçim.')
            boundary(len(value), field['minItems'], field['maxItems'])
        else:
            valid = {'string': (str,), 'boolean': (bool,), 'integer': (int,), 'number': (int, float)}
            if type(value) not in valid[kind] or choices and value not in choices:
                raise ValueError('Geçersiz soru yanıtı.')
            if kind == 'string':
                boundary(len(value), field['minLength'], field['maxLength'])
            elif kind in ('integer', 'number'):
                boundary(value, field['minimum'], field['maximum'])
        content[key] = value
    return content


class Session:
    def __init__(self, process, resume=None, report=None, claim=None):
        self.process = process
        self.resume = resume
        self.report = report or (lambda *_: None)
        self.claim = claim or (lambda *_: True)
        self.cwd = os.getcwd()
        self.lock = threading.RLock()
        self.counter = 0
        self.requests = {}
        self.pending = {}
        self.messages = []
        self.tools = {}
        self.active = set()
        self.sid = None
        self.loading = True
        self.error = None
        self.title = None
        self.context = None
        self.commands = []
        self.config = []
        self.plan = []
        self.turn = None
        self.last_status = None
        self.chunk = None
        self.finished = False

    @property
    def status(self):
        if self.error:
            return 'idle'
        if self.pending:
            return 'blocked'
        return 'working' if self.loading or self.active else 'done' if self.finished else 'idle'

    def publish(self):
        status = 'idle' if self.loading else self.status
        if status != self.last_status:
            self.last_status = status
            self.report(status)

    def write(self, **message):
        self.process.stdin.write(encode(dict(jsonrpc='2.0', **message)))
        self.process.stdin.flush()

    def request(self, method, **params):
        self.counter += 1
        self.write(id=self.counter, method=method, params=params)
        self.requests[self.counter] = method
        return self.counter

    def initialize(self):
        self.request('initialize', protocolVersion=1,
                     clientInfo={'name': 'herdr-madlen-studio', 'version': '1.0.0'},
                     clientCapabilities={'elicitation': {'form': {}}})
        self.publish()

    def append(self, role, **data):
        row = dict(id=uuid4().hex, role=role, cwd=self.cwd, at=time.time() * 1000, **data)
        if self.turn:
            row['turn_id'] = self.turn['id']
        self.messages.append(row)
        self.chunk = None
        return row

    def update(self, event):
        kind = event.get('sessionUpdate')
        if kind in ('agent_message_chunk', 'user_message_chunk', 'agent_thought_chunk'):
            if kind == 'user_message_chunk' and not self.loading:
                return  # Prompt submission already supplies the exact user record.
            content = event.get('content', {})
            body = blocks([content])
            if body:
                role = 'assistant' if kind == 'agent_message_chunk' else 'user' if kind == 'user_message_chunk' else 'thought'
                if not self.chunk or self.chunk['role'] != role:
                    self.chunk = self.append(role, text='')
                self.chunk['text'] += body
        elif kind in ('tool_call', 'tool_call_update'):
            self.chunk = None
            tool_id = event['toolCallId']
            if tool_id not in self.tools:
                self.tools[tool_id] = self.append('tool', name=event.get('name') or event.get('title', 'Antigravity'))
            row = self.tools[tool_id]
            for source, target in [('name', 'name'), ('rawInput', 'text'), ('status', 'status')]:
                if source in event:
                    value = event[source]
                    if source == 'rawInput':
                        value = json.dumps(value, ensure_ascii=False)[:10000]
                    row[target] = value
            output = blocks(event.get('content'))
            if output or 'rawOutput' in event:
                raw = event.get('rawOutput', '')
                row['output'] = output or (raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False))[:10000]
            raw = event.get('rawInput', {})
            meta = raw.get('ArtifactMetadata') if isinstance(raw, dict) else None
            path = (raw.get('Path') or raw.get('TargetFile')) if isinstance(raw, dict) else None
            if isinstance(meta, dict) and meta.get('RequestFeedback') and isinstance(path, str):
                row['artifact'] = dict(path=path, title=meta.get('Summary') or Path(path).name,
                                       text=str(raw.get('Content', ''))[:50000])
            if row.get('artifact') and row.get('status') == 'completed' and 'review' not in row:
                artifact = row['artifact']
                for old in self.messages:
                    if old['role']=='artifact' and old['path']==artifact['path'] and not old.get('decision'):
                        old['decision']='Yeni sürüm hazır'
                row['review'] = self.append('artifact', **artifact, decision='Geçmiş inceleme' if self.loading else None)

        elif kind == 'plan':
            self.plan = event.get('entries', [])
        elif kind == 'available_commands_update':
            self.commands = event.get('availableCommands', [])
        elif kind == 'config_option_update':
            self.config = event.get('configOptions', [])
        elif kind == 'session_info_update':
            self.title = event.get('title') or self.title
        elif kind == 'usage_update':
            size, used = event.get('size'), event.get('used')
            if isinstance(used, int) and isinstance(size, int) and size > 0:
                self.context = dict(tokens=used, window=size, percent=min(100, round(100 * used / size)))

    def incoming(self, msg):
        method, rpc_id = msg.get('method'), msg.get('id')
        params = msg.get('params') or {}
        if method == 'session/update':
            if (self.sid or self.resume) in (None, params.get('sessionId')):
                self.update(params['update'])
        elif method == '$/cancel_request':
            for key, request in list(self.pending.items()):
                if request['rpc_id'] == params.get('requestId', params.get('id')):
                    del self.pending[key]
        elif method and rpc_id is not None:
            if params.get('sessionId') != self.sid or not self.sid:
                self.write(id=rpc_id, error={'code': -32602, 'message': 'Unknown session'})
            elif method in ('session/request_permission', 'elicitation/create'):
                try:
                    self.open_prompt(method, rpc_id, params)
                except (ValueError, KeyError, TypeError):
                    self.write(id=rpc_id, error={'code': -32602, 'message': 'Invalid Antigravity request'})
            else:
                self.write(id=rpc_id, error={'code': -32601, 'message': 'Client method not supported'})
        elif rpc_id in self.requests:
            self.response(self.requests.pop(rpc_id), rpc_id, msg)
        self.publish()

    def response(self, method, rpc_id, msg):
        result = msg.get('result') or {}
        error = msg.get('error')
        if error:
            message = str(error.get('message', 'Antigravity isteği başarısız.'))[:1000]
            if 'authentication' in message.lower():
                message = 'Antigravity oturumu açılmalı. Bu makinede agy acp --login komutunu çalıştırın.'
            if method in ('initialize', 'session/new', 'session/load'):
                self.error = message
            else:
                self.append('notice', text=message)
        elif method == 'initialize':
            if result.get('protocolVersion') != 1:
                self.error = 'Antigravity ACP sürümü desteklenmiyor.'
            else:
                params = dict(cwd=self.cwd, mcpServers=[])
                if self.resume:
                    if not self.claim(self.resume):
                        self.error = 'Bu Antigravity konuşması aynı makinede açık.'
                        return
                    params['sessionId'] = self.resume
                self.request('session/load' if self.resume else 'session/new', **params)
        elif method in ('session/new', 'session/load'):
            self.sid = result.get('sessionId') or self.resume
            self.loading = False
            if not self.sid or not self.resume and not self.claim(self.sid):
                self.error = 'Antigravity konuşması açılamadı.'
            self.config = result.get('configOptions', self.config)
            self.chunk = None
        elif method == 'session/set_config_option':
            self.config = result.get('configOptions', self.config)
        if method == 'session/prompt':
            self.active.discard(rpc_id)
            if not self.active and self.turn:
                self.finished = not error and result.get('stopReason') == 'end_turn'
                if not error and result.get('stopReason') == 'end_turn':
                    final = next((m for m in reversed(self.messages[self.turn['start']:])
                                  if m['role'] == 'assistant'), None)
                    if final:
                        final.update(turn_status='completed', final_id=final['id'],
                                     duration_ms=(time.monotonic() - self.turn['time']) * 1000)
                self.turn = self.chunk = None

    def open_prompt(self, method, rpc_id, params):
        key = uuid4().hex
        if method == 'session/request_permission':
            tool = params.get('toolCall') or {}
            recorded = self.tools.get(tool.get('toolCallId'), {})
            raw = tool.get('rawInput')
            description = raw if isinstance(raw,str) else json.dumps(raw,ensure_ascii=False,indent=2) if raw is not None else ''
            artifact = recorded.get('artifact')
            diff = any(c.get('type') == 'diff' for c in tool.get('content') or [])
            prompt = dict(kind='review' if diff or artifact or tool.get('kind')=='edit' else 'permission',
                          title=tool.get('title', 'Antigravity'), artifact=artifact,
                          detail=blocks(tool.get('content')) or description[:10000] or recorded.get('text', ''),
                          options=[dict(key=o['optionId'], label=o['name'], kind=o['kind']) for o in params['options']])
        else:
            prompt = dict(kind='form', title=params.get('message', 'Antigravity'))
            try:
                if params.get('mode', 'form') != 'form':
                    raise ValueError('Bu istek bir form olarak açılamıyor.')
                prompt['fields'] = form_fields(params.get('requestedSchema', {}))
            except (ValueError, KeyError, TypeError) as error:
                prompt.update(kind='unsupported', detail=str(error))
        self.pending[key] = dict(rpc_id=rpc_id, method=method, **prompt)

    def answer(self, key, action, value):
        prompt = self.pending.get(key)
        if not prompt:
            raise ValueError('Bu istek artık açık değil.')
        if prompt['method'] == 'session/request_permission':
            option = next((o for o in prompt['options'] if o['key'] == value), None)
            if action == 'select' and option:
                result = dict(outcome=dict(outcome='selected', optionId=option['key']))
                summary = option['label']
            elif action == 'cancel':
                result = dict(outcome=dict(outcome='cancelled'))
                summary = 'İstek iptal edildi'
            else:
                raise ValueError('Antigravity izin seçeneği değişti.')
        elif action == 'accept' and prompt['kind'] == 'form':
            content = form_content(prompt['fields'], value)
            result = dict(action='accept', content=content)
            answers = []
            for field in prompt['fields']:
                if field['key'] not in content:
                    continue
                value = content[field['key']]
                values = value if isinstance(value, list) else [value]
                labels = [next((o['label'] for o in field['options'] if o['value']==v), str(v)) for v in values]
                answers.append(f"{field['title']} · {', '.join(labels)}")
            summary = 'Yanıt gönderildi' + ('\n'+'\n'.join(answers) if answers else '')
        elif action in ('decline', 'cancel'):
            result = dict(action=action)
            summary = 'Yanıt atlandı' if action == 'decline' else 'İstek iptal edildi'
        else:
            raise ValueError('Geçersiz Antigravity yanıtı.')
        self.write(id=prompt['rpc_id'], result=result)
        del self.pending[key]
        self.append('notice', text=prompt['title'] + ' · ' + summary)

    def prompt(self, request):
        delivery_id = request.get('delivery_id')
        if delivery_id and any(m.get('delivery_id') == delivery_id for m in self.messages):
            return dict(ok=True)
        if self.pending:
            return dict(error='Önce açık Antigravity isteğini yanıtlayın.', delivery='not_sent')
        if self.active and request.get('mode') != 'steer':
            return dict(deferred=True, delivery='not_sent')
        text = request.get('text', '')
        images = request.get('images') or []
        if not isinstance(text, str) or len(text) > 50000 or (not text.strip() and not images):
            raise ValueError('Mesaj boş veya çok uzun.')
        if self.active and images:
            raise ValueError('Görseli göndermek için mevcut yanıtın bitmesini bekleyin.')
        content = ([dict(type='text', text=text)] if text else []) + [i['content'] for i in images]
        if not self.turn:
            self.turn = dict(id=uuid4().hex, time=time.monotonic(), start=len(self.messages))
        self.active.add(self.request('session/prompt', sessionId=self.sid, prompt=content))
        self.append('user', text=text, attachments=[i['preview'] for i in images], delivery_id=delivery_id)
        return dict(ok=True)

    def dispatch(self, request):
        with self.lock:
            if request.get('pid') != os.getpid():
                raise ValueError('Antigravity işlemi değişti.')
            action = request['action']
            if action == 'snapshot':
                if self.error:
                    return dict(error=self.error)
                limit = max(1, min(request.get('limit') or 2000, 2000))
                messages = self.messages[-limit:]
                return dict(session=self.sid, status=self.status, messages=messages,
                            more=len(self.messages)>limit and limit<2000, context=self.context,
                            title=self.title, plan=self.plan, config=self.config, commands=self.commands,
                            requests=[dict(fingerprint=key, **{k: v for k, v in prompt.items() if k not in ('rpc_id', 'method')})
                                      for key, prompt in self.pending.items()])
            if self.error or self.loading or not self.sid or request.get('session') != self.sid:
                raise ValueError('Antigravity oturumu hazır değil veya değişti.')
            if action == 'send':
                result = self.prompt(request)
            elif action == 'answer':
                self.answer(request['fingerprint'], request['choice'], request.get('value'))
                result = dict(ok=True)
            elif action == 'review':
                row = next((m for m in self.messages if m['role'] == 'artifact' and m['id'] == request['artifact']), None)
                if not row or row.get('decision') or self.active or self.pending:
                    raise ValueError('Bu inceleme şu anda yanıtlanamıyor.')
                choice, note = request['choice'], request.get('note', '').strip()
                if choice not in ('approve', 'revise') or len(note) > 10000 or (choice == 'revise' and not note):
                    raise ValueError('Düzeltme isteğinizi yazın.')
                decision = 'Onay iletildi' if choice=='approve' else 'Düzeltme istendi'
                instruction = ('I approve this artifact. You may proceed with the agreed plan.' if choice=='approve'
                               else 'Please revise this artifact based on my feedback before proceeding.')
                result = self.prompt(dict(text=f'{instruction}\nArtifact: {row["path"]}'+
                                               (f'\nFeedback: {note}' if note else '')))
                if result.get('ok'):
                    row.update(decision=decision, feedback=note)
            elif action == 'cancel':
                self.write(method='session/cancel', params={'sessionId': self.sid})
                for key in list(self.pending):
                    self.answer(key, 'cancel', None)
                result = dict(ok=True)
            elif action == 'config':
                if self.active or self.pending:
                    raise ValueError('Ayarı değiştirmek için mevcut işlemin bitmesini bekleyin.')
                option = next((o for o in self.config if o.get('id') == request['option']), None)
                choices = ((option or {}).get('options') or [])
                values = [v.get('value') for group in choices for v in group.get('options', [group])]
                if request['value'] not in values:
                    raise ValueError('Antigravity ayarı değişti.')
                self.request('session/set_config_option', sessionId=self.sid,
                             configId=request['option'], value=request['value'])
                result = dict(ok=True)
            else:
                raise ValueError('Geçersiz Antigravity işlemi.')
            self.publish()
            return result


def serve(token, executable, resume):
    path = socket_path(token)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.mkdir(mode=0o700)
    process = claimed = startup = None

    def claim(session_id):
        nonlocal claimed
        try:
            identifier = str(UUID(session_id))
            lockdir = ROOT / 'sessions'
            lockdir.mkdir(mode=0o700, exist_ok=True)
            file = (lockdir / identifier).open('a')
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                file.close()
                return False
            claimed = file
            return True
        except (OSError, ValueError):
            return False

    def stop(*_):
        raise SystemExit()

    def report(status):
        print(f'\x1b]7501;state={status}:app=madlen-antigravity\x1b\\', end='', flush=True)

    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    try:
        print('Antigravity · Madlen Studio\nMesajlar, sorular ve incelemeler için Sohbet görünümünü açın.', flush=True)
        process = subprocess.Popen([executable, 'acp'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        session = Session(process, resume, report, claim)

        def startup_timeout():
            with session.lock:
                if session.loading and not session.error:
                    session.error = 'Antigravity oturumu zamanında açılmadı. Bağlantıyı kontrol edin.'
                    session.publish()
                    process.terminate()


        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.connection.settimeout(12)
                try:
                    request = json.loads(self.rfile.readline(MAX_REQUEST))
                    result = session.dispatch(request)
                except (ValueError, KeyError, TypeError) as error:
                    result = dict(error=str(error), delivery='not_sent')
                except OSError:
                    result = dict(error='Antigravity ile bağlantı kesildi.', delivery='uncertain')
                try:
                    self.wfile.write(encode(result))
                except OSError:
                    pass

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        def read():
            try:
                for line in process.stdout:
                    with session.lock:
                        was_loading = session.loading
                        session.incoming(json.loads(line))
                        if was_loading and not session.loading and not session.error:
                            print('Antigravity oturumu hazır.', flush=True)
            except (OSError, ValueError, KeyError, TypeError):
                pass
            finally:
                with session.lock:
                    session.error = session.error or 'Antigravity bağlantısı kapandı. Oturumu yeniden açın.'
                    session.pending.clear()
                    session.publish()

        with Server(str(path), Handler) as server:
            with session.lock:
                session.initialize()
            startup = threading.Timer(45, startup_timeout)
            startup.daemon = True
            startup.start()
            threading.Thread(target=read, daemon=True).start()
            server.serve_forever()
    finally:
        if startup:
            startup.cancel()
        if process:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=2)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        if claimed:
            claimed.close()
        shutil.rmtree(path.parent)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--madlen-agy', required=True)
    parser.add_argument('--executable', default='agy')
    parser.add_argument('--resume')
    arguments = parser.parse_args()
    serve(arguments.madlen_agy, arguments.executable, arguments.resume)
