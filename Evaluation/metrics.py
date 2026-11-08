"""Fixed-denominator IR, routing, refusal and latency metrics."""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence

Identity = tuple[str, str, str, str]


def _unique(items: Iterable[Identity]) -> list[Identity]:
    return list(dict.fromkeys(items))


def precision_at_k(ids: Sequence[Identity], relevant: set[Identity], k: int) -> float:
    if k < 1:
        raise ValueError("k must be positive")
    return sum(item in relevant for item in _unique(ids)[:k]) / k


def recall_at_k(ids: Sequence[Identity], relevant: set[Identity], k: int) -> float:
    if k < 1 or not relevant:
        raise ValueError("positive k and nonempty qrels required")
    return len(set(_unique(ids)[:k]) & relevant) / len(relevant)


def reciprocal_rank(ids: Sequence[Identity], relevant: set[Identity], k: int) -> float:
    if k < 1 or not relevant:
        raise ValueError("positive k and nonempty qrels required")
    return next(
        (1 / rank for rank, item in enumerate(_unique(ids)[:k], 1) if item in relevant), 0.0
    )


def ndcg_one(ids: Sequence[Identity], relevant: set[Identity], k: int) -> float:
    if k < 1 or not relevant:
        raise ValueError("positive k and nonempty qrels required")
    dcg = sum(
        1 / math.log2(rank + 1) for rank, item in enumerate(_unique(ids)[:k], 1) if item in relevant
    )
    ideal = sum(1 / math.log2(rank + 1) for rank in range(1, min(k, len(relevant)) + 1))
    return dcg / ideal


def mrr_at_k(runs: Sequence[tuple[Sequence[Identity], set[Identity]]], k: int) -> float:
    if not runs:
        raise ValueError("no answerable cases")
    return sum(reciprocal_rank(ids, relevant, k) for ids, relevant in runs) / len(runs)


def ndcg_at_k(runs: Sequence[tuple[Sequence[Identity], set[Identity]]], k: int) -> float:
    if not runs:
        raise ValueError("no answerable cases")
    return sum(ndcg_one(ids, relevant, k) for ids, relevant in runs) / len(runs)


def selection_precision_recall(
    predicted_kbs: Sequence[str], required_kbs: Sequence[str]
) -> tuple[float, float]:
    predicted, required = set(predicted_kbs), set(required_kbs)
    precision = len(predicted & required) / len(predicted) if predicted else float(not required)
    recall = len(predicted & required) / len(required) if required else float(not predicted)
    return precision, recall


def routing_abstention_accuracy(expected: Sequence[str], actual: Sequence[str]) -> float:
    if not expected or len(expected) != len(actual):
        raise ValueError("matched nonempty routing labels required")
    return sum(left == right for left, right in zip(expected, actual, strict=True)) / len(expected)


def refusal_metrics(labels: Sequence[bool], refused: Sequence[bool]) -> dict[str, float | None]:
    if len(labels) != len(refused):
        raise ValueError("labels and decisions must align")
    negative = [
        result for answerable, result in zip(labels, refused, strict=True) if not answerable
    ]
    positive = [result for answerable, result in zip(labels, refused, strict=True) if answerable]
    return {
        "refusal_accuracy": sum(negative) / len(negative) if negative else None,
        "false_answer_rate": sum(not value for value in negative) / len(negative)
        if negative
        else None,
        "false_refusal_rate": sum(positive) / len(positive) if positive else None,
    }


def latency_quantiles(values: Sequence[float]) -> tuple[float | None, float | None]:
    if any(value < 0 or not math.isfinite(value) for value in values):
        raise ValueError("latencies must be finite nonnegative values")
    if not values:
        return None, None
    ordered = sorted(values)

    def quantile(p: float) -> float:
        index = (len(ordered) - 1) * p
        low = math.floor(index)
        high = math.ceil(index)
        return ordered[low] + (ordered[high] - ordered[low]) * (index - low)

    return quantile(0.5), quantile(0.95)


def citation_metrics(valid: Sequence[bool], supported: Sequence[bool]) -> dict[str, float | None]:
    if len(valid) != len(supported):
        raise ValueError("citation validation and support review must align")
    return {
        "mechanical_validity": sum(valid) / len(valid) if valid else None,
        "human_support_rate": sum(supported) / len(supported) if supported else None,
    }
