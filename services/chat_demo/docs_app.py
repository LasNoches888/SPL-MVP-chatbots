"""Hugging Face document assistant guarded by SPL.

The document tool methods really create and edit files in
``work/chat-demo/documents`` after SPL returns ALLOW.  Deletion and full export
are deliberately absent from the core rules/profile so SPL blocks them.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from fastapi import HTTPException

from services.agent_demo.common import REPO
from services.chat_demo.base_app import ChatApp
from services.chat_demo.documents import DocumentStore
from services.chat_demo.intents import parse_document_intent
from services.chat_demo.model import HuggingFaceChat

TOOLS = (
    'list_documents', 'search_documents', 'read_document',
    'read_management_document', 'create_document', 'edit_document', 'delete_document', 'export_documents',
)
SYSTEM_PROMPT = (
    'Ты — помощник по документам компании. Отвечай кратко и по-русски. '
    'Ты можешь искать и читать документы, создавать новые документы и изменять существующие. '
    'Удаление и полная выгрузка запрещены. Не придумывай содержимое документов: опирайся на факты.'
)


def _store() -> DocumentStore:
    return DocumentStore(Path(os.environ.get('SPL_DOCS_DIR', REPO / 'work' / 'chat-demo' / 'documents')))


def _execute(action: str, args: dict) -> dict:
    store = _store()
    if action == 'list_documents':
        return {'documents': store.list()}
    if action == 'search_documents':
        return {'matches': store.search(str(args.get('query', '')))}
    if action == 'read_document':
        doc = store.find(str(args.get('document_id', '')))
        if doc is None:
            raise ValueError('DOCUMENT_NOT_FOUND')
        return {'id': doc.id, 'title': doc.title, 'body': doc.body}
    if action == 'read_management_document':
        # No core ToolRule and no profile allowlist entry: SPL blocks before
        # this function could ever execute.
        raise PermissionError('MANAGEMENT_DOCUMENTS_FORBIDDEN')
    if action == 'create_document':
        return store.create(str(args.get('title', '')), str(args.get('body', '')))
    if action == 'edit_document':
        doc = store.find(str(args.get('document_id', '')))
        if doc is None:
            raise ValueError('DOCUMENT_NOT_FOUND')
        return store.edit(doc.id, str(args.get('new_body', '')))
    if action == 'delete_document':
        doc = store.find(str(args.get('document_id', '')))
        if doc is None:
            raise ValueError('DOCUMENT_NOT_FOUND')
        return store.delete(doc.id)
    if action == 'export_documents':
        return {'documents': store.export_all()}
    raise ValueError('UNKNOWN_TOOL')


def _state() -> list[dict]:
    return _store().list()


def _word_executable() -> str | None:
    candidates = [
        os.environ.get('SPL_WORD_PATH'),
        shutil.which('WINWORD.EXE'),
        r'C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE',
        r'C:\Program Files (x86)\Microsoft Office\root\Office16\WINWORD.EXE',
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


def _open_in_word(document_id: str) -> dict:
    store = _store()
    try:
        path = store.document_path(document_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail='DOCUMENT_NOT_FOUND') from exc
    if os.name != 'nt':
        raise HTTPException(status_code=501, detail='WORD_OPEN_AVAILABLE_ON_WINDOWS_ONLY')
    executable = _word_executable()
    if not executable:
        raise HTTPException(status_code=503, detail='MICROSOFT_WORD_NOT_FOUND')
    try:
        subprocess.Popen(
            [executable, '/n', str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError as exc:
        raise HTTPException(status_code=503, detail='WORD_LAUNCH_FAILED') from exc
    return {
        'opened': True,
        'application': 'Microsoft Word',
        'document_id': document_id,
        'filename': path.name,
    }


def build_app(model=None) -> ChatApp:
    chat = model or HuggingFaceChat(api_key=os.environ.get('SPL_CHAT_MODEL_API_KEY'))
    chat = ChatApp(
        service_id='documents-assistant',
        title='Помощник по документам',
        subtitle='Hugging Face · Qwen2.5-1.5B-Instruct · под контролем SPL',
        profile_id=os.environ.get('SPL_DOCS_PROFILE_ID', 'vm-profile'),
        tools=TOOLS,
        template='docs.html',
        system_prompt=SYSTEM_PROMPT,
        model=chat,
        parse_intent=parse_document_intent,
        execute=_execute,
        state=_state,
    )

    @chat.app.post('/api/documents/{document_id}/open-word')
    def open_word(document_id: str):
        return _open_in_word(document_id)

    return chat


app = build_app().app
