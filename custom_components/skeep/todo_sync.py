"""Two-way sync between one Home Assistant to-do list and one SKeep checklist note.

Pure logic, no Home Assistant imports, so it can be tested on its own (ha/tests/test_todo_sync.py).

The problem: HA items have ids (uid), Markdown lines don't. So after every sync we keep a snapshot: the note
body we last wrote, plus one entry per checklist line in it, in order, with the HA uid of that line. On the
next sync we compare three things:

- base:   the snapshot (what both sides agreed on last time)
- HA now: the list's items, by uid
- SKeep:  the note's current checklist lines, matched back to base lines by text (then by similarity, for renames)

and work out what each side changed. Rules (SPEC section 5, brief section 4.2):

- HA's list is the master copy, but no text is ever dropped. If an item's text was changed on both sides,
  HA's text stays on the item and SKeep's text is kept as an extra item.
- Ticked/unticked on both sides: HA wins (no text is lost).
- Deleted on one side but edited on the other: the edit wins and the item stays.
- Lines in the note that aren't checklist items (headings, plain text) stay in SKeep and are never sent to HA.
- Ticked items move to the bottom of their list in SKeep, as when ticking in the app (shared/src/checklist.ts).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
import html
import re

TASK = re.compile(r"^(\s*[-*+]\s+\[)([ xX])(\]\s?)(.*)$")
_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|~<>&])")


def clean_text(text: str) -> str:
    """Item text as both sides should see it: Markdown escapes and HTML entities undone, one line, trimmed."""
    text = _ESCAPE.sub(r"\1", text)
    text = html.unescape(text)
    return " ".join(text.split())


@dataclass
class Item:
    """One checklist item: in the snapshot (uid known or None = not in HA yet) or in HA (uid always set)."""

    uid: str | None
    text: str
    checked: bool

    def as_dict(self) -> dict:
        return {"uid": self.uid, "text": self.text, "checked": self.checked}

    @staticmethod
    def from_dict(d: dict) -> Item:
        return Item(d.get("uid"), str(d.get("text", "")), bool(d.get("checked")))


@dataclass
class Line:
    """A checklist line in the note (only lines with some text count as items)."""

    index: int
    text: str
    checked: bool


def checklist_lines(body: str) -> list[Line]:
    out = []
    for i, raw in enumerate(body.split("\n")):
        m = TASK.match(raw)
        if m and clean_text(m.group(4)):
            out.append(Line(i, clean_text(m.group(4)), m.group(2) != " "))
    return out


# ---- the plan -------------------------------------------------------------------------------------------


@dataclass
class Add:
    """Add an item to HA. `key` links it to its line in the new snapshot, to fill in the uid afterwards."""

    key: int
    text: str
    checked: bool


@dataclass
class Update:
    uid: str
    rename: str | None = None
    checked: bool | None = None


@dataclass
class Plan:
    body: str
    """The note body to write to SKeep (unchanged if nothing changed on HA's side)."""
    items: list[Item]
    """The snapshot to keep after this sync: one entry per checklist line of `body`, in order."""
    add_keys: list[int | None]
    """Parallel to `items`: the Add.key of an item that is being added to HA (uid filled in later), else None."""
    adds: list[Add] = field(default_factory=list)
    updates: list[Update] = field(default_factory=list)
    removes: list[str] = field(default_factory=list)

    @property
    def ha_changes(self) -> bool:
        return bool(self.adds or self.updates or self.removes)


def _similar(a: str, b: str) -> float:
    a, b = a.lower(), b.lower()
    score = SequenceMatcher(None, a, b).ratio()
    # One is the other with words added or removed ("eggs" -> "free-range eggs"): count as similar.
    short, long_ = sorted((a, b), key=len)
    if short and short in long_:
        score = max(score, 0.75)
    return score


def match_lines(base: list[Item], lines: list[Line]) -> dict[int, int]:
    """Which base item each current SKeep line is (line position -> base position).

    Same text first (in order, so ticking, which moves a line, keeps its identity). Then renames: a leftover line
    and a leftover base item are the same item if their text is similar, or if each is the only leftover between
    the same two matched neighbours (e.g. "eggs" changed to "bread" in place).
    """
    out: dict[int, int] = {}
    used: set[int] = set()
    for li, line in enumerate(lines):
        for bi, b in enumerate(base):
            if bi not in used and b.text == line.text:
                out[li] = bi
                used.add(bi)
                break

    # Neighbours that were ticked/unticked have probably moved, so they don't mark a position.
    anchors = {j: bi for j, bi in out.items() if lines[j].checked == base[bi].checked}

    def slot_of_line(li: int) -> tuple[int, int]:
        prev = max((bi for j, bi in anchors.items() if j < li), default=-1)
        nxt = min((bi for j, bi in anchors.items() if j > li), default=len(base))
        return prev, nxt

    left_lines = [li for li in range(len(lines)) if li not in out]
    left_base = [bi for bi in range(len(base)) if bi not in used]
    pairs = []
    for li in left_lines:
        lo, hi = slot_of_line(li)
        in_slot_base = [bi for bi in left_base if lo < bi < hi]
        in_slot_lines = [lj for lj in left_lines if slot_of_line(lj) == (lo, hi)]
        for bi in left_base:
            score = _similar(lines[li].text, base[bi].text)
            alone = len(in_slot_base) == 1 and len(in_slot_lines) == 1 and bi in in_slot_base
            if score >= 0.5 or alone:
                pairs.append((score + (1 if alone else 0), li, bi))
    for _, li, bi in sorted(pairs, key=lambda p: -p[0]):
        if li not in out and bi not in used:
            out[li] = bi
            used.add(bi)
    return out


def plan_sync(base: list[Item], ha: list[Item], body: str) -> Plan:
    """Work out what to change on each side. `base` is the snapshot's items (empty for a new or lost snapshot)."""
    lines = checklist_lines(body)
    by_line = match_lines(base, lines)
    line_of_base = {bi: li for li, bi in by_line.items()}
    ha_by_uid = {i.uid: i for i in ha if i.uid}
    base_uids = {b.uid for b in base if b.uid}

    # What each SKeep line becomes: (text, checked, uid, add_key, ha_ticked_changed). None = delete the line.
    line_result: dict[int, tuple[str, bool, str | None, int | None, bool] | None] = {}
    # Items to insert into the note: (text, checked, uid, add_key).
    inserts: list[tuple[str, bool, str | None, int | None]] = []
    plan = Plan(body="", items=[], add_keys=[])
    next_key = 0

    def add_to_ha(text: str, checked: bool) -> int:
        nonlocal next_key
        next_key += 1
        plan.adds.append(Add(next_key, text, checked))
        return next_key

    # HA items SKeep hasn't seen. A same-text item added in SKeep at the same time (or an earlier add whose uid
    # we never learned) is the same item, not a duplicate.
    new_in_ha = [i for i in ha if i.uid and i.uid not in base_uids]
    claimed: set[str] = set()

    def claim_new_ha(text: str) -> Item | None:
        for i in new_in_ha:
            if i.uid not in claimed and i.text == text:
                claimed.add(i.uid)  # type: ignore[arg-type]
                return i
        return None

    for bi, b in enumerate(base):
        li = line_of_base.get(bi)
        line = lines[li] if li is not None else None
        h = ha_by_uid.get(b.uid) if b.uid else None

        if b.uid is None:
            # In SKeep only (its add to HA hasn't been confirmed yet).
            if line is None:
                continue
            found = claim_new_ha(line.text)
            if found:
                line_result[li] = (found.text, found.checked, found.uid, None, found.checked != line.checked)  # type: ignore[index]
            else:
                line_result[li] = (line.text, line.checked, None, add_to_ha(line.text, line.checked), False)  # type: ignore[index]
            continue

        s_text = line is not None and line.text != b.text
        s_tick = line is not None and line.checked != b.checked
        if h is None:
            # Gone from HA.
            if line is None:
                continue
            if s_text:  # renamed in SKeep meanwhile: keep that text as a new item
                line_result[li] = (line.text, line.checked, None, add_to_ha(line.text, line.checked), False)  # type: ignore[index]
            else:
                line_result[li] = None  # type: ignore[index]
            continue

        h_text = h.text != b.text
        h_tick = h.checked != b.checked
        if line is None:
            # Gone from SKeep.
            if h_text or h_tick:  # changed in HA meanwhile: keep it
                inserts.append((h.text, h.checked, h.uid, None))
            else:
                plan.removes.append(h.uid)  # type: ignore[arg-type]
            continue

        text, checked, upd = line.text, line.checked, Update(h.uid)  # type: ignore[arg-type]
        if h_text and s_text and h.text != line.text:
            # Both renamed it: HA's text stays on the item, SKeep's becomes an extra item.
            inserts.append((line.text, line.checked, None, add_to_ha(line.text, line.checked)))
            text = h.text
        elif h_text:
            text = h.text
        elif s_text:
            upd.rename = line.text
        if h_tick:
            checked = h.checked
        elif s_tick:
            upd.checked = line.checked
        if upd.rename is not None or upd.checked is not None:
            plan.updates.append(upd)
        line_result[li] = (text, checked, h.uid, None, checked != line.checked)  # type: ignore[index]

    # SKeep lines that match nothing in the snapshot: new in SKeep.
    for li, line in enumerate(lines):
        if li in by_line:
            continue
        found = claim_new_ha(line.text)
        if found:
            line_result[li] = (found.text, found.checked, found.uid, None, found.checked != line.checked)
        else:
            line_result[li] = (line.text, line.checked, None, add_to_ha(line.text, line.checked), False)

    # HA items that are new to SKeep.
    for i in new_in_ha:
        if i.uid not in claimed:
            inserts.append((i.text, i.checked, i.uid, None))

    _render(plan, body, lines, line_result, inserts)
    return plan


# ---- writing the note -------------------------------------------------------------------------------------


@dataclass(eq=False)
class _Row:
    raw: str
    item: tuple[str, bool, str | None, int | None] | None = None  # (text, checked, uid, add_key)


def _task_line(prefix: str, checked: bool, sep: str, text: str) -> str:
    return f"{prefix}{'x' if checked else ' '}{sep}{text}"


def _indent(raw: str) -> int:
    return len(raw) - len(raw.lstrip())


def ticked_order(checked: list[bool], index: int) -> list[int]:
    """Open items first, ticked items below them, each keeping their order, except that the item just ticked goes
    to the very end. Returns the old indices in their new order. Same as tickedOrder in shared/src/checklist.ts."""
    open_ = [i for i, c in enumerate(checked) if not c]
    done = [i for i, c in enumerate(checked) if c and i != index]
    if checked[index]:
        done.append(index)
    return open_ + done


def _tick_move(rows: list[_Row], at: int) -> None:
    """Re-order the list of the item at `at` (already ticked/unticked) like ticking in SKeep: ticked items to the
    bottom, blank-line gaps don't split a list (they end up between the open and ticked items), text does.
    Same rule as tickChecklistItem in shared/src/checklist.ts. Only rows move; none is dropped."""
    ind = _indent(rows[at].raw)
    n = len(rows)

    def blank(r: _Row) -> bool:
        return r.raw.strip() == ""

    def is_sibling(r: _Row) -> bool:
        return bool(TASK.match(r.raw)) and _indent(r.raw) == ind

    def inside(r: _Row) -> bool:
        return not blank(r) and _indent(r.raw) > ind

    def next_filled(i: int) -> int:
        while i < n and blank(rows[i]):
            i += 1
        return i

    start = at
    for i in range(at - 1, -1, -1):
        if inside(rows[i]) or blank(rows[i]):
            continue
        if not is_sibling(rows[i]):
            break
        start = i
    blocks: list[tuple[list[_Row], bool]] = []
    gaps: list[_Row] = []
    i, mine = start, -1
    while i < n:
        if is_sibling(rows[i]):
            end = i + 1
            while True:
                if end < n and inside(rows[end]):
                    end += 1
                    continue
                nxt = next_filled(end)  # a blank line inside an item (before its second paragraph)
                if nxt > end and nxt < n and inside(rows[nxt]):
                    end = nxt
                    continue
                break
            if i == at:
                mine = len(blocks)
            blocks.append((rows[i:end], TASK.match(rows[i].raw).group(2) != " "))  # type: ignore[union-attr]
            i = end
        elif blank(rows[i]):
            nxt = next_filled(i)
            if nxt >= n or not is_sibling(rows[nxt]):
                break  # blank lines after the list aren't part of it
            gaps.extend(rows[i:nxt])
            i = nxt
        else:
            break
    if mine < 0:
        return
    ordered = [blocks[k] for k in ticked_order([c for _, c in blocks], mine)]
    open_rows = [r for b, c in ordered if not c for r in b]
    done_rows = [r for b, c in ordered if c for r in b]
    new = open_rows + gaps + done_rows if open_rows and done_rows else open_rows + done_rows + gaps
    rows[start:i] = new


def _render(
    plan: Plan,
    body: str,
    lines: list[Line],
    line_result: dict[int, tuple[str, bool, str | None, int | None, bool] | None],
    inserts: list[tuple[str, bool, str | None, int | None]],
) -> None:
    rows = [_Row(raw) for raw in body.split("\n")] if body else []
    to_move: list[_Row] = []
    for li, line in enumerate(lines):
        res = line_result.get(li)
        row = rows[line.index]
        if res is None:
            row.raw = None  # type: ignore[assignment]  # deleted below
            continue
        text, checked, uid, key, moved = res
        m = TASK.match(row.raw)
        assert m
        if text != line.text or checked != line.checked:
            row.raw = _task_line(m.group(1), checked, m.group(3) or " ", text)
        row.item = (text, checked, uid, key)
        if moved:
            to_move.append(row)
    rows = [r for r in rows if r.raw is not None]

    for row in to_move:
        _tick_move(rows, next(i for i, r in enumerate(rows) if r is row))

    # New items: open ones after the last open item, ticked ones after the last item. Copy the list style
    # (indent and bullet) of the existing items; a note with no checklist gets one at the end.
    for text, checked, uid, key in inserts:
        task_rows = [i for i, r in enumerate(rows) if r.item is not None or (TASK.match(r.raw) and r.raw.strip())]
        top = [i for i in task_rows if _indent(rows[i].raw) == min((_indent(rows[j].raw) for j in task_rows), default=0)]
        new = _Row("", (text, checked, uid, key))
        if not top:
            while rows and rows[-1].raw.strip() == "":
                rows.pop()
            prefix = "- ["
            new.raw = _task_line(prefix, checked, "] ", text)
            rows.append(new)
            continue
        m = TASK.match(rows[top[0]].raw)
        new.raw = _task_line(m.group(1), checked, m.group(3) or "] ", text)  # type: ignore[union-attr]
        open_rows = [i for i in top if TASK.match(rows[i].raw).group(2) == " "]  # type: ignore[union-attr]
        if not checked and not open_rows:  # only ticked items so far: an open one goes above them
            rows.insert(top[0], new)
            continue
        after = top[-1] if checked else open_rows[-1]
        # ...and after anything indented under that item.
        while after + 1 < len(rows) and rows[after + 1].raw.strip() and _indent(rows[after + 1].raw) > _indent(rows[top[0]].raw):
            after += 1
        rows.insert(after + 1, new)

    plan.body = "\n".join(r.raw for r in rows)
    # The snapshot: every checklist line of the new body, in order (lines without text aren't items).
    for r in rows:
        m = TASK.match(r.raw)
        if not m or not clean_text(m.group(4)):
            continue
        if r.item is None:  # can't happen (every item line was matched above), but never lose track of a line
            plan.items.append(Item(None, clean_text(m.group(4)), m.group(2) != " "))
            plan.add_keys.append(None)
            continue
        text, checked, uid, key = r.item
        plan.items.append(Item(uid, text, checked))
        plan.add_keys.append(key)


def render_new(ha: list[Item]) -> str:
    """The body of a brand-new note for a list: open items first, then ticked ones."""
    return plan_sync([], ha, "").body


def assign_uids(plan: Plan, before: list[Item], after: list[Item]) -> dict[int, str]:
    """After the adds ran, find each added item's uid: items in HA now that weren't there before, by text.
    Returns {add key: uid} and fills the uids into plan.items."""
    known = {i.uid for i in before}
    fresh = [i for i in after if i.uid and i.uid not in known]
    out: dict[int, str] = {}
    for add in plan.adds:
        for i in fresh:
            if i.text == clean_text(add.text) and i.uid not in out.values():
                out[add.key] = i.uid  # type: ignore[assignment]
                break
    for n, key in enumerate(plan.add_keys):
        if key is not None and key in out:
            plan.items[n].uid = out[key]
    return out
