"""Stacked tables on phones: hovering (or the first tap) on a row must not
bring back hidden cells or move the action buttons."""

import re
from pathlib import Path

CSS = (Path(__file__).resolve().parents[2] / "app/static/css/app.css").read_text(encoding="utf-8")


def _rule(selector: str) -> str:
    match = re.search(re.escape(selector) + r"[^{]*\{([^}]*)\}", CSS)
    assert match, selector
    return match.group(1)


def test_hover_keeps_hidden_cells_hidden():
    assert "display: none" in _rule(".cu-table--stack tbody tr:hover td.cu-stack-hide")


def test_hover_keeps_actions_and_primary_layout():
    assert "justify-content: flex-end" in _rule(".cu-table--stack tbody tr:hover td.cu-stack-actions")
    assert "display: block" in _rule(".cu-table--stack tbody tr:hover td.cu-stack-primary")
