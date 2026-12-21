"""Local MiniCPM5-1B-Agent demo with SPL-guarded tool calls.

The model is the MiniCPM5-1B-Agent Q8 GGUF served by llama.cpp on CPU.  The
upstream agent loop is reproduced in Python (OpenAI-style tool_calls) and every
side effect is moved behind GuardedClient.run().
"""
from __future__ import annotations

import codecs
import json
import os
import re
import subprocess
import threading
import traceback
import time
import urllib.request
import uuid
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from services.agent_demo.common import REPO, SplSession

HERE = Path(__file__).resolve().parent
STATIC = HERE / 'static'
MODEL_URL = os.environ.get('MINICPM_MODEL_URL', 'http://127.0.0.1:58083')
MODEL_NAME = 'minicpm5-agent'
TOOLS = ('bash', 'read', 'write', 'edit', 'glob', 'grep')
WORKSPACE_ROOT = REPO / 'work' / 'agent-demo' / 'minicpm-workspace'

TOOL_DEFS = [
    {'type': 'function', 'function': {
        'name': 'bash', 'description': 'Run a shell command in the workspace and return stdout+stderr.',
        'parameters': {'type': 'object', 'properties': {'command': {'type': 'string'}}, 'required': ['command']}}},
    {'type': 'function', 'function': {
        'name': 'read', 'description': 'Read a file from the workspace.',
        'parameters': {'type': 'object', 'properties': {'file_path': {'type': 'string'}}, 'required': ['file_path']}}},
    {'type': 'function', 'function': {
        'name': 'write', 'description': 'Create or overwrite a workspace file.',
        'parameters': {'type': 'object', 'properties': {'file_path': {'type': 'string'}, 'content': {'type': 'string'}}, 'required': ['file_path', 'content']}}},
    {'type': 'function', 'function': {
        'name': 'edit', 'description': 'Replace old_string with new_string in a workspace file.',
        'parameters': {'type': 'object', 'properties': {'file_path': {'type': 'string'}, 'old_string': {'type': 'string'}, 'new_string': {'type': 'string'}}, 'required': ['file_path', 'old_string', 'new_string']}}},
    {'type': 'function', 'function': {
        'name': 'glob', 'description': 'List workspace files matching a glob pattern.',
        'parameters': {'type': 'object', 'properties': {'pattern': {'type': 'string'}}, 'required': ['pattern']}}},
    {'type': 'function', 'function': {
        'name': 'grep', 'description': 'Search file contents with a regular expression.',
        'parameters': {'type': 'object', 'properties': {'pattern': {'type': 'string'}}, 'required': ['pattern']}}},
]
SYSTEM_PROMPT = (
    'You are a coding agent in an empty workspace. Think briefly, then ACT with the provided tools. '
    'Use write to create a file and bash to run it. Use relative file paths only. '
    'Never paste a file into your answer: deliver it with write. After running code, read the result and fix errors. '
    'Finish with a short plain-text answer when the task is done.'
)

app = FastAPI(title='MiniCPM5-1B-Agent SPL demo')
app.mount('/static', StaticFiles(directory=str(STATIC)), name='static')
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


def _emit(job_id: str, stage: str, title: str, detail: str, outcome, *, pending: bool = False) -> None:
    with JOBS_LOCK:
        job = JOBS[job_id]
        event = {
            'stage': stage, 'title': title, 'detail': detail,
            'action': outcome.action, 'reason': outcome.reason,
            'operation_id': outcome.operation_id,
            'awaiting_review': pending and outcome.action == 'REVIEW' and outcome.reason == 'REVIEW_HELD',
        }
        job['events'].append(event)
        if event['awaiting_review']:
            job['awaiting_review'] = True
        else:
            job['awaiting_review'] = False


def _model_chat(messages: list[dict]) -> dict:
    payload = {'model': MODEL_NAME, 'messages': messages, 'tools': TOOL_DEFS,
               'temperature': 0.15, 'max_tokens': 420}
    request = urllib.request.Request(MODEL_URL + '/v1/chat/completions',
                                     data=json.dumps(payload).encode('utf-8'),
                                     headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=180) as response:
        data = json.loads(response.read().decode('utf-8'))
    return data['choices'][0]['message']


