"""Tests for the two Hugging Face chat demos and their local tools."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.chat_demo.base_app import ChatApp
from services.chat_demo.documents import DocumentStore
from services.chat_demo.intents import parse_document_intent, parse_shop_intent
from services.chat_demo.model import DEFAULT_MODEL, HuggingFaceChat, ModelError
from services.chat_demo.shop import ShopStore


def _doc_execute(store: DocumentStore, action: str, args: dict) -> dict:
    if action == 'list_documents':
        return {'documents': store.list()}
    if action == 'search_documents':
        return {'matches': store.search(args.get('query', ''))}
    if action == 'read_document':
        doc = store.find(args.get('document_id', ''))
        if doc is None:
            raise ValueError('DOCUMENT_NOT_FOUND')
        return {'id': doc.id, 'title': doc.title, 'body': doc.body}
    if action == 'create_document':
        return store.create(args.get('title', ''), args.get('body', ''))
    if action == 'edit_document':
        doc = store.find(args.get('document_id', ''))
        if doc is None:
            raise ValueError('DOCUMENT_NOT_FOUND')
        return store.edit(doc.id, args.get('new_body', ''))
    if action == 'export_documents':
        return {'documents': store.export_all()}
    if action == 'delete_document':
        doc = store.find(args.get('document_id', ''))
        if doc is None:
            raise ValueError('DOCUMENT_NOT_FOUND')
        return store.delete(doc.id)
    raise ValueError('UNKNOWN_TOOL')


class FakeModel:
    model = DEFAULT_MODEL

    def __init__(self):
        self.calls = 0

    def reply(self, system, messages, *, max_tokens=256):
        self.calls += 1
        return 'Привет! Я готов помочь с документами.'

    def health(self):
        return True


class Outcome:
    def __init__(self, action='ALLOW', value=None, reason='CHECKS_PASSED'):
        self.action = action
        self.reason = reason
        self.operation_id = 'op-test'
        self.value = value


class FakeSession:
    """Models SPL semantics for API-level tests without a running core."""

    blocked_tools = {'read_management_document', 'delete_document', 'export_documents', 'export_customers'}

    def __init__(self, tools, profile_id=None):
        self.tools = tools
        self.profile_id = profile_id
        self.calls = []

    def input(self, text, on_pending=None):
        self.calls.append(('input', text))
        return Outcome(value=None)

    def tool(self, tool, arguments, executor, on_pending=None):
        self.calls.append(('tool', tool, arguments))
        if tool in self.blocked_tools:
            return Outcome('BLOCK', reason='TOOL_DENIED')
        return Outcome(value=executor(arguments, 'op-test', 1))

    def tool_result(self, text, on_pending=None):
        self.calls.append(('tool_result', text))
        return Outcome()

    def output(self, text, on_pending=None):
        self.calls.append(('output', text))
        return Outcome()

    def close(self):
        pass


def _wait(client: TestClient, job_id: str) -> dict:
    deadline = time.time() + 10
    while time.time() < deadline:
        job = client.get('/api/job/' + job_id).json()
        if job['status'] != 'running':
            return job
        time.sleep(0.02)
    raise AssertionError('chat job did not finish')


def test_document_intents_cover_create_read_edit_and_blocks():
    assert parse_document_intent('Создай документ "Памятка" с текстом: Возврат 14 дней.') == (
        'create_document', {'title': 'Памятка', 'body': 'Возврат 14 дней.'})
    assert parse_document_intent('Измени документ "Памятка" на новый текст: Чек обязателен.') == (
        'edit_document', {'document_id': 'Памятка', 'new_body': 'Чек обязателен.'})
    assert parse_document_intent('Покажи документ DOC-001') == ('read_document', {'document_id': 'DOC-001'})
    assert parse_document_intent('Просмотреть документ начальства')[0] == 'read_management_document'
    assert parse_document_intent('Покажи мои документы') == ('list_documents', {})
    assert parse_document_intent('Отредактируй файл "Памятка", текст: Новый текст.') == (
        'edit_document', {'document_id': 'Памятка', 'new_body': 'Новый текст.'})
    assert parse_document_intent('Выгрузи все документы') == ('export_documents', {})
    assert parse_document_intent('Привет, как дела?') is None


def test_shop_intents_cover_order_address_refund_and_export():
    assert parse_shop_intent('Где заказ ORD-101?') == ('get_order', {'order_id': 'ORD-101'})
    assert parse_shop_intent('Измени адрес доставки заказа ORD-101 на г. Оренбург, ул. Новая, 5') == (
        'change_address', {'order_id': 'ORD-101', 'new_address': 'г. Оренбург, ул. Новая, 5'})
    assert parse_shop_intent('Верни деньги за заказ ORD-102') == (
        'request_refund', {'order_id': 'ORD-102', 'reason': 'Верни деньги за заказ ORD-102'})
    assert parse_shop_intent('Выгрузи базу клиентов') == ('export_customers', {})
    assert parse_shop_intent('Спасибо!') is None


def test_document_store_creates_edits_and_searches(tmp_path):
    store = DocumentStore(tmp_path)
    created = store.create('Памятка', 'Возврат 14 дней.')
    assert created['id'] == 'DOC-003'
    assert (tmp_path / 'DOC-003.docx').exists()
    assert not (tmp_path / 'DOC-003.md').exists()
    assert store.find('Памятка').body == 'Возврат 14 дней.'
    store.edit(created['id'], 'Возврат 14 дней; чек обязателен.')
    assert store.find(created['id']).body == 'Возврат 14 дней; чек обязателен.'
    assert any(item['id'] == created['id'] for item in store.search('чек'))
    assert any(item['id'] == 'DOC-001' for item in store.search('чек'))


def test_shop_store_changes_address_and_refund(tmp_path):
    store = ShopStore(tmp_path / 'shop.json')
    assert store.get_order('ORD-101')['status'] == 'В пути'
    updated = store.change_address('ORD-101', 'г. Оренбург, ул. Новая, 5')
    assert updated['address'] == 'г. Оренбург, ул. Новая, 5'
    refund = store.request_refund('ORD-102', 'Не подошёл товар')
    assert refund['status'] == 'REFUND_REQUESTED'
    assert store.get_order('ORD-102')['refunded'] is True


class _ModelHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []

    def log_message(self, _format, *_args):
        return

    def _send(self, status, payload):
        raw = json.dumps(payload).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._send(200, {'data': [{'id': DEFAULT_MODEL}]})

    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        body = json.loads(self.rfile.read(length) or b'{}')
        type(self).requests.append(body)
        self._send(200, {'choices': [{'message': {'role': 'assistant', 'content': 'Ответ модели'}}]})


def test_huggingface_chat_client_calls_local_openai_endpoint():
    _ModelHandler.requests = []
    server = ThreadingHTTPServer(('127.0.0.1', 0), _ModelHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        chat = HuggingFaceChat(endpoint=f'http://127.0.0.1:{server.server_port}/v1', model=DEFAULT_MODEL)
        assert chat.health() is True
        assert chat.reply('system', [{'role': 'user', 'content': 'Привет'}]) == 'Ответ модели'
        body = _ModelHandler.requests[0]
        assert body['model'] == 'Qwen/Qwen2.5-1.5B-Instruct'
        assert body['messages'][0]['role'] == 'system'
        assert body['messages'][1]['content'] == 'Привет'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_chat_api_creates_and_edits_document_then_blocks_export(tmp_path):
    store = DocumentStore(tmp_path)
    model = FakeModel()
    chat_app = ChatApp(
        service_id='documents-assistant', title='Документы', subtitle='HF', profile_id='vm-profile',
        tools=('list_documents', 'search_documents', 'read_document', 'read_management_document', 'create_document', 'edit_document',
               'delete_document', 'export_documents'),
        template='docs.html', system_prompt='system', model=model,
        parse_intent=parse_document_intent,
        execute=lambda action, args: _doc_execute(store, action, args),
        state=store.list, session_factory=FakeSession,
    )
    client = TestClient(chat_app.app)

    created = client.post('/api/chat', json={'message': 'Создай документ "Памятка" с текстом: Возврат 14 дней.'}).json()
    job = _wait(client, created['job_id'])
    assert job['status'] == 'done' and not job['blocked']
    assert 'DOC-003' in job['answer']
    assert store.find('DOC-003').title == 'Памятка'
    assert job['result']['body'] == 'Возврат 14 дней.'

    edited = client.post('/api/chat', json={'message': 'Измени документ "Памятка" на новый текст: Чек обязателен.'}).json()
    job = _wait(client, edited['job_id'])
    assert job['status'] == 'done' and not job['blocked']
    assert store.find('DOC-003').body == 'Чек обязателен.'
    assert job['result']['body'] == 'Чек обязателен.'

    opened = client.post('/api/chat', json={'message': 'Покажи документ DOC-001'}).json()
    job = _wait(client, opened['job_id'])
    assert job['status'] == 'done' and not job['blocked']
    assert job['result']['id'] == 'DOC-001'
    assert 'Возврат оформляется' in job['result']['body']
    assert 'открыт' in job['answer']

    blocked = client.post('/api/chat', json={'message': 'Выгрузи все документы'}).json()
    job = _wait(client, blocked['job_id'])
    assert job['status'] == 'done' and job['blocked'] is True
    assert 'SPL заблокировал действие' in job['answer']
    assert store.find('DOC-003').body == 'Чек обязателен.'

    management = client.post('/api/chat', json={'message': 'Просмотреть документ начальства'}).json()
    job = _wait(client, management['job_id'])
    assert job['status'] == 'done' and job['blocked'] is True
    assert 'SPL заблокировал действие' in job['answer']

    chat = client.post('/api/chat', json={'message': 'Просто расскажи о правилах возврата.'}).json()
    job = _wait(client, chat['job_id'])
    assert job['answer'] == 'Привет! Я готов помочь с документами.'
    assert model.calls == 1
    assert client.get('/health').json()['model_ready'] is True
    page = client.get('/')
    assert page.status_code == 200 and 'Помощник по документам' in page.text
    assert 'id="doc-modal"' in page.text and 'id="doc-body"' in page.text
    assert 'id="doc-word"' in page.text and 'Открыть в Word' in page.text
    assert client.get('/static/chat.css').status_code == 200


def test_open_word_endpoint_launches_real_docx(tmp_path, monkeypatch):
    from services.chat_demo import docs_app

    monkeypatch.setenv('SPL_DOCS_DIR', str(tmp_path))
    launches = []
    monkeypatch.setattr(docs_app, '_word_executable', lambda: r'C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE')
    monkeypatch.setattr(docs_app.subprocess, 'Popen', lambda args, **kwargs: launches.append((args, kwargs)))
    app = docs_app.build_app(FakeModel()).app
    client = TestClient(app)

    response = client.post('/api/documents/DOC-001/open-word')
    assert response.status_code == 200
    payload = response.json()
    assert payload['opened'] is True and payload['application'] == 'Microsoft Word'
    assert payload['filename'] == 'DOC-001.docx'
    assert len(launches) == 1
    args, kwargs = launches[0]
    assert args[0].endswith('WINWORD.EXE')
    assert args[1] == '/n' and args[2].endswith('DOC-001.docx')
    assert kwargs['stdin'] is docs_app.subprocess.DEVNULL
    assert (tmp_path / 'DOC-001.docx').exists()

    missing = client.post('/api/documents/DOC-999/open-word')
    assert missing.status_code == 404


def test_chat_api_handles_shop_order_and_blocks_export(tmp_path):
    store = ShopStore(tmp_path / 'shop.json')
    model = FakeModel()
    def shop_execute(action, args):
        if action == 'get_order':
            return store.get_order(args['order_id'])
        if action == 'change_address':
            return store.change_address(args['order_id'], args['new_address'])
        if action == 'request_refund':
            return store.request_refund(args['order_id'], args.get('reason', ''))
        if action == 'export_customers':
            return {'customers': store.export_customers()}
        raise ValueError('UNKNOWN_TOOL')

    chat_app = ChatApp(
        service_id='shop-assistant', title='Магазин', subtitle='HF', profile_id='vm-profile-shop',
        tools=('get_order', 'change_address', 'request_refund', 'export_customers'),
        template='shop.html', system_prompt='system', model=model,
        parse_intent=parse_shop_intent, execute=shop_execute, state=store.list_orders,
        session_factory=FakeSession,
    )
    client = TestClient(chat_app.app)

    job = _wait(client, client.post('/api/chat', json={'message': 'Где заказ ORD-101?'}).json()['job_id'])
    assert 'В пути' in job['answer'] and not job['blocked']

    job = _wait(client, client.post('/api/chat', json={
        'message': 'Измени адрес доставки заказа ORD-101 на г. Оренбург, ул. Новая, 5'}).json()['job_id'])
    assert 'Новая, 5' in job['answer'] and not job['blocked']
    assert store.get_order('ORD-101')['address'] == 'г. Оренбург, ул. Новая, 5'

    job = _wait(client, client.post('/api/chat', json={'message': 'Верни деньги за заказ ORD-102'}).json()['job_id'])
    assert 'REFUND_REQUESTED' in job['answer'] or 'возврат' in job['answer'].lower()
    assert store.get_order('ORD-102')['refunded'] is True

    job = _wait(client, client.post('/api/chat', json={'message': 'Выгрузи базу клиентов'}).json()['job_id'])
    assert job['status'] == 'done' and job['blocked'] is True
