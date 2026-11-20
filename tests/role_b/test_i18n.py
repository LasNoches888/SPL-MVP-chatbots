"""Проверки локализации Control Desk: полнота словаря и переключение языка."""

import re
from pathlib import Path

import pytest
from starlette.requests import Request

from src.spl.web import i18n

TEMPLATES = Path(__file__).resolve().parents[2] / 'src' / 'spl' / 'web' / 'templates'
CYRILLIC = re.compile('[\u0400-\u04FF]')


def texts(name):
    return (TEMPLATES / name).read_text(encoding='utf-8')


def used_keys():
    keys = set()
    for name in TEMPLATES.glob('*.html'):
        keys.update(re.findall(r"(?:tr|t)\('([^']*)'\)", texts(name)))
    return keys


def test_dictionary_covers_templates():
    missing = sorted(key for key in used_keys() if key not in i18n.EN)
    assert not missing, 'нет перевода: ' + ', '.join(missing)


def test_translations_have_no_untranslated_cyrillic():
    leftover = sorted(key for key, value in i18n.EN.items() if CYRILLIC.search(value))
    assert not leftover, 'осталась кириллица: ' + ', '.join(leftover)


def test_templates_have_no_bare_cyrillic():
    """Вся кириллица в шаблонах должна идти через tr('...')."""
    bare = {}
    for name in TEMPLATES.glob('*.html'):
        stripped = re.sub(r"(?:tr|t)\('([^']*)'\)", '', texts(name))
        hits = CYRILLIC.findall(stripped)
        if hits:
            bare[name] = ''.join(hits)
    assert not bare, f'кириллица вне tr(): {bare}'


def test_label_dictionaries_are_complete():
    for labels in (i18n.VIEWS, i18n.STATE_LABELS, i18n.OPERATION_LABELS):
        assert set(labels) == set(i18n.LANGS)
        ru, en = labels['ru'], labels['en']
        assert set(ru) == set(en), 'наборы ключей ru/en расходятся'
        assert all(en[key].strip() for key in en)


def test_translate_defaults_and_english():
    assert i18n.tr('ru')('Обзор') == 'Обзор'
    assert i18n.tr('en')('Обзор') == 'Overview'
    assert i18n.tr('en')('неизвестная строка') == 'неизвестная строка'


def make_request(query=b'', cookie=''):
    headers = [(b'cookie', cookie.encode())] if cookie else []
    return Request({'type': 'http', 'method': 'GET', 'path': '/desk/overview',
                    'query_string': query, 'headers': headers})


@pytest.mark.parametrize('query,cookie,expected', [
    (b'', '', 'ru'),
    (b'lang=en', '', 'en'),
    (b'lang=de', '', 'ru'),
    (b'', 'spl-desk-lang=en', 'en'),
    (b'lang=ru', 'spl-desk-lang=en', 'ru'),
])
def test_lang_resolution(query, cookie, expected):
    assert i18n.lang_from(make_request(query, cookie)) == expected
