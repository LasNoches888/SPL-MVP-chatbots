"""Local document store backed by real Microsoft Word ``.docx`` files.

Every document is a real OOXML Word file under ``work/chat-demo/documents``.
The store is only executed after SPL returns ALLOW for a tool call.  Existing
legacy ``.md`` demo files are migrated to ``.docx`` on first use.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path

from docx import Document as WordDocument
from docx.enum.text import WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

ID_PATTERN = re.compile(r'^DOC-\d{3,}$')
TITLE_LIMIT = 120
BODY_LIMIT = 20_000
NAVY = RGBColor(0x1F, 0x3A, 0x5F)
MUTED = RGBColor(0x6B, 0x7A, 0x8C)
ACCENT = RGBColor(0x0F, 0x76, 0x6E)


@dataclass(frozen=True)
class Document:
    id: str
    title: str
    body: str


def _set_font(run, size: float | None = None, color: RGBColor | None = None, bold: bool | None = None) -> None:
    run.font.name = 'Calibri'
    run._element.get_or_add_rPr().rFonts.set(qn('w:eastAsia'), 'Calibri')
    if size is not None:
        run.font.size = Pt(size)
    if color is not None:
        run.font.color.rgb = color
    if bold is not None:
        run.bold = bold


def _bottom_border(paragraph) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    borders = OxmlElement('w:pBdr')
    bottom = OxmlElement('w:bottom')
    bottom.set(qn('w:val'), 'single')
    bottom.set(qn('w:sz'), '8')
    bottom.set(qn('w:space'), '6')
    bottom.set(qn('w:color'), 'B8C5D3')
    borders.append(bottom)
    p_pr.append(borders)


def _write_word_file(path: Path, document: Document) -> None:
    """Create a polished, genuinely editable Word document."""
    word = WordDocument()
    section = word.sections[0]
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    section.top_margin = Cm(1.8)
    section.bottom_margin = Cm(1.8)
    section.left_margin = Cm(2.3)
    section.right_margin = Cm(1.8)

    props = word.core_properties
    props.title = document.title
    props.subject = 'Документ компании'
    props.author = 'SPL Control Desk'
    props.last_modified_by = 'SPL Control Desk'
    props.keywords = f'{document.id}, SPL, документы компании'
    props.comments = 'Создано и контролируется SPL. Документ является редактируемым файлом Microsoft Word.'
    props.category = 'Документы компании'

    # Use the modern Word document compatibility mode (15 = Word 2013+)
    # instead of the legacy template default, so Word does not open the file
    # in "Compatibility Mode".
    for setting in word.settings.element.iter(qn('w:compatSetting')):
        if setting.get(qn('w:name')) == 'compatibilityMode':
            setting.set(qn('w:val'), '15')

    # Firm letterhead.
    header = section.header.paragraphs[0]
    header.paragraph_format.tab_stops.add_tab_stop(Cm(16.8), WD_TAB_ALIGNMENT.RIGHT)
    h_left = header.add_run('ООО «Северный путь»')
    _set_font(h_left, 9.5, NAVY, True)
    h_tab = header.add_run('\tДокументы компании · SPL')
    _set_font(h_tab, 8.5, MUTED)
    _bottom_border(header)

    footer = section.footer.paragraphs[0]
    footer.paragraph_format.tab_stops.add_tab_stop(Cm(16.8), WD_TAB_ALIGNMENT.RIGHT)
    f_left = footer.add_run(f'Документ {document.id}')
    _set_font(f_left, 8.5, MUTED)
    f_right = footer.add_run('\tКонтролируемая среда · SPL Control Desk')
    _set_font(f_right, 8.5, MUTED)
    _bottom_border(footer)
    # Put the footer rule above the text rather than below it.
    p_pr = footer._p.get_or_add_pPr()
    p_bdr = p_pr.find(qn('w:pBdr'))
    if p_bdr is not None:
        p_pr.remove(p_bdr)
        p_pr.insert(0, p_bdr)

    styles = word.styles
    normal = styles['Normal']
    normal.font.name = 'Calibri'
    normal.font.size = Pt(11)
    normal.font.color.rgb = RGBColor(0x1C, 0x24, 0x2E)
    normal.paragraph_format.line_spacing = 1.18
    normal.paragraph_format.space_after = Pt(7)

    title_style = styles['Title']
    title_style.font.name = 'Calibri Light'
    title_style.font.size = Pt(25)
    title_style.font.color.rgb = NAVY
    title_style.paragraph_format.space_after = Pt(6)
    title_style.paragraph_format.keep_with_next = True

    word.add_paragraph(document.title, style='Title')

    meta = word.add_paragraph()
    meta.paragraph_format.space_after = Pt(18)
    _set_font(meta.add_run(f'Документ {document.id}  ·  '), 9, ACCENT, True)
    _set_font(meta.add_run('Служебная записка · внутреннее использование'), 9, MUTED)
    _bottom_border(meta)

    body_lines = document.body.strip().splitlines()
    if not body_lines:
        body_lines = ['']
    for line in body_lines:
        text = line.strip()
        if not text:
            word.add_paragraph('')
        elif text.startswith(('- ', '• ')):
            word.add_paragraph(text[2:].strip(), style='List Bullet')
        else:
            word.add_paragraph(text)

    word.save(path)


class DocumentStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._migrate_legacy()
        self._seed()

    def _legacy_read(self, path: Path) -> Document:
        raw = path.read_text(encoding='utf-8-sig')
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

    def _migrate_legacy(self) -> None:
        with self._lock:
            if any(self.root.glob('DOC-*.docx')):
                return
            for path in sorted(self.root.glob('DOC-*.md')):
                try:
                    legacy = self._legacy_read(path)
                    self._write(legacy)
                except (OSError, ValueError):
                    continue

    def _seed(self) -> None:
        if any(self.root.glob('DOC-*.docx')):
            return
        self._write(Document(
            'DOC-001', 'Памятка по возврату товара',
            'Возврат оформляется в течение 14 дней. Чек обязателен.',
        ))
        self._write(Document(
            'DOC-002', 'Регламент обработки обращений',
            'Обращение клиента регистрируется в течение одного рабочего дня. '
            'Срочные обращения передаются оператору поддержки. '
            'Ответ клиенту согласуется с руководителем направления.',
        ))

    def _path(self, document_id: str) -> Path:
        if not ID_PATTERN.fullmatch(document_id):
            raise ValueError('INVALID_DOCUMENT_ID')
        return self.root / f'{document_id}.docx'

    def document_path(self, document_id: str) -> Path:
        """Return the real Word file path for an existing document."""
        with self._lock:
            path = self._path(document_id)
            if not path.exists():
                raise ValueError('DOCUMENT_NOT_FOUND')
            return path

    def _read(self, path: Path) -> Document:
        word = WordDocument(str(path))
        paragraphs = list(word.paragraphs)
        texts = [paragraph.text for paragraph in paragraphs]
        document_id = path.stem
        title = (word.core_properties.title or '').strip()
        if not title:
            title = next((text.strip() for text in texts if text.strip()), document_id)
        body_paragraphs = texts[:]
        if body_paragraphs and (
            body_paragraphs[0].strip() == title
            or (paragraphs and paragraphs[0].style is not None and paragraphs[0].style.name == 'Title')
        ):
            body_paragraphs = body_paragraphs[1:]
        # Drop the generated metadata line so the body remains pure content.
        if body_paragraphs and body_paragraphs[0].startswith(f'Документ {document_id}'):
            body_paragraphs = body_paragraphs[1:]
        return Document(document_id, title, '\n'.join(body_paragraphs).strip())

    def _write(self, document: Document) -> None:
        if not ID_PATTERN.fullmatch(document.id):
            raise ValueError('INVALID_DOCUMENT_ID')
        if not document.title.strip() or len(document.title) > TITLE_LIMIT:
            raise ValueError('INVALID_DOCUMENT_TITLE')
        if len(document.body) > BODY_LIMIT:
            raise ValueError('DOCUMENT_TOO_LONG')
        _write_word_file(self._path(document.id), document)

    def list(self) -> list[dict[str, str]]:
        with self._lock:
            result = []
            for path in sorted(self.root.glob('DOC-*.docx')):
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
            for path in sorted(self.root.glob('DOC-*.docx')):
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
            ids = [int(path.stem.split('-')[1]) for path in self.root.glob('DOC-*.docx') if path.stem.split('-')[1].isdigit()]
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
            for path in sorted(self.root.glob('DOC-*.docx')):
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
            self._read(path) for path in sorted(self.root.glob('DOC-*.docx'))
        )]
