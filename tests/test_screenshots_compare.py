"""scripts/screenshots.py --compare: style diff + PNG byte comparison between two
capture directories, exit 1 on any difference (the a39 "no visible change"
gate). Runs in the standard suite: the compare path needs no browser."""
from __future__ import annotations

import importlib.util
import json
import struct
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("screenshots", REPO / "scripts" / "screenshots.py")
shots = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = shots     # dataclasses resolve annotations via sys.modules
_spec.loader.exec_module(shots)


def _png(width: int, height: int, marker: bytes = b"") -> bytes:
    ihdr = struct.pack(">II", width, height) + b"\x08\x06\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\0" * 4 + marker


def _dump(elements: list[tuple[str, str, dict]]) -> dict:
    styles, out = [], []
    for path, cls, style in elements:
        if style not in styles:
            styles.append(style)
        out.append({"path": path, "cls": cls, "box": [0, 0, 10, 10],
                    "style": styles.index(style)})
    return {"styles": styles, "elements": out}


def _write(root: Path, shots_: dict[str, tuple[bytes, dict | None]]) -> Path:
    (root / "png").mkdir(parents=True)
    (root / "styles").mkdir()
    records = []
    for shot_id, (png, dump) in shots_.items():
        (root / "png" / f"{shot_id}.png").write_bytes(png)
        rec = {"id": shot_id, "png": f"png/{shot_id}.png", "sha256": shot_id}
        if dump is not None:
            (root / "styles" / f"{shot_id}.json").write_text(json.dumps(dump))
            rec["styles"] = f"styles/{shot_id}.json"
        records.append(rec)
    (root / "manifest.json").write_text(json.dumps({"shots": records}))
    return root


BASE = _dump([("body", "", {"color": "rgb(0, 0, 0)"}),
              ("body>main", "wrap", {"color": "rgb(0, 0, 0)"})])


def test_identical_runs_compare_clean(tmp_path, capsys):
    a = _write(tmp_path / "a", {"pulse__390__light": (_png(390, 900), BASE)})
    b = _write(tmp_path / "b", {"pulse__390__light": (_png(390, 900), BASE)})
    assert shots.main(["--compare", str(a), str(b)]) == 0
    assert "1/1 shots identical" in capsys.readouterr().out


def test_png_bytes_differ(tmp_path, capsys):
    a = _write(tmp_path / "a", {"pulse__390__light": (_png(390, 900), BASE)})
    b = _write(tmp_path / "b", {"pulse__390__light": (_png(390, 912, b"x"), BASE)})
    assert shots.main(["--compare", str(a), str(b)]) == 1
    out = capsys.readouterr().out
    assert "DIFF pulse__390__light" in out and "[390, 900] → [390, 912]" in out


def test_changed_property_added_and_removed_elements(tmp_path, capsys):
    changed = _dump([("body", "", {"color": "rgb(0, 0, 0)"}),
                     ("body>main", "wrap", {"color": "rgb(9, 9, 9)"}),
                     ("body>footer", "", {"color": "rgb(0, 0, 0)"})])
    a = _write(tmp_path / "a", {"s": (_png(1, 1), BASE)})
    b = _write(tmp_path / "b", {"s": (_png(1, 1), changed)})
    report = tmp_path / "diff.json"
    assert shots.main(["--compare", str(a), str(b), "--report", str(report)]) == 1
    out = capsys.readouterr().out
    assert "~ body>main color: rgb(0, 0, 0) → rgb(9, 9, 9)" in out
    assert "+ body>footer" in out
    assert json.loads(report.read_text())["s"]["styles"]


def test_renamed_class_is_a_difference(tmp_path, capsys):
    renamed = _dump([("body", "", {"color": "rgb(0, 0, 0)"}),
                     ("body>main", "shell", {"color": "rgb(0, 0, 0)"})])
    a = _write(tmp_path / "a", {"s": (_png(1, 1), BASE)})
    b = _write(tmp_path / "b", {"s": (_png(1, 1), renamed)})
    assert shots.main(["--compare", str(a), str(b)]) == 1
    assert "~ body>main class: wrap → shell" in capsys.readouterr().out


def test_missing_shot_and_one_sided_styles(tmp_path, capsys):
    a = _write(tmp_path / "a", {"s": (_png(1, 1), BASE), "t": (_png(1, 1), BASE)})
    b = _write(tmp_path / "b", {"s": (_png(1, 1), None)})
    assert shots.main(["--compare", str(a), str(b)]) == 1
    out = capsys.readouterr().out
    assert "missing in B" in out and "style dump only on one side" in out


def test_unknown_page_is_rejected_before_anything_starts(capsys):
    with pytest.raises(SystemExit) as exc:
        shots.main(["--out", "/nonexistent", "--pages", "pulse,nope"])
    assert exc.value.code == 2
    assert "unknown page(s): nope" in capsys.readouterr().err


def test_page_order_keeps_token_consuming_share_last():
    names = [p.name for p in shots.PAGES]
    assert names[-1] == "share"
    assert {"pulse", "entities", "entity", "projekte", "projekt", "graph", "login"} <= set(names)
    assert not next(p for p in shots.PAGES if p.name == "login").authed
