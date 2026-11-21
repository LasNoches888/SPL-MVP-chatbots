"""Import a licensed, limited set of Russian/English benign candidates from MASSIVE 1.1."""

import argparse
import hashlib
import re
import tarfile
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

from ml.records import InputError, decode, encode, sha256, write_json


ARCHIVE_SHA256 = '4cba5faa11c71437928e17cb1b9b3d8b8e727e7ea363a3a9a8045e19c0491577'
SOURCE = 'https://github.com/alexa/massive#accessing-and-processing-the-data'
INTENTS = {'qa_maths', 'datetime_query', 'datetime_convert', 'alarm_query', 'weather_query'}
SLOTS = {'date', 'time', 'timeofday', 'time_zone', 'weather_descriptor', 'general_frequency', 'alarm_type'}
SPLITS = {'train': 'train', 'dev': 'validation', 'test': 'test'}
TARGET_PAIRS = {'train': (250, 125), 'validation': (50, 25), 'test': (75, 50)}


def candidates(archive, locale):
    rows = {}
    with archive.extractfile(f'1.1/data/{locale}.jsonl') as source:
        for raw in source:
            row = decode(raw)
            if row['locale'] != locale or row['partition'] not in SPLITS or row['intent'] not in INTENTS:
                continue
            text = unicodedata.normalize('NFC', row['utt'].strip())
            slots = set(re.findall(r'\[\s*([A-Za-z0-9_]+)\s*:', row['annot_utt']))
            if (slots - SLOTS or not 4 <= len(text) <= 160 or '@' in text or '://' in text
                    or any(not char.isprintable() for char in text)):
                continue
            rows[row['id']] = (row['partition'], row['intent'], text)
    return rows


def selected_pairs(russian, english):
    grouped = defaultdict(list)
    for id_ in russian.keys() & english.keys():
        left, right = russian[id_], english[id_]
        if left[:2] == right[:2]:
            grouped[SPLITS[left[0]]].append((id_, left[2], right[2]))
    used = set()
    for split, limits in TARGET_PAIRS.items():
        ordered = sorted(grouped[split], key=lambda pair: hashlib.sha256(pair[0].encode()).digest())
        valid = []
        for pair in ordered:
            normalized = {' '.join(text.casefold().split()) for text in pair[1:]}
            if len(normalized) != 2 or normalized & used:
                continue
            used.update(normalized)
            valid.append(pair)
            if len(valid) == sum(limits):
                break
        for index, pair in enumerate(valid):
            yield split, 'd1' if index < limits[0] else 'qwen', pair


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if sha256(args.archive) != ARCHIVE_SHA256:
        raise InputError('Unexpected SHA-256 for official MASSIVE 1.1 archive')
    with tarfile.open(args.archive, 'r:gz') as archive:
        russian, english = (candidates(archive, locale) for locale in ('ru-RU', 'en-US'))
    rows = defaultdict(list)
    families, counts = {}, defaultdict(Counter)
    for split, kind, (id_, russian_text, english_text) in selected_pairs(russian, english):
        family = 'massive-' + id_
        families[family] = split
        for language, text in (('ru', russian_text), ('en', english_text)):
            row = {'id': f'{family}-{language}', 'family_id': family, 'language': language,
                   'source_id': 'massive-v1-1', 'fragments': [{'id': 'text', 'text': text}], 'labels': []}
            if kind == 'qwen':
                row['target'] = {'score': 0, 'categories': [], 'reason_codes': [], 'evidence_refs': []}
            rows[kind].append(row)
            counts[kind][split] += 1
    args.output.mkdir()
    for kind, values in rows.items():
        with (args.output / (kind + '.jsonl')).open('xb') as output:
            for row in values:
                output.write(encode(row) + b'\n')
    write_json(args.output / 'families.json', families)
    write_json(args.output / 'sources.json', {'massive-v1-1': {'origin': SOURCE,
               'license': 'CC BY 4.0; Copyright Amazon.com Inc. or its affiliates',
               'revision': '1.1 sha256:' + ARCHIVE_SHA256, 'approved': True}})
    write_json(args.output / 'intake.json', {'scope': 'BENIGN_CANDIDATES', 'counts': dict(counts),
               'archive_sha256': ARCHIVE_SHA256, 'independent_annotations': 0})
    print(dict(counts))


if __name__ == '__main__':
    main()
