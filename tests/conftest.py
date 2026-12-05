import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NAME = "test_" + ROOT.name.replace("-", "_")
spec = importlib.util.spec_from_file_location(
    NAME, ROOT / "plugin.py", submodule_search_locations=[str(ROOT)]
)
module = importlib.util.module_from_spec(spec)
sys.modules[NAME] = module
spec.loader.exec_module(module)


@pytest.fixture
def plugin_class():
    return module.Plugin


@pytest.fixture(
    params=[
        "{payload}",
        "```json\n{payload}\n```",
        "```\n{payload}\n```",
        "```json{payload}```",
        "```{payload}```",
        " \n```JSON\r\n{payload}\r\n``` \t",
        "```python\n{payload}\n```",
        "```jsonc {payload} ```",
    ],
    ids=["plain", "json", "unlabelled", "inline-json", "inline-unlabelled", "crlf", "python", "jsonc"],
)
def json_wrap(request):
    return lambda payload: request.param.replace("{payload}", payload)
