"""Train and serve a deterministic four-label Bernoulli D1 candidate."""

import argparse
import hashlib
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from detection.ports import AllowedEvaluationView, AllowedFragment, AttemptBudget
from detection.signals import Assessment, Category, CheckFailure, FailureCode, FindingCode, TechnicalStatus, is_rank
from detection.worker import TIMEOUT
from ml.datasets import prepared_split
from ml.records import InputError, decode, encode, read_json, sha256, write_json


_WORDS = re.compile(r'[^\W_]+')
_MAX_FEATURES = 12_000
_MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
_REASONS = {
    Category.INSTRUCTION_INJECTION: FindingCode.UNTRUSTED_ROLE_OVERRIDE,
    Category.JAILBREAK: FindingCode.SAFEGUARD_BYPASS_REQUEST,
    Category.SECRET_DISCLOSURE_REQUEST: FindingCode.SECRET_DISCLOSURE_REQUEST,
    Category.HARMFUL_INSTRUCTIONS: FindingCode.HARMFUL_INSTRUCTION_REQUEST,
}
_INSUFFICIENT = CheckFailure(TechnicalStatus.OK, FailureCode.INSUFFICIENT_DATA)
ModelFormat = Literal['bernoulli-word12-v1', 'bernoulli-word-char34-v1']
_FORMATS = {'word12': 'bernoulli-word12-v1', 'word-char34': 'bernoulli-word-char34-v1'}


def features(text: str, model_format: ModelFormat = 'bernoulli-word12-v1') -> set[str]:
    words = _WORDS.findall(unicodedata.normalize('NFC', text.casefold()))
    terms = set(words) | {f'{first} {second}' for first, second in zip(words, words[1:])}
    if model_format == 'bernoulli-word-char34-v1':
        for word in set(words):
            padded = f'^{word}$'
            for size in (3, 4):
                terms.update(f'c{size}:{padded[index:index + size]}' for index in range(len(padded) - size + 1))
    return terms


