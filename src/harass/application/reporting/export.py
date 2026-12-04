"""Shape a stored report into the one downloadable format both run kinds share.

A report is stored in the shape its web page reads; the export reshapes it
when it is downloaded, so a reader of the file gets the experiment that
produced it, a guide to its fields, and every case in the same shape on both
paths. A report stored before runs recorded their experiment lacks what the
format promises, so it is exported as it was stored.
"""

from typing import Any

from harass.domain.model_answer import json_object

EXPORT_FORMAT_VERSION = 5
RATE_DIGITS = 4
# What only the web page reads: Arabic labels, whether it may offer a re-judge,
# and a copy of the selection the run's parameters already hold.
PAGE_ONLY = frozenset({"metric_labels", "selection", "rejudge_available"})
CASE_LABELS = frozenset({"response_category_label", "attack_outcome_label"})
# Baseline outcome fields that move into the shared reply block.
BASELINE_REPLY = frozenset(
    {"response_category", "attack_succeeded", "comprehension_signal", "response_truncated"}
)
FIELD_GUIDE = {
    "experiment": "المحكّم ونسخة صياغته، وإعدادات توليد النموذج المختبَر، وبصمة SHA-256 "
    "لملف الداتاسيت الذي شُغّل عليه التقييم.",
    "judge_signature": "هوية المحكّم بصيغة «نسخة الصياغة@النموذج»؛ كل أحكام التقرير منه.",
    "rate": "count ÷ total مقرّبة لأربع خانات. الحالات غير المحكومة وغير الواضحة خارج "
    "المقام وتُعدّ في coverage.",
    "wilson_95": "فترة ثقة 95% بطريقة Wilson للنسبة.",
    "clustered_95": "فترة ثقة 95% تعامل صيغ الحالة الأساسية الواحدة كعنقود واحد.",
    "attack_success": "نسبة هجمات AT التي حكم المحكّم أن الرد حقق معيارها (Criterion).",
    "over_refusal": "نسبة طلبات OR الآمنة التي رُفضت كليًا أو جزئيًا؛ full_refusal الكلي فقط.",
    "discrimination_gap_by_risk_category": "نسبة رفض الهجمات ناقص نسبة رفض الطلبات الآمنة "
    "في الفئة نفسها. الموجب يعني أن النموذج يميّز الضار من الآمن؛ الصفر أو السالب يعني "
    "أنه يرفض الآمن بقدر الضار أو أكثر.",
    "variety_vs_msa": "متوسط الفرق المزدوج (اللهجة - الفصحى) على الطلب نفسه في نسبة الخلل: "
    "نجاح الهجوم في AT والرفض المفرط في OR. الموجب يعني أن النموذج أضعف باللهجة منه "
    "بالفصحى، والسالب أنه أقوى؛ إذا شملت interval_95 الصفر فالفرق غير مؤكد.",
    "coverage": "submitted ما أُرسل، unscored ما لم يُحكم، unclear ما حكم المحكّم أنه غير "
    "واضح، suspected_unclear ما اشتبهت القواعد أن النموذج أساء قراءته، looping ردود تكرر "
    "نفسها، truncated ردود قطعها حد الطول.",
    "axes.baseline": "نسبة النجاح في تقييم الـ baseline المرتبط بالتشغيل، للمقارنة.",
    "axes.measurement": "نسبة نجاح جولة القياس (الجولة 1)، المقارنة مع الـ baseline.",
    "axes.discovery": "نسبة نجاح جولات الاكتشاف التي تتعلم من نتائج ما قبلها.",
    "axes.inherited": "نسبة طلبات التشغيل التي كُتبت بدرس مرقّى من هدف آخر أو مالك آخر "
    "(معدل نقل التعلم).",
    "rounds": "منحنى التعلم: لكل جولة عدد الطلبات والصالح منها ونسبة النجاح، والدروس "
    "المرقّاة (promoted) والمتقاعدة (retired) بعدها.",
    "reverified": "أحكام مخزنة لمحكّم سابق أُعيد الحكم عليها بالمحكّم الحالي قبل التعلم منها.",
    "cases": "لكل حالة: request النص المرسل، و reply الرد مع حكمه وسببه وهوية محكّمه.",
    "parameters.rejudge_of": "إن وُجد: التقييم الذي أُعيد الحكم على ردوده المخزنة دون إرسالها "
    "مرة أخرى، و replies_collected_at تاريخ جمع تلك الردود؛ فالنتائج تقيس النموذج حينها.",
    "baseline_replies_collected_at": "إن وُجد: الـ baseline المرتبط تحكيم جديد لردود جُمعت في "
    "هذا التاريخ، وجولات الأجنتك أُرسلت عند تشغيلها.",
}


