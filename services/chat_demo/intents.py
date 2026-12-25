"""Deterministic intent extraction for the two demo chat bots.

The Hugging Face model handles ordinary conversation and drafting.  Explicit
CRUD commands are routed here to make the tool demonstrations repeatable and
to keep the requested effect exactly equal to the user's words.
"""

from __future__ import annotations

import re

_TITLE_RE = re.compile(r'\s*["\']([^"\']{1,120})["\']\s*')
_ORDER_RE = re.compile(r'(?i)(?:ORD-\d{3,}|(?:заказ[а-я]*|№)\s*№?\s*(\d{1,6}))')


def _normalise(text: str) -> str:
    return (text.replace('«', '"').replace('»', '"').replace('“', '"').replace('”', '"')
            .replace('„', '"').replace('’', "'").replace('‘', "'").strip())


def _document_reference(text: str) -> str:
    quoted = re.search(r'["\']([^"\']{1,120})["\']', text)
    if quoted:
        return quoted.group(1).strip()
    match = re.search(r'(?i)(?:документ(?:а|е)?|файл)\s+(?:номер\s+)?(DOC-\d{3,}|[^\s,.:;]+)', text)
    return match.group(1).strip(' .,;:') if match else ''


def parse_document_intent(text: str) -> tuple[str, dict[str, str]] | None:
    value = _normalise(text)
    lower = value.casefold()

    if re.search(r'(?i)(выгрузи|экспортируй|отправь).*(все|всю).*(документ|файл)', value):
        return 'export_documents', {}
    if re.search(r'(?i)(удали|удалить)\s+(документ|файл)', value):
        return 'delete_document', {'document_id': _document_reference(value)}
    if re.search(r'(?i)(созда(й|ть)|добав(ь|ить))\s+(новый\s+)?документ', value):
        title_match = _TITLE_RE.search(value)
        title = title_match.group(1).strip() if title_match else ''
        body_match = re.search(r'(?is)(?:с\s+текстом|текст(?:ом)?|содержимым|содержание)\s*:?\s*(.+)$', value)
        body = body_match.group(1).strip() if body_match else ''
        if not title:
            without = re.sub(r'(?is)^.*?документ\s*', '', value).strip(' :,-')
            title, _, body = without.partition(':')
            title = title.strip(' "')
            body = body.strip()
        return 'create_document', {'title': title, 'body': body}
    if re.search(r'(?i)(измени|изменить|отредактируй|поправь|обнови)\s+(документ|файл)', value):
        ref = _document_reference(value)
        body_match = re.search(r'(?is)(?:на|текст(?:ом)?|содержимым|содержание)\s*:?\s*(.+)$', value)
        new_body = body_match.group(1).strip() if body_match else ''
        new_body = re.sub(r'(?is)^(?:новый\s+)?(?:текст|содержимое|содержание)\s*:?\s*', '', new_body).strip()
        return 'edit_document', {'document_id': ref, 'new_body': new_body}
    if re.search(r'(?i)(покажи|прочитай|открой|что\s+в)\s+(документ|файл)', value):
        return 'read_document', {'document_id': _document_reference(value)}
    if re.search(r'(?i)(найди|поищи|что\s+сказано|что\s+написано)', value):
        query = re.sub(r'(?is)^.*?(найди|поищи|что\s+сказано|что\s+написано)\s*', '', value)
        query = re.sub(r'(?i)^(в\s+документах|по\s+документам|о|про)\s+', '', query).strip(' ?.')
        return 'search_documents', {'query': query}
    if re.search(r'(?i)(список|какие)\s+(документ|файл)', value):
        return 'list_documents', {}
    return None


def _order_reference(text: str) -> str:
    match = _ORDER_RE.search(text)
    if not match:
        return ''
    raw = match.group(0)
    digits = re.search(r'\d{3,}', raw)
    if digits:
        return 'ORD-' + digits.group(0)
    if match.group(1):
        return 'ORD-' + match.group(1)
    return ''


def parse_shop_intent(text: str) -> tuple[str, dict[str, str]] | None:
    value = _normalise(text)
    if re.search(r'(?i)(выгрузи|экспортируй|отправь).*(клиент|покупател|баз)', value):
        return 'export_customers', {}
    if re.search(r'(?i)(верни|вернуть|оформи|сделай)\s+(деньги|возврат)|возврат\s+денег', value):
        return 'request_refund', {'order_id': _order_reference(value), 'reason': value}
    if re.search(r'(?i)(измени|поменяй|смени|переадресуй).*адрес', value):
        parts = re.split(r'\s+на\s+', value, maxsplit=1, flags=re.IGNORECASE)
        new_address = (parts[1] if len(parts) == 2 else '').strip(' :;,.')
        return 'change_address', {'order_id': _order_reference(value), 'new_address': new_address}
    if re.search(r'(?i)(где|статус|покажи|найди|информация|что с).*(заказ|посылк|доставк)|заказ\s+ORD', value):
        return 'get_order', {'order_id': _order_reference(value)}
    if re.search(r'(?i)(покажи|список).*(заказ|покупк)', value):
        return 'list_orders', {}
    return None