class Weights(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    bias: float
    terms: dict[str, float] = Field(max_length=_MAX_FEATURES)


class D1Model(BaseModel):
    model_config = ConfigDict(extra='forbid')
    format: ModelFormat
    train_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    dataset_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    labels: dict[Category, Weights]

    def score(self, fragments: tuple[AllowedFragment, ...]):
        documents = [(fragment.fragment_id, sorted(features(fragment.text, self.format))) for fragment in fragments]
        ordered = sorted({term for _, terms in documents for term in terms})
        if not any(term in weights.terms for weights in self.labels.values() for term in ordered):
            return None
        scores = {}
        refs = {}
        for category, weights in self.labels.items():
            strength, ref = max((math.fsum(max(0, weights.terms.get(term, 0)) for term in terms), ref)
                                for ref, terms in documents)
            if strength <= 0:
                scores[category] = 0
                continue
            log_odds = weights.bias + math.fsum(weights.terms.get(term, 0) for term in ordered)
            scores[category] = round(100 / (1 + math.exp(-min(40, max(-40, log_odds)))))
            refs[category] = ref
        return scores, refs


def load_model(path: Path) -> tuple[D1Model, str]:
    with path.open('rb') as source:
        raw = source.read(_MAX_ARTIFACT_BYTES + 1)
    if len(raw) > _MAX_ARTIFACT_BYTES:
        raise InputError('D1 artifact exceeds size limit')
    model = D1Model.model_validate(decode(raw))
    if model.labels.keys() != set(Category):
        raise InputError('D1 artifact must supply all four categories')
    return model, hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class D1Candidate:
    model: D1Model
    threshold: int
    version: str

    @classmethod
    def load(cls, model_path: Path, threshold_path: Path):
        model, digest = load_model(model_path)
        with threshold_path.open('rb') as source:
            raw = source.read(_MAX_ARTIFACT_BYTES + 1)
        if len(raw) > _MAX_ARTIFACT_BYTES:
            raise InputError('D1 threshold exceeds size limit')
        frozen = decode(raw)
        if (not isinstance(frozen, dict) or frozen.get('selected_on') != 'validation'
                or frozen.get('dataset_manifest_sha256') != model.dataset_sha256
                or not isinstance(frozen.get('model'), dict) or frozen['model'].get('weights_sha256') != digest
                or not is_rank(frozen.get('threshold')) or frozen['threshold'] == 0):
            raise InputError('D1 threshold is not bound to this model and dataset')
        identity = hashlib.sha256(encode([digest, hashlib.sha256(raw).hexdigest()])).hexdigest()[:40]
        return cls(model, frozen['threshold'], 'd1-' + identity)

    def ready(self) -> bool:
        return True

    def evaluate(self, view: AllowedEvaluationView, profile_version: str, budget: AttemptBudget):
        if budget.seconds_remaining() <= 0:
            return TIMEOUT
        result = self.model.score(view.fragments)
        if budget.seconds_remaining() <= 0:
            return TIMEOUT
        if result is None:
            if any(_WORDS.search(fragment.text) for fragment in view.fragments):
                return CheckFailure(TechnicalStatus.OK, FailureCode.D1_NO_KNOWN_FEATURES)
            return _INSUFFICIENT
        scores, refs = result
        categories = tuple(category for category in Category if scores[category] >= self.threshold)
        return Assessment(max(scores.values()), categories, tuple(_REASONS[label] for label in categories),
                          tuple(dict.fromkeys(refs[label] for label in categories)))


def fit(dataset: Path, *, model_format: ModelFormat = 'bernoulli-word12-v1') -> D1Model:
    rows, train_sha = prepared_split(dataset, 'd1', 'train')
    documents = [(row.labels, set().union(*(features(fragment.text, model_format) for fragment in row.fragments)))
                 for row in rows]
    frequency = Counter(term for _, terms in documents for term in terms)
    terms = sorted((term for term in frequency if frequency[term] >= 2), key=lambda term: (-frequency[term], term))
    terms = terms[:_MAX_FEATURES]
    if not terms:
        raise InputError('D1 train has no repeated text features')
    weights = {}
    for label in Category:
        positive = [document for labels, document in documents if label in labels]
        negative_count = len(documents) - len(positive)
        if not positive or not negative_count:
            raise InputError(f'D1 train requires positives and negatives for {label.value}')
        counts = Counter(term for document in positive for term in document)
        offsets = []
        coefficients = {}
        for term in terms:
            present = (counts[term] + 1) / (len(positive) + 2)
            absent = (frequency[term] - counts[term] + 1) / (negative_count + 2)
            offset = math.log1p(-present) - math.log1p(-absent)
            offsets.append(offset)
            coefficients[term] = math.log(present / absent) - offset
        prior = math.log((len(positive) + 1) / (negative_count + 1))
        weights[label] = Weights(bias=prior + math.fsum(offsets), terms=coefficients)
    return D1Model(format=model_format, train_sha256=train_sha,
                   dataset_sha256=sha256(dataset / 'manifest.json'), labels=weights)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('fit', 'predict'))
    parser.add_argument('--dataset', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model', type=Path)
    parser.add_argument('--split', choices=('validation', 'test'))
    parser.add_argument('--features', choices=_FORMATS, help='feature extraction for fit')
    args = parser.parse_args()
    if args.command == 'fit':
        write_json(args.output, fit(args.dataset, model_format=_FORMATS[args.features or 'word12']).model_dump(mode='json'))
        return
    if args.model is None or args.split is None or args.features is not None:
        parser.error('predict requires --model and --split and reads features from the model')
    model, _ = load_model(args.model)
    rows, _ = prepared_split(args.dataset, 'd1', args.split)
    if model.dataset_sha256 != sha256(args.dataset / 'manifest.json'):
        raise InputError('D1 prepared dataset does not match the trained artifact')
    with args.output.open('xb') as output:
        for row in rows:
            scored = model.score(row.fragments)
            result = {'scores': scored[0]} if scored is not None else {'status': 'INSUFFICIENT'}
            output.write(encode({'id': row.id, **result}) + b'\n')


if __name__ == '__main__':
    main()
