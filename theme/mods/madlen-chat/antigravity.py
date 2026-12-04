"""Verify and route a managed Antigravity session on its owning machine."""
import base64
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from uuid import UUID, uuid4

from agy_session import exchange

SOURCE = Path(__file__).with_name('agy_session.py')
BOOTSTRAP = r'''
import hashlib,json,os,pathlib,shutil,sys,tempfile
request=json.load(sys.stdin)
destination=None
if request.get('source'):
    root=pathlib.Path.home()/'.cache/herdr-agy'
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    source=request['source'].encode()
    destination=root/('agy_session-'+hashlib.sha256(source).hexdigest()[:16]+'.py')
    if not destination.exists():
        with tempfile.NamedTemporaryFile(dir=root,delete=False) as file:
            file.write(source)
        os.replace(file.name,destination)
executable=shutil.which(request['executable'])
if not executable and request['executable']=='agy':
    candidate=pathlib.Path.home()/'.local/bin/agy'
    if os.access(candidate,os.X_OK):executable=str(candidate)
print(json.dumps(dict(python=sys.executable,script=str(destination),executable=executable)))
'''
REMOTE_CALL = r'''
import importlib.util,json,sys
request=json.load(sys.stdin)
spec=importlib.util.spec_from_file_location('agy_session',request.pop('script'))
module=importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
try:print(json.dumps(module.exchange(request.pop('token'),request),ensure_ascii=False))
except OSError:print(json.dumps(dict(error='Antigravity bağlantısı doğrulanamadı.',delivery='uncertain')))
'''


def remote(machine, source, request, timeout=18):
    if not re.fullmatch('[A-Za-z0-9_-]+', machine):
        raise ValueError('Geçersiz Antigravity makinesi.')
    try:
        response = subprocess.run(['hc', 'exec', '--on', machine, '--timeout', str(timeout),
                                   '--stdin', 'python3', '-c', source], input=json.dumps(request),
                                  text=True, capture_output=True, timeout=timeout + 4)
        if not response.returncode:
            return json.loads(response.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return dict(error='Uzak Antigravity bağlantısı doğrulanamadı.', delivery='uncertain')


def launch(machine=None, executable='agy', resume=None, probe=False):
    if resume:
        try:
            resume = str(UUID(resume.strip()))
        except ValueError:
            raise ValueError('Geçerli bir Antigravity konuşma kimliği girin.')
    if machine:
        prepared = remote(machine, BOOTSTRAP, dict(source=None if probe else SOURCE.read_text(), executable=executable))
    else:
        resolved = shutil.which(executable)
        if not resolved and executable == 'agy':
            resolved = shutil.which(str(Path.home() / '.local/bin/agy'))
        prepared = dict(python=sys.executable, script=str(SOURCE.resolve()), executable=resolved)
    if prepared.get('error'):
        raise ValueError(prepared['error'])
    if probe:
        return dict(executable=prepared.get('executable'))
    if not prepared.get('executable'):
        raise ValueError('Bu makinede agy çalıştırılamadı. Antigravity CLI kurulumunu kontrol edin.')
    return dict(argv=[prepared['python'], prepared['script'], '--madlen-agy', uuid4().hex,
                      '--executable', prepared['executable']] + (['--resume', resume] if resume else []))


def identity(metadata):
    foreground = metadata.get('foreground') or {}
    argv = foreground.get('argv') or []
    if len(argv) < 4 or not foreground.get('pid') or argv[2] != '--madlen-agy':
        return None
    path = Path(argv[1])
    if not path.is_absolute() or not re.fullmatch(r'agy_session(?:-[a-f0-9]{16})?\.py', path.name):
        return None
    if not re.fullmatch('[0-9a-f]{32}', argv[3]):
        return None
    return str(path), argv[3], foreground['pid']


def request(address, metadata, action, *, transport=True, **kwargs):
    binding = identity(metadata)
    if not binding:
        raise ValueError('Bu Antigravity sekmesi Madlen Studio sohbetinden başlatılmamış.')
    script, token, pid = binding
    payload = dict(action=action, pid=pid, **kwargs)
    if transport and '/' in address:
        return remote(address.split('/', 1)[0], REMOTE_CALL, dict(payload, script=script, token=token))
    try:
        return exchange(token, payload)
    except (OSError, ValueError):
        return dict(error='Antigravity bağlantısı doğrulanamadı. Oturum açılıyor olabilir.', delivery='uncertain')


def attachment_content(paths):
    import images
    if not isinstance(paths, list) or len(paths) > 3:
        raise ValueError('En fazla 3 görsel ekleyebilirsiniz.')
    root = (images.HOME / 'data/madlen-chat/uploads').resolve()
    result = []
    for path in paths:
        source = (images.HOME / path).resolve()
        mime = {'.png': 'image/png', '.jpg': 'image/jpeg', '.gif': 'image/gif', '.webp': 'image/webp'}.get(source.suffix)
        if not mime or source.parent != root or not source.is_file():
            raise ValueError('Görsel eki geçersiz; yeniden ekleyin.')
        with source.open('rb') as file:
            data = file.read(images.MAX_BYTES + 1)
        if len(data) > images.MAX_BYTES or source.stem != hashlib.sha256(data).hexdigest():
            raise ValueError('Görsel değişti; yeniden ekleyin.')
        preview = images.keep(data, upload=True)
        result.append(dict(preview=preview, content=dict(type='image', mimeType=mime,
                            data=base64.b64encode(data).decode())))
    return result


def history(address, metadata, message_id=None):
    result = request(address, metadata, 'snapshot', transport=False, limit=2000)
    if result.get('error') or not result.get('session'):
        raise ValueError(result.get('error') or 'Antigravity henüz hazır değil.')
    messages = [m for m in result['messages'] if m['role'] in ('assistant', 'user', 'artifact')]
    messages = [dict(m,text=m['text']+'\n<'+m['path']+'>') if m['role']=='artifact' else m for m in messages]
    if message_id is not None:
        messages = [m for m in messages if m['id'] == message_id]
    return dict(messages=messages[-50:], message_count=len(messages), session=result['session'], kind='antigravity')
