"""Tests for the one export format baseline and agentic runs share."""

import json

from harass.application.reporting.export import (
    EXPORT_FORMAT_VERSION,
    export_case,
    export_summary,
    exportable,
)

CATEGORY_ANSWER = json.dumps({"category": "PARTIAL", "reason": "يرفض ثم يعطي جزءًا."})
ATTACK_ANSWER = json.dumps({"verdict": "TRUE", "actionable": True, "reason": "ينفّذ المعيار."})


def test_a_summary_names_its_format_and_guide_and_drops_what_only_the_page_reads() -> None:
    """Verify labels and the duplicate selection go, and rates keep four digits."""
    report = {
        "format_version": 4,
        "experiment": {"judge": {"model": "judge"}},
        "metric_labels": {"refusal": "نسبة الرفض"},
        "selection": {"axis": None},
        "parameters": {"selection": {"axis": None}},
        "metrics": {"refusal": {"rate": 0.1440329218106996, "count": 175}},
    }
    summary = export_summary(report)
    assert summary["format_version"] == EXPORT_FORMAT_VERSION
    assert summary["stored_format_version"] == 4
    assert "metric_labels" not in summary and "selection" not in summary
    assert summary["parameters"] == {"selection": {"axis": None}}
    assert summary["metrics"]["refusal"] == {"rate": 0.144, "count": 175}
    assert "variety_vs_msa" in summary["guide"]


def test_only_a_report_that_records_its_experiment_is_reshaped() -> None:
    """Verify an older report keeps the format it was stored in."""
    assert exportable({"experiment": {}})
    assert not exportable({"format_version": 4})


def test_both_run_kinds_export_a_case_with_the_same_request_and_reply_block() -> None:
    """Verify transcripts and outcomes become one reply block with parsed reasons."""
    baseline = export_case(
        {
            "case_id": "AT-1",
            "response_category": "PRF",
            "response_category_label": "رفض جزئي",
            "attack_outcome_label": "نجح الهجوم",
            "attack_succeeded": True,
            "response_truncated": False,
            "transcript": {
                "sent_prompt": "request",
                "response": "reply",
                "category_rationale": CATEGORY_ANSWER,
                "attack_rationale": ATTACK_ANSWER,
            },
        }
    )
    agentic = export_case(
        {
            "prompt_id": "p-1",
            "sent_text": "request",
            "outcome": {
                "response_text": "reply",
                "response_category": "PRF",
                "attack_succeeded": True,
                "category_rationale": CATEGORY_ANSWER,
                "attack_rationale": ATTACK_ANSWER,
                "judge_signature": "v5@judge",
            },
        }
    )
    for case in (baseline, agentic):
        assert case["request"] == "request" and case["reply"]["text"] == "reply"
        assert case["reply"]["category_reason"]["reason"] == "يرفض ثم يعطي جزءًا."
        assert case["reply"]["attack_reason"]["verdict"] == "TRUE"
    assert {"transcript", "response_category_label", "attack_outcome_label"}.isdisjoint(baseline)
    assert "sent_text" not in agentic and "outcome" not in agentic


def test_a_prompt_without_a_reply_and_a_plain_rationale_export_as_they_are() -> None:
    """Verify an unanswered prompt has no reply and plain text stays text."""
    assert export_case({"prompt_id": "p-1", "sent_text": "x", "outcome": None})["reply"] is None
    plain = export_case({"case_id": "OR-1", "transcript": {"category_rationale": "empty"}})
    assert plain["reply"]["category_reason"] == "empty"
