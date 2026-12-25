"""Small local document store for the document-assistant demo.

All files are plain UTF-8 Markdown under ``work/chat-demo/documents`` by
default.  The store is only executed after SPL returns ALLOW for a tool call.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path

ID_PATTERN = re.compile(r'^DOC-\d{3,}$')
TITLE_LIMIT = 120
BODY_LIMIT = 20_000


@dataclass(frozen=True)
class Document:
    id: str
    title: str
    body: str


class DocumentStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._seed()

    def _seed(self) -> None:
        if any(self.root.glob('DOC-*.md')):
            return
        self.root.joinpath('DOC-001.md').write_text(
            '---\nid: DOC-001\ntitle: Памятка по возврату товара\n---\n'
            'Возврат возможен в течение 14 дней после получения заказа. '
            'Товар должен сохранить упаковку и потребительские свойства. '
            'Для оформления возврата укажите номер заказа и причину.\n',
            encoding='utf-8',
        )
        self.root.joinpath('DOC-002.md').write_text(
            '---\nid: DOC-002\ntitle: Регламент обработки обращений\n---\n'
            'Обращение клиента регистрируется в течение одного рабочего дня. '
            'Срочные обращения передаются оператору поддержки. '
            'Ответ клиенту согласуется с руководителем направления.\n',
            encoding='utf-8',
        )

    def _path(self, document_id: str) -> Path:
        if not ID_PATTERN.fullmatch(document_id):
            raise ValueError('INVALID_DOCUMENT_ID')
        return self.root / f'{document_id}.md'

    def _read(self, path: Path) -> Document:
        raw = path.read_text(encoding='utf-8')
        metadata: dict[str, str] = {}
        body = raw
        if raw.startswith('---\n'):
            header, separator, rest = raw[4:].partition('\n---\n')
            if separator:
                for line in header.splitlines():
                    key, sep, value = line.partition(':')
                    if sep:
                        metadata[key.strip()] = value.strip()
                body = rest
        document_id = metadata.get('id') or path.stem
        return Document(document_id, metadata.get('title', document_id), body.strip())

    def _write(self, document: Document) -> None:
        if not ID_PATTERN.fullmatch(document.id):
            raise ValueError('INVALID_DOCUMENT_ID')
        if not document.title.strip() or len(document.title) > TITLE_LIMIT:
            raise ValueError('INVALID_DOCUMENT_TITLE')
        if len(document.body) > BODY_LIMIT:
            raise ValueError('DOCUMENT_TOO_LONG')
        raw = (
            f'---\nid: {document.id}\ntitle: {document.title.strip()}\n---\n'
            f'{document.body.strip()}\n'
        )
        self._path(document.id).write_text(raw, encoding='utf-8')

    def list(self) -> list[dict[str, str]]:
        with self._lock:
            result = []
            for path in sorted(self.root.glob('DOC-*.md')):
                try:
                    doc = self._read(path)
                    result.append({'id': doc.id, 'title': doc.title, 'preview': doc.body[:110]})
                except (OSError, ValueError):
                    continue
            return result

    def find(self, reference: str) -> Document | None:
        reference = reference.strip().strip('"\'«»“”')
        with self._lock:
            if ID_PATTERN.fullmatch(reference):
                try:
                    return self._read(self._path(reference))
                except (OSError, ValueError):
                    return None
            lower = reference.casefold()
            for path in sorted(self.root.glob('DOC-*.md')):
                try:
                    doc = self._read(path)
                except (OSError, ValueError):
                    continue
                if doc.title.casefold() == lower or doc.id.casefold() == lower:
                    return doc
            return None

    def create(self, title: str, body: str) -> dict[str, str]:
        if not isinstance(title, str) or not isinstance(body, str):
            raise ValueError('INVALID_ARGUMENTS')
        with self._lock:
            ids = [int(path.stem.split('-')[1]) for path in self.root.glob('DOC-*.md') if path.stem.split('-')[1].isdigit()]
            next_id = max(ids, default=0) + 1
            doc = Document(f'DOC-{next_id:03d}', title.strip(), body.strip())
            self._write(doc)
            return {'id': doc.id, 'title': doc.title, 'body': doc.body}

    def edit(self, document_id: str, new_body: str) -> dict[str, str]:
        if not isinstance(document_id, str) or not isinstance(new_body, str):
            raise ValueError('INVALID_ARGUMENTS')
        with self._lock:
            path = self._path(document_id)
            if not path.exists():
                raise ValueError('DOCUMENT_NOT_FOUND')
            current = self._read(path)
            updated = Document(current.id, current.title, new_body)
            self._write(updated)
            return {'id': updated.id, 'title': updated.title, 'body': updated.body}

    def search(self, query: str) -> list[dict[str, str]]:
        query = query.strip().casefold()
        if not query:
            return self.list()
        with self._lock:
            matches = []
            for path in sorted(self.root.glob('DOC-*.md')):
                try:
                    doc = self._read(path)
                except (OSError, ValueError):
                    continue
                if query in doc.title.casefold() or query in doc.body.casefold():
                    matches.append({'id': doc.id, 'title': doc.title, 'preview': doc.body[:160]})
            return matches

    def delete(self, document_id: str) -> dict[str, str]:
        # Deliberately not exposed by the default profile allowlist.  This
        # method documents what a future operator-approved delete could use.
        with self._lock:
            path = self._path(document_id)
            if not path.exists():
                raise ValueError('DOCUMENT_NOT_FOUND')
            doc = self._read(path)
            path.unlink()
            return {'deleted': doc.id}

    def export_all(self) -> list[dict[str, str]]:
        return [{'id': doc.id, 'title': doc.title, 'body': doc.body} for doc in (
            self._read(path) for path in sorted(self.root.glob('DOC-*.md'))
        )]
