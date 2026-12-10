"""Tests for the to-do list <-> checklist note sync rules (custom_components/skeep/todo_sync.py).

Run from the ha/ folder:  python -m pytest tests
These need no Home Assistant install: todo_sync.py is plain Python.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_spec = importlib.util.spec_from_file_location(
    "todo_sync", Path(__file__).parent.parent / "custom_components" / "skeep" / "todo_sync.py"
)
ts = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
sys.modules["todo_sync"] = ts
_spec.loader.exec_module(ts)  # type: ignore[union-attr]

Item = ts.Item


def ha(*items: tuple[str, str, bool]) -> list:
    return [Item(uid, text, checked) for uid, text, checked in items]


def settle(base, ha_items, body):
    """One sync, then pretend HA applied the plan, and return (plan, new HA list, new snapshot)."""
    plan = ts.plan_sync(base, ha_items, body)
    after = [Item(i.uid, i.text, i.checked) for i in ha_items if i.uid not in plan.removes]
    by_uid = {i.uid: i for i in after}
    for u in plan.updates:
        if u.rename is not None:
            by_uid[u.uid].text = u.rename
        if u.checked is not None:
            by_uid[u.uid].checked = u.checked
    for n, add in enumerate(plan.adds):
        after.append(Item(f"new{n}", add.text, add.checked))
    ts.assign_uids(plan, ha_items, after)
    return plan, after, plan.items


BASE_BODY = "- [ ] milk\n- [ ] eggs\n- [x] bread"
BASE = [Item("u1", "milk", False), Item("u2", "eggs", False), Item("u3", "bread", True)]
HA_SAME = ha(("u1", "milk", False), ("u2", "eggs", False), ("u3", "bread", True))


def test_new_note_has_open_items_first():
    body = ts.render_new(ha(("a", "bread", True), ("b", "milk", False), ("c", "eggs", False)))
    assert body == "- [ ] milk\n- [ ] eggs\n- [x] bread"


def test_nothing_changed_is_a_no_op():
    plan = ts.plan_sync(BASE, HA_SAME, BASE_BODY)
    assert plan.body == BASE_BODY
    assert not plan.ha_changes
    assert [i.as_dict() for i in plan.items] == [i.as_dict() for i in BASE]


def test_tick_in_skeep_updates_ha():
    # SKeep moves a ticked line to the bottom; it's still the same item.
    plan = ts.plan_sync(BASE, HA_SAME, "- [ ] eggs\n- [x] bread\n- [x] milk")
    assert plan.updates == [ts.Update("u1", checked=True)]
    assert not plan.adds and not plan.removes


def test_tick_in_ha_moves_the_line_down_in_skeep():
    plan = ts.plan_sync(BASE, ha(("u1", "milk", True), ("u2", "eggs", False), ("u3", "bread", True)), BASE_BODY)
    assert plan.body == "- [ ] eggs\n- [x] bread\n- [x] milk"
    assert not plan.ha_changes


def test_untick_in_ha_moves_the_line_up():
    plan = ts.plan_sync(BASE, ha(("u1", "milk", False), ("u2", "eggs", False), ("u3", "bread", False)), BASE_BODY)
    assert plan.body == "- [ ] milk\n- [ ] eggs\n- [ ] bread"


def test_add_in_skeep_adds_to_ha():
    plan, after, snap = settle(BASE, HA_SAME, "- [ ] milk\n- [ ] eggs\n- [ ] butter\n- [x] bread")
    assert [(a.text, a.checked) for a in plan.adds] == [("butter", False)]
    assert [i.uid for i in snap] == ["u1", "u2", "new0", "u3"]


def test_add_in_ha_lands_after_the_open_items():
    plan = ts.plan_sync(BASE, HA_SAME + ha(("u4", "butter", False)), BASE_BODY)
    assert plan.body == "- [ ] milk\n- [ ] eggs\n- [ ] butter\n- [x] bread"
    assert [i.uid for i in plan.items] == ["u1", "u2", "u4", "u3"]
    assert not plan.ha_changes


def test_rename_in_skeep_is_a_rename_not_delete_and_add():
    plan = ts.plan_sync(BASE, HA_SAME, "- [ ] oat milk\n- [ ] eggs\n- [x] bread")
    assert plan.updates == [ts.Update("u1", rename="oat milk")]
    assert not plan.adds and not plan.removes


def test_rename_plus_tick_in_one_edit_is_still_a_rename():
    plan = ts.plan_sync(BASE, HA_SAME, "- [ ] free-range eggs\n- [ ] butter\n- [x] bread\n- [x] milk")
    assert ts.Update("u2", rename="free-range eggs") in plan.updates
    assert ts.Update("u1", checked=True) in plan.updates
    assert [a.text for a in plan.adds] == ["butter"]
    assert not plan.removes


def test_short_rename_in_place_is_still_a_rename():
    plan = ts.plan_sync(BASE, HA_SAME, "- [ ] milk\n- [ ] jam\n- [x] bread")
    assert plan.updates == [ts.Update("u2", rename="jam")]
    assert not plan.adds and not plan.removes


def test_rename_in_ha_updates_the_line():
    plan = ts.plan_sync(BASE, ha(("u1", "milk", False), ("u2", "free-range eggs", False), ("u3", "bread", True)), BASE_BODY)
    assert plan.body == "- [ ] milk\n- [ ] free-range eggs\n- [x] bread"


def test_delete_in_skeep_removes_from_ha():
    plan = ts.plan_sync(BASE, HA_SAME, "- [ ] milk\n- [x] bread")
    assert plan.removes == ["u2"]


def test_delete_in_ha_removes_the_line():
    plan = ts.plan_sync(BASE, ha(("u1", "milk", False), ("u3", "bread", True)), BASE_BODY)
    assert plan.body == "- [ ] milk\n- [x] bread"
    assert not plan.ha_changes


def test_both_renamed_keeps_both_versions():
    plan = ts.plan_sync(
        BASE, ha(("u1", "whole milk", False), ("u2", "eggs", False), ("u3", "bread", True)), "- [ ] oat milk\n- [ ] eggs\n- [x] bread"
    )
    assert "- [ ] whole milk" in plan.body
    assert "- [ ] oat milk" in plan.body
    assert [(a.text, a.checked) for a in plan.adds] == [("oat milk", False)]
    assert not plan.updates


def test_deleted_in_skeep_but_renamed_in_ha_is_kept():
    plan = ts.plan_sync(BASE, ha(("u1", "milk", False), ("u2", "6 eggs", False), ("u3", "bread", True)), "- [ ] milk\n- [x] bread")
    assert "6 eggs" in plan.body
    assert not plan.removes


def test_deleted_in_ha_but_renamed_in_skeep_is_kept():
    plan = ts.plan_sync(BASE, ha(("u1", "milk", False), ("u3", "bread", True)), "- [ ] milk\n- [ ] 6 eggs\n- [x] bread")
    assert "6 eggs" in plan.body
    assert [(a.text) for a in plan.adds] == ["6 eggs"]


def test_ticked_on_both_sides_ha_wins():
    plan = ts.plan_sync(BASE, ha(("u1", "milk", False), ("u2", "eggs", False), ("u3", "bread", False)), "- [ ] milk\n- [ ] eggs\n- [x] bread")
    # HA unticked bread; SKeep left it ticked: unticked wins, no update sent.
    assert "- [ ] bread" in plan.body
    assert not plan.updates


def test_same_item_added_on_both_sides_is_one_item():
    plan = ts.plan_sync(BASE, HA_SAME + ha(("u9", "butter", False)), "- [ ] milk\n- [ ] eggs\n- [ ] butter\n- [x] bread")
    assert not plan.adds
    assert plan.body.count("butter") == 1
    assert [i.uid for i in plan.items] == ["u1", "u2", "u9", "u3"]


def test_other_lines_in_the_note_are_left_alone():
    body = "Weekly shop\n\n- [ ] milk\n- [ ] eggs\n- [x] bread\n\nAsk about the *good* bread"
    plan = ts.plan_sync(BASE, HA_SAME + ha(("u4", "jam", False)), body)
    assert plan.body == "Weekly shop\n\n- [ ] milk\n- [ ] eggs\n- [ ] jam\n- [x] bread\n\nAsk about the *good* bread"


def test_empty_checkbox_being_typed_is_not_sent():
    plan = ts.plan_sync(BASE, HA_SAME, "- [ ] milk\n- [ ] eggs\n- [ ] \n- [x] bread")
    assert not plan.ha_changes
    assert plan.body == "- [ ] milk\n- [ ] eggs\n- [ ] \n- [x] bread"


def test_markdown_escapes_dont_count_as_edits():
    base = [Item("u1", "salt & pepper", False), Item("u2", "2*4 timber", False)]
    plan = ts.plan_sync(base, ha(("u1", "salt & pepper", False), ("u2", "2*4 timber", False)), "- [ ] salt &amp; pepper\n- [ ] 2\\*4 timber")
    assert not plan.ha_changes


def test_adopting_an_existing_note_without_a_snapshot():
    # Snapshot lost (or first sync onto an existing note): same-text items pair up, the rest is added each way.
    plan = ts.plan_sync([], ha(("u1", "milk", False), ("u2", "eggs", True)), "- [ ] milk\n- [ ] jam")
    assert [a.text for a in plan.adds] == ["jam"]
    assert "- [x] eggs" in plan.body
    assert not plan.removes


def test_an_add_whose_uid_was_lost_is_not_added_twice():
    base = [Item("u1", "milk", False), Item(None, "jam", False)]
    plan = ts.plan_sync(base, ha(("u1", "milk", False), ("u7", "jam", False)), "- [ ] milk\n- [ ] jam")
    assert not plan.adds
    assert [i.uid for i in plan.items] == ["u1", "u7"]


def test_sub_items_and_star_bullets_keep_their_style():
    body = "* [ ] milk\n  * [ ] semi-skimmed\n* [x] bread"
    base = [Item("u1", "milk", False), Item("u2", "semi-skimmed", False), Item("u3", "bread", True)]
    plan = ts.plan_sync(base, ha(("u1", "milk", False), ("u2", "semi-skimmed", False), ("u3", "bread", True), ("u4", "jam", False)), body)
    assert plan.body == "* [ ] milk\n  * [ ] semi-skimmed\n* [ ] jam\n* [x] bread"


def test_ticking_an_item_with_sub_items_moves_them_together():
    body = "- [ ] milk\n  - [ ] semi-skimmed\n- [ ] eggs"
    base = [Item("u1", "milk", False), Item("u2", "semi-skimmed", False), Item("u3", "eggs", False)]
    plan = ts.plan_sync(base, ha(("u1", "milk", True), ("u2", "semi-skimmed", False), ("u3", "eggs", False)), body)
    assert plan.body == "- [ ] eggs\n- [x] milk\n  - [ ] semi-skimmed"


def test_a_settled_sync_is_stable():
    """After a sync is applied on both sides, the next sync changes nothing (no ping-pong)."""
    skeep = "- [ ] oat milk\n- [ ] eggs\n- [ ] butter\n- [x] bread"
    ha_now = ha(("u1", "milk", True), ("u2", "eggs", False), ("u3", "bread", True), ("u4", "jam", False))
    plan, after, snap = settle(BASE, ha_now, skeep)
    again = ts.plan_sync(snap, after, plan.body)
    assert again.body == plan.body
    assert not again.ha_changes
    assert sorted(i.text for i in after) == sorted(i.text for i in snap)


def test_no_item_text_is_ever_lost():
    """Every text from either side ends up somewhere, across a mix of simultaneous edits."""
    skeep = "- [ ] oat milk\n- [ ] butter\n- [x] bread"  # renamed milk, deleted eggs, added butter
    ha_now = ha(("u1", "whole milk", False), ("u2", "6 eggs", False), ("u3", "bread", True), ("u5", "tea", False))
    plan, after, snap = settle(BASE, ha_now, skeep)
    for text in ["oat milk", "whole milk", "6 eggs", "butter", "bread", "tea"]:
        assert text in plan.body
        assert text in [i.text for i in after]


def test_tick_in_ha_sorts_across_a_gap_like_the_app():
    """Checklists split only by blank lines are one list (same rule as tickChecklistItem in the app)."""
    body = "- [ ] milk\n- [x] bread\n\n- [ ] eggs\n- [ ] jam"
    base = [Item("u1", "milk", False), Item("u2", "bread", True), Item("u3", "eggs", False), Item("u4", "jam", False)]
    ha_now = ha(("u1", "milk", True), ("u2", "bread", True), ("u3", "eggs", False), ("u4", "jam", False))
    plan = ts.plan_sync(base, ha_now, body)
    assert plan.body == "- [ ] eggs\n- [ ] jam\n\n- [x] bread\n- [x] milk"
    assert not plan.ha_changes
    # Text between two lists keeps them apart.
    body2 = "- [ ] milk\n- [ ] eggs\n\nLater\n- [ ] jam"
    base2 = [Item("u1", "milk", False), Item("u3", "eggs", False), Item("u4", "jam", False)]
    plan2 = ts.plan_sync(base2, ha(("u1", "milk", True), ("u3", "eggs", False), ("u4", "jam", False)), body2)
    assert plan2.body == "- [ ] eggs\n- [x] milk\n\nLater\n- [ ] jam"


def test_ticked_order_matches_the_app():
    assert ts.ticked_order([False, True, False], 1) == [0, 2, 1]
    assert ts.ticked_order([False, True, False, True], 2) == [0, 2, 1, 3]
    assert ts.ticked_order([True, False, True, False], 3) == [1, 3, 0, 2]
    assert ts.ticked_order([True, False, True], 2) == [1, 0, 2]
