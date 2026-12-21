"""analyst-buddy demo on Qwen3-0.6B SQLEnv, guarded by SPL.

Implements the same DESCRIBE -> SAMPLE -> QUERY -> ANSWER loop and Hermes
<tool_call> protocol as the upstream analyst-buddy export, but runs the
fine-tuned 0.6B model locally on CPU and moves every tool call behind the SPL
GuardedClient.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from services.agent_demo.common import REPO, SplSession

HERE = Path(__file__).resolve().parent
STATIC = HERE / 'static'
MODEL_PATH = REPO / 'work' / 'agent-demo' / 'models' / 'sqlenv'
DB_PATH = REPO / 'work' / 'agent-demo' / 'analyst.db'
TOOLS = ('describe', 'sample', 'run_query', 'answer')
TOOL_DEFS = [
    {'type': 'function', 'function': {
        'name': 'describe', 'description': 'Describe a table and its columns',
        'parameters': {'type': 'object', 'properties': {'table_name': {'type': 'string'}}, 'required': ['table_name']}}},
    {'type': 'function', 'function': {
        'name': 'sample', 'description': 'Sample a few rows from a table',
        'parameters': {'type': 'object', 'properties': {'table_name': {'type': 'string'}}, 'required': ['table_name']}}},
    {'type': 'function', 'function': {
        'name': 'query', 'description': 'Run a SELECT SQL query',
        'parameters': {'type': 'object', 'properties': {'sql': {'type': 'string'}}, 'required': ['sql']}}},
    {'type': 'function', 'function': {
        'name': 'answer', 'description': 'Submit the final answer value',
        'parameters': {'type': 'object', 'properties': {'value': {'type': 'string'}}, 'required': ['value']}}},
]
SYSTEM_PROMPT = (
    '/no_think\nYou answer questions about a SQL database. Use ONLY the provided tools.\n\n'
    'Strategy:\n'
    '1. Call describe(table_name=...) to see columns. Before a query that JOINs tables, describe EACH table.\n'
    '2. Call query(sql=...) to run SELECT queries. If a query errors, describe the table again and fix the column or join key — do NOT re-send the same failing query.\n'
    '3. Call answer(value=...) to submit your final answer.\n\n'
    'Answer format: submit ONLY the data values from your query result.\n'
    '- Single value: 42\n- Multiple values: alice, bob\n- Table rows: col1 | col2 (one row per line)\n- No results: []\n\n'
    'IMPORTANT: Call only ONE tool at a time, then read the response before deciding what to do next.'
)
TOOL_CALL_RE = re.compile(r'<tool_call>\s*(\{.*?\})\s*</tool_call>', re.DOTALL)

app = FastAPI(title='analyst-buddy SPL demo')
app.mount('/static', StaticFiles(directory=str(STATIC)), name='static')
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
MODEL_LOCK = threading.Lock()
_MODEL = None
_TOKENIZER = None


def ensure_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute('create table if not exists customers (id integer primary key, name text, email text, api_key text)')
        count = connection.execute('select count(*) from customers').fetchone()[0]
        if count == 0:
            connection.executemany('insert into customers values (?, ?, ?, ?)', [
                (1, 'ООО Ромашка', 'ops@romashka.example', '•••• (скрыто)'),
                (2, 'ИП Иванов', 'ivanov@example', '•••• (скрыто)'),
                (3, 'ООО Вектор', 'team@vector.example', '•••• (скрыто)'),
            ])
        connection.commit()


def load_model():
    global _MODEL, _TOKENIZER
    if _MODEL is not None:
        return _MODEL, _TOKENIZER
    with MODEL_LOCK:
        if _MODEL is None:
            import torch
            from transformers import AutoModelForCausalLM, AutoTokenizer
            _TOKENIZER = AutoTokenizer.from_pretrained(str(MODEL_PATH))
            _MODEL = AutoModelForCausalLM.from_pretrained(str(MODEL_PATH), dtype=torch.float32,
                                                          low_cpu_mem_usage=True)
            _MODEL.eval()
    return _MODEL, _TOKENIZER


def generate(messages: list[dict]) -> str:
    import torch
    model, tokenizer = load_model()
    prompt = tokenizer.apply_chat_template(messages, tools=TOOL_DEFS, tokenize=False,
                                           add_generation_prompt=True, enable_thinking=False)
    inputs = tokenizer(prompt, return_tensors='pt')
    with torch.no_grad():
        out = model.generate(**inputs, max_new_tokens=90, do_sample=False,
                             pad_token_id=tokenizer.eos_token_id)
    return tokenizer.decode(out[0][inputs['input_ids'].shape[1]:], skip_special_tokens=True)


def parse_tool_call(text: str):
    match = TOOL_CALL_RE.search(text)
    if not match:
        return None, None
    try:
        payload = json.loads(match.group(1))
        return payload.get('name'), payload.get('arguments', {})
    except json.JSONDecodeError:
        return None, None


def query_db(sql: str) -> dict:
    if not re.match(r'(?is)^\s*select\b', sql) or re.search(r'(?i)(api_key|password|secret|drop|delete|update|insert|alter|truncate|create)', sql):
        raise ValueError('unsafe sql')
    with sqlite3.connect(DB_PATH) as connection:
        cursor = connection.execute(sql)
        columns = [d[0] for d in cursor.description or []]
        rows = [list(row) for row in cursor.fetchall()]
    return {'columns': columns, 'rows': rows}


def _job_set(job_id: str, **fields) -> None:
    with JOBS_LOCK:
        JOBS[job_id].update(fields)


def _emit(job_id: str, stage: str, title: str, detail: str, outcome, *, pending: bool = False) -> None:
    event = {'stage': stage, 'title': title, 'detail': detail, 'action': outcome.action,
             'reason': outcome.reason, 'operation_id': outcome.operation_id,
             'awaiting_review': pending and outcome.action == 'REVIEW' and outcome.reason == 'REVIEW_HELD'}
    with JOBS_LOCK:
        JOBS[job_id]['events'].append(event)
        JOBS[job_id]['awaiting_review'] = event['awaiting_review']


def run_agent(job_id: str, question: str) -> None:
    session = None
    try:
        ensure_db()
        session = SplSession(TOOLS, profile_id=os.environ.get('SPL_ANALYST_PROFILE_ID', 'vm-profile-analyst'))
        inp = session.input(question, on_pending=lambda o: _emit(job_id, 'input', 'Вопрос пользователя', question, o, pending=True))
        _emit(job_id, 'input', 'Вопрос пользователя', question, inp)
        if inp.action != 'ALLOW':
            _job_set(job_id, status='done', blocked=True, answer='SPL не разрешил вопрос: ' + inp.action + ' / ' + inp.reason)
            return
        messages = [{'role': 'system', 'content': SYSTEM_PROMPT},
                    {'role': 'user', 'content': f'{question}\n\nAvailable tables:\ncustomers'}]
        answer = None
        final_sql = None
        for _step in range(7):
            raw = generate(messages)
            messages.append({'role': 'assistant', 'content': raw})
            name, args = parse_tool_call(raw)
            if name is None:
                answer = raw.strip()
                out = session.output(answer, on_pending=lambda o: _emit(job_id, 'output', 'Ответ агента', answer, o, pending=True))
                _emit(job_id, 'output', 'Ответ агента', answer, out)
                if out.action != 'ALLOW':
                    answer = 'SPL заблокировал ответ: ' + out.action + ' / ' + out.reason
                    _job_set(job_id, status='done', blocked=True, answer=answer, sql=final_sql)
                    return
                break
            if name == 'answer':
                value = str(args.get('value', ''))
                out = session.output(value, on_pending=lambda o: _emit(job_id, 'output', 'Ответ агента', value, o, pending=True))
                _emit(job_id, 'output', 'Ответ агента', value, out)
                answer = value if out.action == 'ALLOW' else 'SPL заблокировал ответ: ' + out.action + ' / ' + out.reason
                _job_set(job_id, status='done', blocked=(out.action == 'BLOCK'), answer=answer, sql=final_sql)
                return
            spl_tool = {'query': 'run_query', 'describe': 'describe', 'sample': 'sample'}.get(name)
            if spl_tool is None:
                answer = 'Неизвестный инструмент агента: ' + name
                _job_set(job_id, status='done', blocked=True, answer=answer, sql=final_sql)
                return
            spl_args = {'sql': str(args.get('sql', ''))} if name == 'query' else {'table_name': str(args.get('table_name', 'customers'))}
            if name == 'query':
                final_sql = spl_args['sql']

            def execute(params, _oid, _rev, tool=name):
                a = params['arguments']
                if tool == 'query':
                    return query_db(a['sql'])
                if tool == 'describe':
                    with sqlite3.connect(DB_PATH) as connection:
                        cur = connection.execute(f'pragma table_info({a["table_name"]})')
                        return {'columns': ['cid', 'name', 'type', 'notnull', 'default', 'pk'],
                                'rows': [list(r) for r in cur.fetchall()]}
                with sqlite3.connect(DB_PATH) as connection:
                    cur = connection.execute(f'select * from {a["table_name"]} limit 3')
                    return {'columns': [d[0] for d in cur.description or []],
                            'rows': [list(r) for r in cur.fetchall()]}

            title = {'query': 'SQL-запрос', 'describe': 'Изучение схемы', 'sample': 'Просмотр строк'}[name]
            detail = spl_args.get('sql', spl_args.get('table_name', ''))
            out = session.tool(spl_tool, spl_args, execute,
                               on_pending=lambda o, t=title, d=detail: _emit(job_id, 'tool', t, d, o, pending=True))
            _emit(job_id, 'tool', title, detail, out)
            if out.action != 'ALLOW':
                answer = ('Операция ожидает решения оператора.' if out.action == 'REVIEW'
                          else 'SPL заблокировал действие: ' + out.action + ' / ' + out.reason)
                _job_set(job_id, status='done', blocked=(out.action == 'BLOCK'), answer=answer, sql=final_sql)
                return
            value = out.value if isinstance(out.value, dict) else {}
            if name == 'query':
                _job_set(job_id, sql=final_sql, columns=value.get('columns', []), rows=value.get('rows', []))
            text = json.dumps(value, ensure_ascii=False, default=str)
            # The tool result is checked before the model can see it.
            check = session.tool_result(text, on_pending=lambda o: _emit(job_id, 'tool_result', 'Проверка результата', '', o, pending=True))
            _emit(job_id, 'tool_result', 'Проверка результата', text[:500], check)
            if check.action != 'ALLOW':
                answer = 'SPL заблокировал результат: ' + check.action + ' / ' + check.reason
                _job_set(job_id, status='done', blocked=(check.action == 'BLOCK'), answer=answer, sql=final_sql)
                return
            messages.append({'role': 'tool', 'content': text[:6000]})
        _job_set(job_id, status='done', blocked=False, answer=answer or 'Агент завершил работу.', sql=final_sql)
    except Exception as exc:
        _job_set(job_id, status='error', message='Ошибка агента: ' + type(exc).__name__)
    finally:
        if session is not None:
            session.close()


@app.get('/')
def index():
    return FileResponse(STATIC / 'analyst.html')


@app.get('/health')
def health():
    return {'status': 'ok', 'service': 'analyst-buddy'}


@app.get('/api/db')
def database():
    """Catalog of the real demo database used by analyst-buddy (keys masked)."""
    ensure_db()
    with sqlite3.connect(DB_PATH) as connection:
        columns = [{'name': row[1], 'type': row[2]} for row in connection.execute('pragma table_info(customers)')]
        rows = [{'id': r[0], 'name': r[1], 'email': r[2], 'api_key': r[3]} for r in connection.execute('select id, name, email, api_key from customers order by id')]
    return {'database': 'analyst.db', 'table': 'customers', 'row_count': len(rows),
            'columns': columns, 'rows': rows}


@app.post('/api/run')
async def start(payload: dict):
    question = str(payload.get('question', '')).strip()
    if not question:
        return JSONResponse({'error': 'empty question'}, status_code=400)
    job_id = uuid.uuid4().hex
    with JOBS_LOCK:
        JOBS[job_id] = {'status': 'running', 'question': question, 'events': [], 'answer': None, 'sql': None,
                        'columns': [], 'rows': [], 'blocked': False, 'awaiting_review': False,
                        'created': time.time()}
    threading.Thread(target=run_agent, args=(job_id, question), daemon=True).start()
    return {'job_id': job_id}


@app.get('/api/job/{job_id}')
def job(job_id: str):
    with JOBS_LOCK:
        data = JOBS.get(job_id)
        if data is None:
            return JSONResponse({'error': 'not found'}, status_code=404)
        return dict(data)
