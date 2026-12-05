"""Model JSON boundary helper, vendored for independent plugin installation."""

import re

_JSON_FENCE = re.compile(r"```(?:[A-Za-z][A-Za-z0-9_+.-]*)?\s*([\[{].*?)\s*```", re.S)


def strip_json_fence(raw: str) -> str:
    """Unwrap one complete outer fence around a JSON object or array."""
    text = str(raw or "").strip()
    fenced = _JSON_FENCE.fullmatch(text)
    return fenced.group(1).strip() if fenced else text