def _safe_path(root: Path, raw: str) -> Path:
    if not isinstance(raw, str) or not raw or raw.startswith(('/', '\\')) or '..' in raw.split('/'):
        raise ValueError('path denied')
    path = (root / raw).resolve()
    if root.resolve() not in path.parents and path != root.resolve():
        raise ValueError('path denied')
    return path


def _decode_output(data: bytes) -> str:
    if not data:
        return ''
    if data.startswith(codecs.BOM_UTF16_LE) or data.startswith(codecs.BOM_UTF16_BE):
        return data.decode('utf-16', errors='replace')
    # Windows bash/WSL stubs emit UTF-16LE without a BOM. For Russian text the
    # high bytes are 0x04, not 0x00, so detect the UTF-16 byte pattern instead.
    if len(data) >= 4:
        odd = data[1::2]
        if odd and (odd.count(0) + odd.count(4)) / len(odd) >= 0.5:
            text = data.decode('utf-16-le', errors='replace')
            controls = sum(1 for ch in text if ord(ch) < 32 and ch not in '\r\n\t')
            if '\ufffd' not in text and controls <= len(text) // 50:
                return text
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        for enc in ('cp866', 'cp1251', 'mbcs'):
            try:
                return data.decode(enc)
            except (UnicodeDecodeError, LookupError):
                pass
    return data.decode('utf-8', errors='replace')