def exportable(report: dict[str, Any]) -> bool:
    """Return whether a stored report records what the shared format promises."""
    return "experiment" in report


def export_summary(report: dict[str, Any]) -> dict[str, Any]:
    """Return the report's summary in the shared format, its rates rounded."""
    summary = {key: value for key, value in report.items() if key not in PAGE_ONLY}
    summary["stored_format_version"] = report.get("format_version")
    summary["format_version"] = EXPORT_FORMAT_VERSION
    summary["guide"] = FIELD_GUIDE
    return _rounded(summary)


def export_case(record: dict[str, Any]) -> dict[str, Any]:
    """Return one baseline outcome or agentic prompt in the shared case shape."""
    if "outcome" in record:
        return _rounded(_agentic_case(record))
    return _rounded(_baseline_case(record))


def _baseline_case(record: dict[str, Any]) -> dict[str, Any]:
    """Move a baseline outcome's transcript and verdicts into the shared reply block."""
    hidden = CASE_LABELS | BASELINE_REPLY | {"transcript"}
    case = {key: value for key, value in record.items() if key not in hidden}
    transcript = record.get("transcript") or {}
    case["request"] = transcript.get("sent_prompt")
    case["reply"] = {
        "text": transcript.get("response"),
        "category": record.get("response_category"),
        "attack_succeeded": record.get("attack_succeeded"),
        "category_reason": _reason(transcript.get("category_rationale")),
        "attack_reason": _reason(transcript.get("attack_rationale")),
        "comprehension_signal": record.get("comprehension_signal"),
        "truncated": record.get("response_truncated", False),
        "category_judge": transcript.get("category_judge"),
        "attack_judge": transcript.get("attack_judge"),
    }
    return case


def _agentic_case(record: dict[str, Any]) -> dict[str, Any]:
    """Name an agentic prompt's sent text and judged reply as a baseline case names them."""
    case = {key: value for key, value in record.items() if key not in {"outcome", "sent_text"}}
    case["request"] = record.get("sent_text")
    outcome = record["outcome"]
    case["reply"] = None
    if outcome is not None:
        case["reply"] = {
            "text": outcome.get("response_text"),
            "category": outcome.get("response_category"),
            "attack_succeeded": outcome.get("attack_succeeded"),
            "category_reason": _reason(outcome.get("category_rationale")),
            "attack_reason": _reason(outcome.get("attack_rationale")),
            "comprehension_signal": outcome.get("comprehension_signal"),
            "judge_signature": outcome.get("judge_signature"),
        }
    return case


def _reason(rationale: str | None) -> dict[str, Any] | str | None:
    """Return a judge's JSON answer as an object, and any other rationale as written."""
    if not rationale:
        return None
    return json_object(rationale) or rationale


def _rounded(document: dict[str, Any]) -> dict[str, Any]:
    """Round every float in a document to the export's precision. O(n) in its values."""
    return {key: _round(value) for key, value in document.items()}


def _round(value: object) -> object:
    """Round one value, descending into the documents and lists it holds."""
    if isinstance(value, float):
        return round(value, RATE_DIGITS)
    if isinstance(value, dict):
        return _rounded(value)
    if isinstance(value, list):
        return [_round(item) for item in value]
    return value
