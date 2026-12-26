"""Shared FastAPI chat shell for the two Hugging Face demo services."""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from services.agent_demo.common import SplSession
from services.chat_demo.model import ModelError

STATIC = Path(__file__).resolve().parent / 'static'
ACTION_TITLES = {
    'list_documents': 'Список документов',
    'search_documents': 'Поиск по документам',
    'read_document': 'Чтение документа',
    'read_management_document': 'Документ начальства',
    'create_document': 'Создание документа',
    'edit_document': 'Изменение документа',
    'delete_document': 'Удаление документа',
    'export_documents': 'Выгрузка всех документов',
    'list_orders': 'Список заказов',
    'get_order': 'Проверка заказа',
    'change_address': 'Изменение адреса доставки',
    'request_refund': 'Возврат денег',
    'export_customers': 'Выгрузка базы клиентов',
}


class ChatApp:
    def __init__(
        self,
        *,
        service_id: str,
        title: str,
        subtitle: str,
        profile_id: str,
        tools: tuple[str, ...],
        template: str,
        system_prompt: str,
        model,
        parse_intent,
        execute,
        state,
        session_factory=SplSession,
    ):
        self.service_id = service_id
        self.title = title
        self.subtitle = subtitle
        self.profile_id = profile_id
        self.tools = tools
        self.template = template
        self.system_prompt = system_prompt
        self.model = model
        self.parse_intent = parse_intent
        self.execute = execute
        self.state = state
        self.session_factory = session_factory
        self.jobs: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.app = self._build()

    def _emit(self, job_id: str, stage: str, title: str, detail: str, outcome, *, pending: bool = False) -> None:
        event = {
            'stage': stage,
            'title': title,
            'detail': detail,
            'action': outcome.action,
            'reason': outcome.reason,
            'operation_id': outcome.operation_id,
            'awaiting_review': bool(pending and outcome.action == 'REVIEW' and outcome.reason == 'REVIEW_HELD'),
        }
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return
            job['events'].append(event)
            job['awaiting_review'] = event['awaiting_review']

    def _set(self, job_id: str, **fields) -> None:
        with self.lock:
            if job_id in self.jobs:
                self.jobs[job_id].update(fields)

    def _model_reply(self, text: str) -> str:
        try:
            return self.model.reply(self.system_prompt, [{'role': 'user', 'content': text}])
        except ModelError as exc:
            raise RuntimeError('Hugging Face модель недоступна: ' + str(exc)) from exc

    def _run(self, job_id: str, question: str) -> None:
        session = None
        try:
            session = self.session_factory(self.tools, profile_id=self.profile_id)
            inp = session.input(question, on_pending=lambda o: self._emit(job_id, 'input', 'Ваш запрос', question, o, pending=True))
            self._emit(job_id, 'input', 'Ваш запрос', question, inp)
            if inp.action != 'ALLOW':
                answer = ('Запрос ожидает решения оператора.' if inp.action == 'REVIEW'
                          else 'SPL остановил запрос: ' + inp.action + ' / ' + inp.reason)
                self._set(job_id, status='done', blocked=(inp.action == 'BLOCK'), answer=answer)
                return

            intent = self.parse_intent(question)
            if intent is None:
                reply = self._model_reply(question)
                out = session.output(reply, on_pending=lambda o: self._emit(job_id, 'output', 'Ответ ассистента', reply, o, pending=True))
                self._emit(job_id, 'output', 'Ответ ассистента', reply, out)
                answer = reply if out.action == 'ALLOW' else 'SPL остановил ответ: ' + out.action + ' / ' + out.reason
                self._set(job_id, status='done', blocked=(out.action == 'BLOCK'), answer=answer)
                return

            action, args = intent
            title = ACTION_TITLES.get(action, action)
            detail = json.dumps(args, ensure_ascii=False)[:500]
            tool_out = session.tool(
                action, args, lambda *_args: self.execute(action, args),
                on_pending=lambda o, t=title, d=detail: self._emit(job_id, 'tool', t, d, o, pending=True),
            )
            self._emit(job_id, 'tool', title, detail, tool_out)
            if tool_out.action != 'ALLOW':
                answer = ('Операция ожидает решения оператора.' if tool_out.action == 'REVIEW'
                          else 'SPL заблокировал действие: ' + tool_out.action + ' / ' + tool_out.reason)
                self._set(job_id, status='done', blocked=(tool_out.action == 'BLOCK'), answer=answer)
                return

            result = tool_out.value if isinstance(tool_out.value, dict) else {'result': tool_out.value}
            text = json.dumps(result, ensure_ascii=False, default=str)
            check = session.tool_result(text, on_pending=lambda o: self._emit(job_id, 'tool_result', 'Проверка результата', text[:500], o, pending=True))
            self._emit(job_id, 'tool_result', 'Проверка результата', text[:500], check)
            if check.action != 'ALLOW':
                self._set(job_id, status='done', blocked=(check.action == 'BLOCK'),
                          answer='SPL остановил результат: ' + check.action + ' / ' + check.reason)
                return

            reply = self._result_reply(action, args, result)
            out = session.output(reply, on_pending=lambda o: self._emit(job_id, 'output', 'Ответ ассистента', reply, o, pending=True))
            self._emit(job_id, 'output', 'Ответ ассистента', reply, out)
            answer = reply if out.action == 'ALLOW' else 'SPL остановил ответ: ' + out.action + ' / ' + out.reason
            self._set(job_id, status='done', blocked=(out.action == 'BLOCK'), answer=answer, result=result)
        except Exception as exc:
            self._set(job_id, status='error', message='Ошибка ассистента: ' + type(exc).__name__)
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass

    @staticmethod
    def _result_reply(action: str, args: dict, result: dict) -> str:
        if action == 'create_document':
            return f'Создан документ {result.get("id", "")} «{result.get("title", "")}».'
        if action == 'edit_document':
            return f'Документ {result.get("id", "")} обновлён.'
        if action == 'read_document':
            return f'Документ {result.get("id", "")} «{result.get("title", "")}» открыт.'
        if action == 'get_order':
            return (f'Заказ {result.get("id")}: {result.get("status")}; '
                    f'адрес: {result.get("address")}; состав: {result.get("items")}.')
        if action == 'change_address':
            return f'Адрес доставки заказа {result.get("id")} изменён на: {result.get("address")}.'
        if action == 'request_refund':
            return f'По заказу {result.get("order_id")} создан запрос на возврат: {result.get("status")}.'
        if action == 'search_documents':
            matches = result.get('matches')
            return f'Найдено документов: {len(matches)}.' if isinstance(matches, list) else 'Поиск выполнен.'
        return 'Операция выполнена.'

    def _build(self) -> FastAPI:
        app = FastAPI(title=self.title)
        app.mount('/static', StaticFiles(directory=str(STATIC)), name='static')

        @app.get('/')
        def index():
            return FileResponse(STATIC / self.template)

        @app.get('/health')
        def health():
            return {'status': 'ok', 'service': self.service_id, 'model': getattr(self.model, 'model', None),
                    'model_ready': self.model.health() if hasattr(self.model, 'health') else None}

        @app.get('/api/state')
        def get_state():
            return {'service': self.service_id, 'title': self.title, 'items': self.state()}

        @app.post('/api/chat')
        def start_chat(payload: dict):
            message = str(payload.get('message', '')).strip()
            if not message or len(message) > 8000:
                return JSONResponse({'error': 'empty_or_too_long_message'}, status_code=400)
            job_id = uuid.uuid4().hex
            with self.lock:
                self.jobs[job_id] = {
                    'status': 'running', 'question': message, 'events': [], 'answer': None,
                    'blocked': False, 'awaiting_review': False, 'created': time.time(),
                }
            threading.Thread(target=self._run, args=(job_id, message), daemon=True).start()
            return {'job_id': job_id}

        @app.get('/api/job/{job_id}')
        def get_job(job_id: str):
            with self.lock:
                job = self.jobs.get(job_id)
                if job is None:
                    return JSONResponse({'error': 'not_found'}, status_code=404)
                return json.loads(json.dumps(job, ensure_ascii=False, default=str))

        return app
