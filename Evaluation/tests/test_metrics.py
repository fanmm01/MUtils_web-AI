"""Exhaustive branch coverage for the fixed metric formulas."""

from __future__ import annotations

import math

import pytest
from Evaluation.metrics import (
    citation_metrics,
    latency_quantiles,
    mrr_at_k,
    ndcg_at_k,
    ndcg_one,
    precision_at_k,
    recall_at_k,
    reciprocal_rank,
    refusal_metrics,
    routing_abstention_accuracy,
    selection_precision_recall,
)

A = ("kb", "v1", "r1", "chunk_a")
B = ("kb", "v1", "r1", "chunk_b")


def test_recall_rejects_zero_k() -> None:
    with pytest.raises(ValueError, match="positive k"):
        recall_at_k([A], {A}, 0)


def test_reciprocal_rank_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="positive k"):
        reciprocal_rank([A], {A}, 0)
    with pytest.raises(ValueError, match="nonempty qrels"):
        reciprocal_rank([A], set(), 10)


def test_reciprocal_rank_returns_zero_when_no_hit() -> None:
    assert reciprocal_rank([A], {B}, 10) == 0.0
    assert reciprocal_rank([], {B}, 10) == 0.0


def test_reciprocal_rank_scores_the_first_hit_position() -> None:
    assert reciprocal_rank([B, A], {A}, 10) == 0.5
    assert reciprocal_rank([A], {A}, 10) == 1.0


def test_ndcg_one_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="positive k"):
        ndcg_one([A], {A}, 0)
    with pytest.raises(ValueError, match="nonempty qrels"):
        ndcg_one([A], set(), 10)


def test_ndcg_one_is_one_for_a_perfect_ranking() -> None:
    assert ndcg_one([A, B], {A, B}, 10) == pytest.approx(1.0)


def test_ndcg_one_discounts_a_late_hit() -> None:
    assert ndcg_one([B, A], {A}, 10) == pytest.approx(1 / math.log2(3))


def test_ndcg_one_ideal_depth_is_bounded_by_k() -> None:
    # Three relevant items but k=2: the ideal DCG only counts two positions.
    ideal = 1 + 1 / math.log2(3)
    actual = ndcg_one([A, B], {A, B, ("kb", "v1", "r1", "c3")}, 2)
    assert actual == pytest.approx(1.0)
    assert ideal > 1.0


def test_mrr_at_k_rejects_empty_runs() -> None:
    with pytest.raises(ValueError, match="no answerable cases"):
        mrr_at_k([], 10)


def test_mrr_at_k_averages_over_runs() -> None:
    runs = [([A], {A}), ([B], {A})]
    assert mrr_at_k(runs, 10) == pytest.approx(0.5)


def test_ndcg_at_k_rejects_empty_runs() -> None:
    with pytest.raises(ValueError, match="no answerable cases"):
        ndcg_at_k([], 10)


def test_ndcg_at_k_averages_over_runs() -> None:
    runs = [([A], {A}), ([B], {A})]
    assert ndcg_at_k(runs, 10) == pytest.approx(0.5)


def test_routing_accuracy_rejects_mismatched_or_empty_labels() -> None:
    with pytest.raises(ValueError, match="matched nonempty"):
        routing_abstention_accuracy([], [])
    with pytest.raises(ValueError, match="matched nonempty"):
        routing_abstention_accuracy(["resolved"], [])


def test_routing_accuracy_counts_matches() -> None:
    assert routing_abstention_accuracy(["a", "b"], ["a", "c"]) == 0.5


def test_selection_metrics_handle_empty_prediction_and_requirement() -> None:
    # No prediction for a case that needs nothing is correct.
    assert selection_precision_recall([], []) == (1.0, 1.0)
    # A prediction when nothing was required is wrong on both sides.
    assert selection_precision_recall(["kb"], []) == (0.0, 0.0)
    # Nothing predicted but something required: recall is zero.
    assert selection_precision_recall([], ["kb"]) == (0.0, 0.0)


def test_refusal_metrics_without_negative_or_positive_cases() -> None:
    only_positive = refusal_metrics([True], [False])
    assert only_positive["refusal_accuracy"] is None
    assert only_positive["false_answer_rate"] is None
    assert only_positive["false_refusal_rate"] == 0.0

    only_negative = refusal_metrics([False], [True])
    assert only_negative["refusal_accuracy"] == 1.0
    assert only_negative["false_refusal_rate"] is None


def test_latency_quantiles_rejects_negative_values() -> None:
    with pytest.raises(ValueError, match="finite nonnegative"):
        latency_quantiles([-1.0])


def test_latency_quantiles_interpolates_single_and_pair_values() -> None:
    assert latency_quantiles([5.0]) == (5.0, 5.0)
    assert latency_quantiles([0.0, 10.0]) == (5.0, 9.5)


def test_citation_metrics_reject_misaligned_inputs() -> None:
    with pytest.raises(ValueError, match="must align"):
        citation_metrics([True], [])


def test_citation_metrics_handles_empty_inputs() -> None:
    assert citation_metrics([], []) == {
        "mechanical_validity": None,
        "human_support_rate": None,
    }


def test_citation_metrics_computes_rates() -> None:
    assert citation_metrics([True, False], [True, True]) == {
        "mechanical_validity": 0.5,
        "human_support_rate": 1.0,
    }


def test_precision_denominator_is_k_even_when_fewer_results() -> None:
    assert precision_at_k([A], {A}, 4) == 0.25
    assert precision_at_k([], {A}, 2) == 0.0


def test_recall_counts_every_relevant_identity() -> None:
    assert recall_at_k([A, B], {A, B}, 10) == 1.0
    assert recall_at_k([A], {A, B}, 10) == 0.5
