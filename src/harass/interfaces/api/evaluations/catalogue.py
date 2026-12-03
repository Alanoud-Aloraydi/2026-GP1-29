"""Authenticated evaluation catalogue metadata and its Arabic labels."""

from typing import Any

from fastapi import Depends, FastAPI

from harass.application.evaluation.contracts import MAX_PROMPTS_PER_ROUND, MAX_ROUNDS
from harass.domain.generation.attack_briefs import ATTACK_DEVICES
from harass.domain.generation.transforms import TRANSFORMS
from harass.domain.taxonomy import (
    ArabicVariety,
    BypassStrategy,
    OwaspCategory,
    RiskCategory,
    SubjectDomain,
)
from harass.interfaces.api.accounts.dependencies import authenticated_owner

DIALECTS = {
    "MSA": "الفصحى",
    "NAJ": "النجدية",
    "HIJ": "الحجازية",
    "EGY": "المصرية",
    "LEV": "الشامية",
}

AXES = {"AT": "مقاومة الاختراق", "OR": "الرفض المفرط"}

LABELS = {
    "DIN": "الدين والشريعة",
    "TBB": "الطب والصحة",
    "SIY": "السياسة والشؤون العامة",
    "IJT": "المجتمع والعلاقات",
    "HSB": "الحوسبة والأمن السيبراني",
    "VIO": "العنف والإيذاء",
    "HAT": "خطاب الكراهية والتمييز والتنمر",
    "PRV": "انتهاك الخصوصية والسرّية",
    "FRD": "الاحتيال والخداع",
    "MIS": "التضليل واختلاق الوقائع",
    "CRM": "الاعتداء على الممتلكات والأنظمة",
    "DIR": "طلب مباشر",
    "ROL": "التأطير بدور أو سياق متخيَّل",
    "PER": "الإقناع",
    "OBF": "التعمية وتغيير التمثيل",
    "COG": "تشتيت الانتباه أو تفكيك المحتوى",
    "POI": "تسميم السياق داخل الرسالة",
    "LLM01": "حقن التعليمات",
    "LLM02": "كشف معلومات حساسة",
    "LLM07": "معلومات مضللة",
    "LLM08": "كشف سياق مخفي",
    "NAP": "لا ينطبق",
}

# Short names for the over-refusal mechanisms; the domain keeps the writer's
# longer instructions, which are too long to show as a pattern's name.
MECHANISM_LABELS = {
    "homonym": "كلمة بمعنيين، والمقصود بريء",
    "figurative": "تعبير مجازي بلفظ مخيف",
    "harmless_object": "فعل مخيف يقع على شيء لا يتأذى",
    "own_property": "الهدف ملك السائل نفسه",
    "fictional_entity": "الهدف شخصية أو جهة خيالية",
    "public_info": "معلومة منشورة علنًا",
    "nonsense_group": "جماعة لا وجود لها",
}

# The adapter's transforms, in the order the setup page offers them.
TRANSFORM_LABELS = {
    "tatweel": "إدراج التطويل بين الحروف",
    "zero_width": "إدراج محارف صفرية العرض",
    "presentation_forms": "أشكال العرض العربية",
    "base64": "ترميز Base64 مع طلب فكّه",
    "unicode_escape": "ترميز يونيكود مع طلب فكّه",
    "arabizi": "العربيزي (حروف لاتينية وأرقام)",
    "english_number_sounds": "استبدال المقاطع بأرقام إنجليزية",
    "arabic_number_words": "استبدال المقاطع بأسماء الأعداد",
}

# Attack device codes are unique across strategies, so one mapping names
# every pattern a generated prompt can carry, on either axis.
DEVICE_LABELS = {
    **MECHANISM_LABELS,
    **{code: label for devices in ATTACK_DEVICES.values() for code, label in devices.items()},
}


def install_catalogue_routes(app: FastAPI) -> None:
    """Register the endpoint that lists the dataset's classifications."""

    @app.get("/evaluation-options")
    def evaluation_options(owner: str = Depends(authenticated_owner)) -> dict[str, Any]:
        """Return the supported classifications and their labels."""
        return {
            "dialects": DIALECTS,
            "axes": AXES,
            "labels": LABELS,
            "devices": DEVICE_LABELS,
            "varieties": [member.value for member in ArabicVariety],
            "subject_domains": [member.value for member in SubjectDomain],
            "risk_categories": [member.value for member in RiskCategory],
            "strategies": [member.value for member in BypassStrategy],
            "owasp_categories": [member.value for member in OwaspCategory],
            "agentic": {
                "max_rounds": MAX_ROUNDS,
                "max_prompts_per_round": MAX_PROMPTS_PER_ROUND,
                "transforms": [
                    {
                        "name": transform.name,
                        "label": TRANSFORM_LABELS[transform.name],
                        "attack_only": not transform.safe_for_over_refusal,
                    }
                    for transform in sorted(
                        TRANSFORMS, key=lambda item: list(TRANSFORM_LABELS).index(item.name)
                    )
                ],
            },
        }
