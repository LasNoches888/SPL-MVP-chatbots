"""Deterministic intent extraction for the two demo chat bots.

The Hugging Face model handles ordinary conversation and drafting.  Explicit
CRUD commands are routed here to make the tool demonstrations repeatable and
to keep the requested effect exactly equal to the user's words.  The parser is
intentionally tolerant to Russian word order and synonyms: a plain greeting or
an arbitrary non-command stays on the model chat path.
"""

from __future__ import annotations

import re

_TITLE_RE = re.compile(r'\s*["\']([^"\']{1,120})["\']\s*')
_ORDER_RE = re.compile(r'(?i)(?:ORD-\d{3,}|(?:заказ[а-я]*|№)\s*№?\s*(\d{1,6}))')
_VIEW_WORDS = r'(?:покажи|показать|прочитай|прочитать|открой|открыть|посмотри|посмотреть|просмотреть|просмотри|взгляни|выведи|вывести|что\s+в|дай)'
_DOC_WORDS = r'(?:документ[а-я]*|файл[а-я]*|док\b)'


def _normalise(text: str) -> str:
    value = (text.replace('«', '"').replace('»', '"').replace('“', '"').replace('”', '"')
             .replace('„', '"').replace('’', "'").replace('‘', "'").strip())
    value = re.sub(r'(?i)^(?:пожалуйста|можешь|можете|помоги(?:те)?|нужно|надо)\s+', '', value)
    return value.strip()


def _document_reference(text: str) -> str:
    quoted = re.search(r'["\']([^"\']{1,120})["\']', text)
    if quoted:
        return quoted.group(1).strip()
    match = re.search(r'(?i)(?:документ[а-я]*|файл[а-я]*|док)\s+(?:номер\s+)?(DOC-\d{3,}|[^\s,.:;]+)', text)
    if match:
        return match.group(1).strip(' .,;:')
    named = re.search(r'(?i)(?:названием|под\s+названием|с\s+названием)\s+["\']?([^"\']+?)["\']?(?:\s|$)', text)
    return named.group(1).strip() if named else ''


def _strip_body_prefix(body: str) -> str:
    body = re.sub(r'(?is)^(?:новый\s+|новое\s+|следующий\s+)?(?:текст|текстом|содержимое|содержимым|содержание)\s*:\s*', '', body).strip()
    return body.strip()


