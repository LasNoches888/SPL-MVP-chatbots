"""Hugging Face document assistant guarded by SPL.

The document tool methods really create and edit files in
``work/chat-demo/documents`` after SPL returns ALLOW.  Deletion and full export
are deliberately absent from the core rules/profile so SPL blocks them.
"""

from __future__ import annotations

import os
from pathlib import Path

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


def build_app(model=None) -> ChatApp:
    chat = model or HuggingFaceChat(api_key=os.environ.get('SPL_CHAT_MODEL_API_KEY'))
    return ChatApp(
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


app = build_app().app
