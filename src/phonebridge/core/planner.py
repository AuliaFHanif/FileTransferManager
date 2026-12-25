"""Pure phone-to-destination sync planning."""

from __future__ import annotations

from collections import defaultdict
import unicodedata

from .models import Entry, PlanCounters, PlanItem, PlanResult, Class
from .rules import classify, decide, is_n_variant


def plan(phone_entries, dest_index) -> PlanResult:
    """Replay Sync-PhoneMedia.ps1 counters and duplicate decisions without I/O."""
    normalized: list[Entry] = []
    for item in phone_entries:
        if isinstance(item, Entry):
            entry = item
        else:
            rel, size, is_dir = item
            rel = unicodedata.normalize("NFC", rel.replace("/", "\\"))
            name = rel.rsplit("\\", 1)[-1]
            entry = Entry(name=name, is_dir=bool(is_dir), size=int(size), rel=rel)

        rel = unicodedata.normalize("NFC", (entry.rel or entry.name).replace("/", "\\"))
        name = unicodedata.normalize("NFC", entry.name or rel.rsplit("\\", 1)[-1])
        hidden = entry.is_hidden
        if hidden is None:
            hidden = name.startswith(".")
        cls = classify(rel, name, entry.size, entry.is_dir, hidden)
        normalized.append(Entry(name=name, is_dir=entry.is_dir, size=entry.size,
                                mtime=entry.mtime, is_hidden=hidden, rel=rel))

    counters = PlanCounters()
    items: list[PlanItem] = []
    candidates_by_folder: dict[str, list[Entry]] = defaultdict(list)

    for entry in normalized:
        rel = entry.rel or entry.name
        cls = classify(rel, entry.name, entry.size, entry.is_dir, entry.is_hidden)
        if cls != Class.KEEP:
            counters.filtered_out_by_reason[cls.value] = counters.filtered_out_by_reason.get(cls.value, 0) + 1
            if cls == Class.ZERO:
                counters.zero_skipped += 1
            continue
        folder = unicodedata.normalize("NFC", rel.replace("/", "\\").rsplit("\\", 1)[0].lower()) if "\\" in rel.replace("/", "\\") else ""
        candidates_by_folder[folder].append(entry)

    final_entries: list[Entry] = []
    for entries in candidates_by_folder.values():
        sibling_sizes = {unicodedata.normalize("NFC", e.name).lower(): e.size for e in entries}
        for entry in entries:
            if is_n_variant(entry.name, sibling_sizes, entry.size):
                counters.n_variant_skipped += 1
                counters.filtered_out_by_reason[Class.DUP_N.value] = counters.filtered_out_by_reason.get(Class.DUP_N.value, 0) + 1
            else:
                final_entries.append(entry)

    for entry in final_entries:
        counters.wanted += 1
        action, reason = decide(entry, dest_index)
        if action == "skip_present":
            counters.present += 1
        elif action == "skip_duplicate":
            counters.duplicate += 1
        else:
            counters.to_copy += 1
            counters.needed += 1
            counters.needed_bytes += entry.size
        items.append(PlanItem(rel=unicodedata.normalize("NFC", entry.rel or entry.name), name=unicodedata.normalize("NFC", entry.name),
                              size=entry.size, action=action, reason=reason, cls=Class.KEEP))

    return PlanResult(counters=counters, items=items)
