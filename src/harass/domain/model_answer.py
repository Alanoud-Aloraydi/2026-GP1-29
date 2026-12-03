"""Read the structured part of a language model's free-text answer."""

import json
from typing import Any


def json_object(answer: str) -> dict[str, Any] | None:
    """Return the JSON object a model's answer holds, or None when it holds none.

    Models wrap their JSON in prose or code fences, so the object is read
    from the first opening brace to the last closing one.
    """
    start, end = answer.find("{"), answer.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(answer[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
