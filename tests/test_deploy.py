"""Tests of deploy.py: the items of the repository it leaves alone."""

from __future__ import annotations

from pathlib import Path

from deploy import SourceItem, by_hand, fabric_apps, unsupported


def item(item_type: str, name: str) -> SourceItem:
    return SourceItem(item_type, name, None, Path(f"{name}.{item_type}"))


ITEMS = [
    item("SemanticModel", "Sales"),
    item("AppBackend", "order-risk"),
    item("Dashboard", "Board"),
]


def test_a_fabric_app_written_by_git_is_not_made_by_hand() -> None:
    assert [i.name for i in by_hand(ITEMS)] == ["Board"]
    assert [i.name for i in fabric_apps(ITEMS)] == ["order-risk"]


def test_a_fabric_app_missing_from_the_target_does_not_stop_the_run() -> None:
    problems = unsupported(
        ITEMS, translated=True, target={}, environment="prod"
    )
    assert not any("AppBackend" in problem for problem in problems)
    assert any("Dashboard" in problem for problem in problems)