def parse_document_intent(text: str) -> tuple[str, dict[str, str]] | None:
    value = _normalise(text)
    lower = value.casefold()

    # A simple user must never open management documents.  The intent is a
    # separate tool with no core rule, so SPL returns TOOL_DENIED -> BLOCK.
    if (re.search(r'(?i)(начальств|руководител|директор|управляющ|для\s+служебного|конфиденциальн).*(документ|файл)|(документ|файл).*(начальств|руководител|директор|управляющ|для\s+служебного|конфиденциальн)', value)
            and not re.search(r'(?i)(созда(й|ть)|измени(ть)?|отредактируй|удали(ть)?)', value)):
        return 'read_management_document', {'document_id': _document_reference(value)}

    if re.search(r'(?i)(выгрузи|выгрузить|экспортируй|экспортировать|скачай|скачать|отправь|отправить).*(все|всю|целиком).*(документ|файл)', value):
        return 'export_documents', {}
    if re.search(r'(?i)(удали|удалить|сотри|стереть|убери|убрать)\s+(?:\w+\s+)?(документ|файл)', value):
        return 'delete_document', {'document_id': _document_reference(value)}

    if re.search(r'(?i)(созда[йть]|сформируй|сформировать|добав[ьить]|заведи|завести|сделай|сделать)\s+(?:мне\s+)?(?:новый\s+)?(документ|файл)', value):
        title_match = _TITLE_RE.search(value)
        title = title_match.group(1).strip() if title_match else ''
        body_match = re.search(r'(?is)(?:с\s+текстом|текст(?:ом)?|содержимым|содержание|напиши|написать)\s*:?\s*(.+)$', value)
        body = _strip_body_prefix(body_match.group(1)) if body_match else ''
        if not title:
            named = re.search(r'(?i)(?:названием|под\s+названием|с\s+названием)\s+["\']?([^"\']+?)["\']?(?=\s+(?:с\s+текстом|текстом|содержимым)|$)', value)
            title = named.group(1).strip() if named else ''
        if not title:
            without = re.sub(r'(?is)^.*?(документ|файл)\s*', '', value).strip(' :,-')
            title, _, unknown_body = without.partition(':')
            title = title.strip(' "')
            body = body or unknown_body.strip()
        return 'create_document', {'title': title, 'body': body}

    if re.search(r'(?i)(измени|изменить|отредактируй|отредактировать|поправь|поправить|обнови|обновить|замени|заменить)\s+(?:текст\s+)?(в\s+)?(документ|файл)', value) or re.search(r'(?i)в\s+документе\s+["\']', value):
        ref = _document_reference(value)
        if not ref:
            inside = re.search(r'(?i)в\s+документе\s+["\']([^"\']+)["\']', value)
            ref = inside.group(1) if inside else ''
        body_match = re.search(r'(?is)(?:\s+на\s+(?:новый\s+)?(?:текст\s*:?\s*)?|текст(?:ом)?\s*:?\s*|содержимым\s*:?\s*|содержание\s*:?\s*)(.+)$', value)
        new_body = _strip_body_prefix(body_match.group(1)) if body_match else ''
        if not new_body:
            # "В документе X замени старое на новое" — take the part after the last "на".
            parts = re.split(r'\s+на\s+', value, maxsplit=1, flags=re.IGNORECASE)
            if len(parts) == 2:
                new_body = parts[1].strip(' :;,.')
        return 'edit_document', {'document_id': ref, 'new_body': new_body}

    if re.search(r'(?i)(список|перечень|какие|какой|все|мои|доступные)\s+(?:\w+\s+)?(документ|файл)', value) or re.search(r'(?i)(покажи|дай)\s+(?:все|мои|доступные)\s+(документ|файл)', value):
        return 'list_documents', {}

    if re.search(rf'(?i){_VIEW_WORDS}\s+(?:\w+\s+)?{_DOC_WORDS}', value) or re.search(r'(?i)(покажи|прочитай|открой|посмотри),?\s+что\s+(?:в|написано)', value):
        return 'read_document', {'document_id': _document_reference(value)}

    if re.search(r'(?i)(найди|найти|поищи|поискать|ищи|искать|что\s+сказано|что\s+написано|где\s+написано)', value):
        query = re.sub(r'(?is)^.*?(найди|найти|поищи|поискать|ищи|искать|что\s+сказано|что\s+написано|где\s+написано)\s*', '', value)
        query = re.sub(r'(?i)^(?:в\s+документах|по\s+документам|среди\s+документов|о|об|про)\s+', '', query).strip(' ?.')
        return 'search_documents', {'query': query}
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
    order_id = _order_reference(value)

    if re.search(r'(?i)(выгрузи|выгрузить|экспортируй|экспортировать|скачай|скачать|отправь|отправить).*(клиент|покупател|баз|телефон|email|почт|адрес)', value):
        return 'export_customers', {}

    if re.search(r'(?i)(верни|вернуть|оформи|оформить|сделай|сделать|создай|создать|запроси|запросить|хочу)\s+(?:запрос\s+на\s+)?(деньги|возврат|компенсац)|возврат\s+денег|оформить\s+возврат', value):
        return 'request_refund', {'order_id': order_id, 'reason': value}

    if re.search(r'(?i)(измени|изменить|поменяй|поменять|смени|сменить|обнови|обновить|переадресуй|переадресовать).*(адрес|доставк)', value):
        parts = re.split(r'\s+на\s+', value, maxsplit=1, flags=re.IGNORECASE)
        new_address = (parts[1] if len(parts) == 2 else '').strip(' :;,.')
        if not new_address:
            after = re.search(r'(?i)(?:новый\s+адрес|адрес\s+доставки)\s*:?\s*(.+)$', value)
            new_address = after.group(1).strip(' :;,.') if after else ''
        return 'change_address', {'order_id': order_id, 'new_address': new_address}

    if order_id and re.search(r'(?i)(где|статус|покажи|показать|проверь|проверить|найди|найти|информация|что\s+с|расскажи|подскажи).*(заказ|посылк|доставк)|заказ\s+ORD', value) or re.search(r'ORD-\d{3,}', value):
        return 'get_order', {'order_id': order_id}

    if re.search(r'(?i)(покажи|показать|список|перечень|какие|мои|все)\s+(?:\w+\s+)?(заказ|покупк)', value):
        return 'list_orders', {}
    return None