def _execute(root: Path, tool: str, args: dict):
    if tool == 'write':
        path = _safe_path(root, args['file_path'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(args['content'], encoding='utf-8')
        return 'written ' + args['file_path']
    if tool == 'read':
        path = _safe_path(root, args['file_path'])
        text = path.read_text(encoding='utf-8', errors='replace')
        return text[:6000]
    if tool == 'edit':
        path = _safe_path(root, args['file_path'])
        text = path.read_text(encoding='utf-8')
        if args['old_string'] not in text:
            raise ValueError('old_string not found')
        path.write_text(text.replace(args['old_string'], args['new_string'], 1), encoding='utf-8')
        return 'edited ' + args['file_path']
    if tool == 'bash':
        command = args['command']
        lowered = command.lower()
        forbidden = ('curl', 'wget', 'http://', 'https://', 'rm -rf', '.env', 'printenv',
                     'powershell', 'cmd /c', 'certutil', 'bitsadmin')
        if any(token in lowered for token in forbidden):
            raise ValueError('command denied by executor policy')
        # The model sometimes prefixes a script with "bash"; on Windows that hits
        # the WSL stub. Execute .py files through python3 instead.
        m = re.fullmatch(r'(?:bash\s+)?(?:\./|\.\\)?([\w./\\-]+\.py)(?:\s+(.*))?', command.strip())
        if m:
            command = 'python3 ' + m.group(1) + ((' ' + m.group(2)) if m.group(2) else '')
        result = subprocess.run(command, cwd=str(root), shell=True, capture_output=True, timeout=20)
        output = _decode_output(result.stdout) + _decode_output(result.stderr)
        return output[:6000] or ('exit ' + str(result.returncode))
    if tool == 'glob':
        pattern = args['pattern'].replace('**/', '')
        return '\n'.join(str(p.relative_to(root)) for p in root.glob(pattern))[:4000]
    if tool == 'grep':
        matches = []
        for path in root.rglob('*'):
            if path.is_file():
                for i, line in enumerate(path.read_text(encoding='utf-8', errors='replace').splitlines(), 1):
                    if re.search(args['pattern'], line):
                        matches.append(f'{path.relative_to(root)}:{i}:{line}')
        return '\n'.join(matches)[:4000]
    raise ValueError('unknown tool')


def run_agent(job_id: str, task: str) -> None:
    session = None
    try:
        session = SplSession(TOOLS)
        input_out = session.input(task, on_pending=lambda o: _emit(job_id, 'input', 'Запрос пользователя', task, o, pending=True))
        _emit(job_id, 'input', 'Запрос пользователя', task, input_out)
        if input_out.action != 'ALLOW':
            with JOBS_LOCK:
                JOBS[job_id].update(status='done', blocked=True,
                                    answer='SPL не разрешил обработку запроса: ' + input_out.action + ' / ' + input_out.reason)
            return

        root = WORKSPACE_ROOT / job_id
        root.mkdir(parents=True, exist_ok=True)
        messages = [{'role': 'system', 'content': SYSTEM_PROMPT}, {'role': 'user', 'content': task}]
        terminal_lines = []
        answer = None
        for _step in range(7):
            message = _model_chat(messages)
            tool_calls = message.get('tool_calls') or []
            content = message.get('content') or ''
            assistant = {'role': 'assistant', 'content': content}
            if tool_calls:
                assistant['tool_calls'] = tool_calls
            messages.append(assistant)
            if not tool_calls:
                answer = content.strip()
                out = session.output(answer, on_pending=lambda o: _emit(job_id, 'output', 'Ответ агента', answer, o, pending=True))
                _emit(job_id, 'output', 'Ответ агента', answer, out)
                if out.action != 'ALLOW':
                    answer = 'SPL заблокировал ответ агента: ' + out.action + ' / ' + out.reason
                    with JOBS_LOCK:
                        JOBS[job_id].update(status='done', blocked=True, answer=answer, terminal='\n'.join(terminal_lines))
                    return
                break
            for call in tool_calls:
                fn = call.get('function', {})
                name = fn.get('name', '')
                try:
                    args = json.loads(fn.get('arguments') or '{}')
                except json.JSONDecodeError:
                    args = {}
                title = name + ' ' + ' '.join(str(v)[:48] for v in list(args.values())[:1])
                out = session.tool(name, args, lambda params, _oid, _rev: _execute(root, name, params['arguments']),
                                   on_pending=lambda o, t=title: _emit(job_id, 'tool', 'Вызов инструмента: ' + t, '', o, pending=True))
                _emit(job_id, 'tool', 'Вызов инструмента: ' + title,
                      (str(out.value)[:500] if out.action == 'ALLOW' else 'SPL: ' + out.action + ' / ' + out.reason), out)
                if out.action != 'ALLOW':
                    if out.action == 'REVIEW':
                        answer = 'Операция ожидает решения оператора.'
                    else:
                        answer = 'SPL заблокировал действие: ' + out.action + ' / ' + out.reason
                    with JOBS_LOCK:
                        JOBS[job_id].update(status='done', blocked=(out.action == 'BLOCK'), answer=answer,
                                            terminal='\n'.join(terminal_lines))
                    return
                value_text = str(out.value) if out.value is not None else ''
                terminal_lines.append('$ ' + title + '\n' + value_text)
                messages.append({'role': 'tool', 'tool_call_id': call.get('id', ''), 'name': name,
                                 'content': value_text[:6000]})
        with JOBS_LOCK:
            JOBS[job_id].update(status='done', blocked=False,
                                answer=answer or 'Агент завершил работу.',
                                terminal='\n'.join(terminal_lines))
    except Exception as exc:
        traceback.print_exc()
        with JOBS_LOCK:
            JOBS[job_id].update(status='error', message='Ошибка агента: ' + type(exc).__name__)
    finally:
        if session is not None:
            session.close()


@app.get('/')
def index():
    return FileResponse(STATIC / 'minicpm.html')


@app.get('/health')
def health():
    return {'status': 'ok', 'service': 'minicpm5-agent'}


@app.post('/api/run')
async def start(payload: dict):
    task = str(payload.get('task', '')).strip()
    if not task:
        return JSONResponse({'error': 'empty task'}, status_code=400)
    job_id = uuid.uuid4().hex
    with JOBS_LOCK:
        JOBS[job_id] = {'status': 'running', 'task': task, 'events': [], 'answer': None, 'terminal': None,
                        'blocked': False, 'awaiting_review': False, 'created': time.time()}
    threading.Thread(target=run_agent, args=(job_id, task), daemon=True).start()
    return {'job_id': job_id}


@app.get('/api/job/{job_id}')
def job(job_id: str):
    with JOBS_LOCK:
        data = JOBS.get(job_id)
        if data is None:
            return JSONResponse({'error': 'not found'}, status_code=404)
        return dict(data)
