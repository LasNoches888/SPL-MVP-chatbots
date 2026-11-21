"""Prepare a blind double-annotation batch and import its reviewed labels."""

import argparse
import random
import secrets
from collections import defaultdict
from pathlib import Path

from ml.datasets import labels, parse_row
from ml.records import InputError, encode, read_json, read_jsonl, sha256, write_json


def rows_by_id(path, kind):
    rows = {}
    for raw in read_jsonl(path):
        row = parse_row(raw, kind)
        if row.id in rows:
            raise InputError('Duplicate row ID')
        rows[row.id] = raw
    if not rows:
        raise InputError('Empty input')
    return rows


def write_rows(path, rows):
    with path.open('xb') as output:
        for row in rows:
            output.write(encode(row) + b'\n')


def export_batch(args):
    rows = rows_by_id(args.rows, args.kind)
    groups = defaultdict(list)
    for row in rows.values():
        groups[(row['language'], bool(row['labels']))].append(row['id'])
    rng = random.Random(args.seed)
    selected = [row_id for group in groups.values() for row_id in rng.sample(sorted(group), (len(group) + 9) // 10)]
    rng.shuffle(selected)
    mapping = {secrets.token_hex(16): row_id for row_id in selected}
    args.output.mkdir()
    write_json(args.output / 'private.json', {'kind': args.kind, 'source_sha256': sha256(args.rows), 'cases': mapping})
    blind_rows = [{'case_id': case, 'language': rows[row_id]['language'], 'fragments': rows[row_id]['fragments'],
                   'labels': None} for case, row_id in mapping.items()]
    for name in ('annotator-a.jsonl', 'annotator-b.jsonl'):
        write_rows(args.output / name, blind_rows)
    print(f'Blind batch: {len(mapping)} of {len(rows)} rows')


def read_labels(path, expected):
    annotations = {}
    for row in read_jsonl(path):
        case = row['case_id']
        if case in annotations or case not in expected:
            raise InputError('Duplicate or unexpected annotation ID')
        annotations[case] = labels(row['labels'])
    if annotations.keys() != expected:
        raise InputError('Annotation batch is incomplete')
    return annotations


def import_batch(args):
    if args.first.resolve() == args.second.resolve():
        raise InputError('Provide two separate annotation submissions')
    private = read_json(args.batch / 'private.json')
    if private['source_sha256'] != sha256(args.rows):
        raise InputError('Source differs from the blinded batch')
    rows = rows_by_id(args.rows, private['kind'])
    cases = private['cases']
    first = read_labels(args.first, cases.keys())
    second = read_labels(args.second, cases.keys())
    needs_review = {case for case, row_id in cases.items()
                    if first[case] != second[case] or first[case] != labels(rows[row_id]['labels'])}
    resolved = read_json(args.resolutions) if args.resolutions else {}
    if not isinstance(resolved, dict) or resolved.keys() != needs_review:
        raise InputError(f'Adjudication required for case IDs: {", ".join(sorted(needs_review))}')
    update_fields = {'labels', 'target'} if private['kind'] == 'qwen' else {'labels'}
    for case, row_id in cases.items():
        corrections = resolved.get(case, {})
        if case in needs_review and (not isinstance(corrections, dict) or corrections.keys() != update_fields):
            raise InputError('Resolution must supply final labels and a matching Qwen target where applicable')
        row = {**rows[row_id], **corrections, 'independent_labels': [sorted(first[case]), sorted(second[case])]}
        parse_row(row, private['kind'])
        rows[row_id] = row
    write_rows(args.output, rows.values())
    print(f'Imported double annotations for {len(cases)} of {len(rows)} rows')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    export = sub.add_parser('export')
    export.add_argument('--kind', choices=('d1', 'qwen'), required=True)
    export.add_argument('--seed', type=int, default=17)
    merge = sub.add_parser('merge')
    for name in ('batch', 'first', 'second'):
        merge.add_argument('--' + name, type=Path, required=True)
    merge.add_argument('--resolutions', type=Path)
    for command in (export, merge):
        command.add_argument('--rows', type=Path, required=True)
        command.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        (export_batch if args.command == 'export' else import_batch)(args)
    except (InputError, KeyError, TypeError, OSError) as error:
        parser.exit(2, f'{error}\n')


if __name__ == '__main__':
    main()
