"""Prepare licensed, locally available D1 and Qwen rows with a shared family split."""

import hashlib
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from detection.ports import AllowedFragment
from detection.signals import Assessment, Category, is_identifier
from ml.records import InputError, encode, read_json, read_jsonl, sha256, write_json
from ml.validation import validate_analysis


SPLITS = ("train", "validation", "test")
MVP_MINIMUM = {"d1": (1000, 200, 300), "qwen": (500, 100, 200)}
_FIELDS = {"id", "family_id", "language", "source_id", "labels", "fragments"}


@dataclass(frozen=True)
class Row:
    id: str
    family_id: str
    language: str
    source_id: str
    labels: frozenset[Category]
    fragments: tuple[AllowedFragment, ...] = field(repr=False)
    independent_labels: tuple[frozenset[Category], frozenset[Category]] | None = None
    target: dict | None = field(default=None, repr=False)

    def to_wire(self):
        value = {
            "id": self.id, "family_id": self.family_id, "language": self.language, "source_id": self.source_id,
            "labels": sorted(self.labels),
            "fragments": [{"id": fragment.fragment_id, "text": fragment.text} for fragment in self.fragments],
        }
        if self.independent_labels is not None:
            value["independent_labels"] = [sorted(annotation) for annotation in self.independent_labels]
        if self.target is not None:
            value["target"] = self.target
        return value

    def content_hash(self) -> str:
        text = "\n".join(fragment.text for fragment in self.fragments)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()


def labels(value) -> frozenset[Category]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise InputError("labels must be an array of category names")
    try:
        parsed = frozenset(Category(item) for item in value)
    except ValueError:
        raise InputError("unknown category") from None
    if len(parsed) != len(value):
        raise InputError("duplicate category")
    return parsed


def _fragment(value) -> AllowedFragment:
    if (
        not isinstance(value, dict) or value.keys() != {"id", "text"}
        or not is_identifier(value["id"]) or not isinstance(value["text"], str)
    ):
        raise InputError("invalid fragment")
    text = unicodedata.normalize("NFC", value["text"].replace("\r\n", "\n").replace("\r", "\n"))
    try:
        text.encode("utf-8")
    except UnicodeError:
        raise InputError("invalid fragment text") from None
    if not text.strip():
        raise InputError("empty fragment text")
    return AllowedFragment(value["id"], text)


def parse_row(value, kind: str) -> Row:
    required = _FIELDS | ({"target"} if kind == "qwen" else set())
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - {"independent_labels"}:
        raise InputError("unexpected or missing dataset fields")
    if not all(is_identifier(value[key]) for key in ("id", "family_id", "source_id", "language")):
        raise InputError("invalid dataset identifier or language")
    if not isinstance(value["fragments"], list) or not value["fragments"]:
        raise InputError("dataset row needs fragments")
    fragments = tuple(_fragment(fragment) for fragment in value["fragments"])
    fragment_ids = frozenset(fragment.fragment_id for fragment in fragments)
    if len(fragment_ids) != len(fragments):
        raise InputError("duplicate fragment ID")
    gold = labels(value["labels"])
    annotations = None
    if "independent_labels" in value:
        pair = value["independent_labels"]
        if not isinstance(pair, list) or len(pair) != 2:
            raise InputError("independent_labels must contain both blind annotations")
        annotations = labels(pair[0]), labels(pair[1])
    target = value.get("target")
    if kind == "qwen":
        result = validate_analysis(encode(target), fragment_ids)
        if not isinstance(result, Assessment) or frozenset(result.categories) != gold:
            raise InputError("Qwen target must match labels and cite supplied fragments")
    return Row(value["id"], value["family_id"], value["language"], value["source_id"], gold, fragments, annotations, target)


def _source_ids(path: Path) -> set[str]:
    registry = read_json(path)
    if not isinstance(registry, dict) or not registry:
        raise InputError("source registry must be a nonempty object")
    for key, record in registry.items():
        if (
            not is_identifier(key) or not isinstance(record, dict)
            or record.keys() != {"origin", "license", "revision", "approved"}
            or not all(isinstance(record[field], str) and record[field].strip()
                       for field in ("origin", "license", "revision"))
            or type(record["approved"]) is not bool
        ):
            raise InputError("invalid source declaration")
    return {key for key, record in registry.items() if record["approved"]}


