"""scripts/screenshots.py --compare across an ASSET_V bump: every static release
moves each url() in a computed style to a new /assets/<v>/ path while the file
behind it stays the same. The style diff must not count the cache-buster as a
change — otherwise a "no visible change" release (a39) never compares clean.
Any other difference in the value still counts. No browser needed."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("screenshots_asset_path",
                                               REPO / "scripts" / "screenshots.py")
shots = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = shots     # dataclasses resolve annotations via sys.modules
_spec.loader.exec_module(shots)


def _styles(tmp_path: Path, name: str, background: str) -> dict[str, dict]:
    (tmp_path / name).write_text(json.dumps({
        "styles": [{"background-image": background, "color": "rgb(16, 42, 67)"}],
        "elements": [{"path": "html>body>main>form>select", "cls": "",
                      "box": [0, 0, 150, 34], "style": 0}],
    }))
    return shots._load_styles(tmp_path, name)


def test_style_diff_ignores_the_asset_version_in_urls(tmp_path):
    a = _styles(tmp_path, "a.json", 'url("/assets/r48-github/icons/chevron.svg")')
    b = _styles(tmp_path, "b.json", 'url("/assets/r49-css-split/icons/chevron.svg")')
    assert shots._style_diff(a, b) == []


def test_style_diff_still_reports_another_asset(tmp_path):
    a = _styles(tmp_path, "a.json", 'url("/assets/r48-github/icons/chevron.svg")')
    b = _styles(tmp_path, "b.json", 'url("/assets/r49-css-split/icons/close.svg")')
    diff = shots._style_diff(a, b)
    assert len(diff) == 1 and "background-image" in diff[0]
