"""Assign a seller name to a public dealer group (KMX, AN, LAD, CVNA) or None."""
from __future__ import annotations


class GroupMatcher:
    def __init__(self, dealer_groups: dict, stores: dict | None = None):
        self.rules: list[tuple[str, str]] = []
        # Phrases blanked out before name_contains matching, e.g. "lithia springs" (a town in
        # Georgia whose CarMax, Ford and Nissan stores are not Lithia Motors).
        self.excludes: list[str] = [
            x.lower() for spec in dealer_groups.values() for x in spec.get("name_excludes", [])]
        for group, names in (stores or {}).items():  # explicit store names first
            for n in names or []:
                self.rules.append((n.lower(), group))
        for group, spec in dealer_groups.items():
            for n in spec.get("name_contains", []):
                self.rules.append((n.lower(), group))

    def match(self, seller_name: str | None) -> str | None:
        if not seller_name:
            return None
        s = seller_name.lower()
        for x in self.excludes:
            s = s.replace(x, " ")
        for needle, group in self.rules:
            if needle in s:
                return group
        return None