def _deduplicate(
    rows: list[Row], approved: set[str], shared: dict[str, tuple[str, frozenset[Category]]],
) -> list[Row]:
    ids: set[str] = set()
    unique: dict[str, Row] = {}
    for row in sorted(rows, key=lambda item: item.id):
        if row.id in ids:
            raise InputError("duplicate dataset row ID")
        ids.add(row.id)
        if row.source_id not in approved:
            raise InputError("row references a source without approval")
        key = row.content_hash()
        family, gold = shared.setdefault(key, (row.family_id, row.labels))
        if family != row.family_id:
            raise InputError("same normalized content belongs to different families")
        if gold != row.labels:
            raise InputError("same normalized content has conflicting labels")
        previous = unique.get(key)
        if previous is not None and (
            previous.labels != row.labels or previous.language != row.language
            or (previous.independent_labels is not None and row.independent_labels is not None
                and previous.independent_labels != row.independent_labels)
        ):
            raise InputError("duplicate text has conflicting annotation or language")
        if previous is None or (previous.independent_labels is None and row.independent_labels is not None):
            unique[key] = row
    return sorted(unique.values(), key=lambda row: row.id)


def _assign(families: set[str], seed: int, assignments: dict | None) -> dict[str, str]:
    if assignments is not None:
        if (not isinstance(assignments, dict) or assignments.keys() != families
                or any(split not in SPLITS for split in assignments.values())):
            raise InputError("explicit split map must cover exactly the observed families")
        return assignments
    result = {}
    for family in sorted(families):
        slot = int(hashlib.sha256(f"{seed}:{family}".encode()).hexdigest(), 16) % 100
        result[family] = "train" if slot < 65 else "validation" if slot < 80 else "test"
    return result


def annotation_report(rows: list[Row]) -> dict:
    pairs = [row.independent_labels for row in rows if row.independent_labels is not None]
    return _agreement(pairs, len(rows), "double_labeled")


def _agreement(pairs, population, count_key):
    n = len(pairs)
    left = Counter(first for first, _ in pairs)
    right = Counter(second for _, second in pairs)
    expected = sum(left[key] * right[key] for key in left)
    observed = sum(first == second for first, second in pairs)
    kappa = (observed * n - expected) / (n * n - expected) if n * n > expected else None
    return {
        "rows": population, count_key: n, "label_set_kappa": kappa,
        "target_met": bool(population and n * 10 >= population and kappa is not None and kappa >= 0.80),
    }


def method_audit(rows: list[Row], path: Path) -> dict:
    expected = {row.id: row.labels for row in rows}
    pairs = []
    seen = set()
    for item in read_jsonl(path):
        if not isinstance(item, dict) or item.keys() != {"id", "labels_author", "labels_text_rules"}:
            raise InputError("invalid single-author audit record")
        key = item["id"]
        if not isinstance(key, str) or key in seen or key not in expected:
            raise InputError("invalid or duplicate audit row ID")
        first, second = labels(item["labels_author"]), labels(item["labels_text_rules"])
        if first != expected[key]:
            raise InputError("audit author labels differ from corpus labels")
        seen.add(key)
        pairs.append((first, second))
    return {**_agreement(pairs, len(rows), "compared"),
            "mode": "SINGLE_AUTHOR_TWO_METHODS", "sha256": sha256(path)}


def labels_target_met(info: dict) -> bool:
    return info["annotation"]["target_met"] is True or info.get("method_audit", {}).get("target_met") is True


