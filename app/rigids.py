"""Scene helpers excluded from head/hand payloads; optionally exported separately."""

DISPLAY_ONLY_NAMES = frozenset({"三角铁"})


def display_only(name):
    return str(name or "").strip() in DISPLAY_ONLY_NAMES


def display_only_ids(names):
    return {str(rid) for rid, name in (names or {}).items() if display_only(name)}


def recorded_markers(markers, excluded, explicit_ids=()):
    # LuMo associates the three rigid markers with IDs 20000 + rigid_id*100 + k.
    def keep(marker):
        mid = int(marker[0])
        rid, slot = divmod(mid - 20000, 100)
        return mid not in explicit_ids and not (mid >= 20000 and slot <= 2 and str(rid) in excluded)
    return [marker for marker in markers if keep(marker)]