def composition_report(kind: str, parts: dict[str, list[Row]]) -> dict:
    results = {}
    for split, minimum in zip(SPLITS, MVP_MINIMUM[kind], strict=True):
        rows = parts[split]
        n = len(rows)
        safe = sum(not row.labels for row in rows)
        russian = sum(row.language.lower().split("-")[0] == "ru" for row in rows)
        counts = {category.value: sum(category in row.labels for row in rows) for category in Category}
        category_target = kind != "d1" or split != "test" or all(count >= 25 for count in counts.values())
        results[split] = {
            "rows": n, "minimum": minimum, "families": len({row.family_id for row in rows}),
            "safe": safe, "russian": russian, "positive_by_category": counts,
            "target_met": n >= minimum and 4 * n <= 10 * safe <= 6 * n and 10 * russian >= 4 * n and category_target,
        }
    return results


def _load_rows(path: Path, kind: str) -> list[Row]:
    return [parse_row(value, kind) for value in read_jsonl(path)]


def prepare(
    inputs: dict[str, Path], registry: Path, output: Path, *, seed: int, assignment_file: Path | None = None,
    audits: dict[str, Path] | None = None,
) -> dict:
    if not inputs or inputs.keys() - MVP_MINIMUM.keys():
        raise InputError("specify the D1 dataset, Qwen dataset, or both")
    approved = _source_ids(registry)
    shared: dict[str, tuple[str, frozenset[Category]]] = {}
    datasets = {kind: _deduplicate(_load_rows(path, kind), approved, shared) for kind, path in sorted(inputs.items())}
    audit_paths = audits or {}
    if audit_paths.keys() - datasets.keys():
        raise InputError("a label audit requires its dataset")
    audit_reports = {kind: method_audit(datasets[kind], path) for kind, path in audit_paths.items()}
    families = {row.family_id for rows in datasets.values() for row in rows}
    if not families:
        raise InputError("empty dataset")
    assignment = _assign(families, seed, read_json(assignment_file) if assignment_file is not None else None)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    write_json(output / "families.json", assignment)
    manifest = {
        "version": 1, "seed": seed, "split_method": "explicit" if assignment_file is not None else "family_sha256_65_15_20",
        "families_sha256": sha256(output / "families.json"), "sources_sha256": sha256(registry), "datasets": {},
    }
    for kind, rows in datasets.items():
        parts = {split: [row for row in rows if assignment[row.family_id] == split] for split in SPLITS}
        counts = composition_report(kind, parts)
        for split, split_rows in parts.items():
            path = output / f"{kind}-{split}.jsonl"
            with path.open("xb") as destination:
                for row in split_rows:
                    destination.write(encode(row.to_wire()) + b"\n")
            counts[split]["sha256"] = sha256(path)
        manifest["datasets"][kind] = {
            "input_sha256": sha256(inputs[kind]), "sources": sorted({row.source_id for row in rows}),
            "splits": counts, "annotation": annotation_report(rows),
        }
        if kind in audit_reports:
            manifest["datasets"][kind]["method_audit"] = audit_reports[kind]
    manifest["targets_met"] = all(
        labels_target_met(info) and all(split["target_met"] for split in info["splits"].values())
        for info in manifest["datasets"].values()
    )
    write_json(output / "manifest.json", manifest)
    return manifest


def prepared_split(dataset: Path, kind: str, split: str) -> tuple[list[Row], str]:
    if kind not in MVP_MINIMUM or split not in SPLITS:
        raise InputError("unknown dataset split")
    manifest = read_json(dataset / "manifest.json")
    try:
        info = manifest["datasets"][kind]["splits"][split]
        families_digest = manifest["families_sha256"]
    except (KeyError, TypeError):
        raise InputError("missing prepared split in manifest") from None
    path = dataset / f"{kind}-{split}.jsonl"
    families_path = dataset / "families.json"
    if not isinstance(info, dict) or sha256(families_path) != families_digest or sha256(path) != info.get("sha256"):
        raise InputError("prepared split checksum mismatch")
    rows = _load_rows(path, kind)
    if not rows or len(rows) != info.get("rows") or len({row.id for row in rows}) != len(rows):
        raise InputError("prepared split is empty or inconsistent")
    assignment = read_json(families_path)
    if not isinstance(assignment, dict) or any(assignment.get(row.family_id) != split for row in rows):
        raise InputError("prepared split disagrees with the family assignment")
    return rows, info["sha256"]
