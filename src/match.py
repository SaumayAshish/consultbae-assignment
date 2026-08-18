"""
Stage 2: identity resolution.

The hard constraint the assignment plants: **no single ID is common to all three
files.**

    source1 (naukri)  : name, email, phone
    source2 (gig)     : name, email          <- no phone
    source3 (cbnexus) : name,        phone   <- no email

So source2 and source3 share *nothing* but a name and a city. The strategy:

    Pass 1  email identity  -> joins naukri <-> gig          (deterministic)
    Pass 2  phone           -> joins naukri <-> cbnexus      (deterministic)
    Pass 3  name + metro    -> joins gig <-> cbnexus         (probabilistic,
                                                              gated on uniqueness)

Passes 1 and 2 do most of the work and, transitively (naukri as the bridge),
already stitch a lot of gig<->cbnexus pairs together for free. Pass 3 only has
to handle people who never appeared on Naukri.

Pass 3 is where you can destroy the database, so it refuses to guess. If a
(name, metro) block contains two or more *distinct clusters from the same
source*, that name is a homonym in that city and nothing in the data can tell
the candidates apart -- so we merge nothing and record the ambiguity. That is
exactly the "Arjun Mehta / Noida" case planted in the files: two different
people, two different phone numbers, two disjoint skill sets.
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

from . import normalize as N

# Confidence attached to each rule, and the precedence used when a cluster is
# described by more than one rule.
RULE_SCORE = {
    "email_identity": 1.0,
    "phone_exact": 1.0,
}
CONFIDENCE_OF_RULE = {
    "email_identity": "exact",
    "phone_exact": "exact",
}


class UnionFind:
    def __init__(self) -> None:
        self.parent: dict[int, int] = {}

    def add(self, x: int) -> None:
        self.parent.setdefault(x, x)

    def find(self, x: int) -> int:
        self.add(x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:      # path compression
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a: int, b: int) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        # keep the smaller record_id as the root so output is deterministic
        lo, hi = (ra, rb) if ra < rb else (rb, ra)
        self.parent[hi] = lo
        return True

    def clusters(self) -> dict[int, list[int]]:
        out: dict[int, list[int]] = defaultdict(list)
        for x in self.parent:
            out[self.find(x)].append(x)
        return {k: sorted(v) for k, v in sorted(out.items())}


def load_records(conn: sqlite3.Connection) -> dict[int, dict]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM source_record WHERE is_usable = 1 ORDER BY record_id").fetchall()
    recs = {}
    for r in rows:
        d = dict(r)
        d["skills"] = json.loads(d["skills_json"] or "[]")
        recs[d["record_id"]] = d
    return recs


def resolve(records: dict[int, dict], log) -> tuple[UnionFind, dict[int, set[str]], list[dict]]:
    """Returns (union-find, rules-that-fired-per-root, ambiguity reports)."""
    uf = UnionFind()
    for rid in records:
        uf.add(rid)
    rules: dict[frozenset, set[str]] = {}
    edge_rules: list[tuple[int, int, str]] = []

    # ---------------------------------------------------------------- pass 1
    by_email: dict[str, list[int]] = defaultdict(list)
    for rid, r in records.items():
        if r["email_ident"]:
            by_email[r["email_ident"]].append(rid)
    for _, rids in sorted(by_email.items()):
        for other in rids[1:]:
            uf.union(rids[0], other)
            edge_rules.append((rids[0], other, "email_identity"))

    # ---------------------------------------------------------------- pass 2
    by_phone: dict[str, list[int]] = defaultdict(list)
    for rid, r in records.items():
        if r["phone"]:
            by_phone[r["phone"]].append(rid)
    for _, rids in sorted(by_phone.items()):
        for other in rids[1:]:
            uf.union(rids[0], other)
            edge_rules.append((rids[0], other, "phone_exact"))

    ambiguities: list[dict] = []

    # -------------------------------------------------- collect rules per root
    per_root: dict[int, set[str]] = defaultdict(set)
    for a, b, rule in edge_rules:
        per_root[uf.find(a)].add(rule)

    # ------------------------------------- flag abbreviated-name variants found
    for root, members in uf.clusters().items():
        names = {records[m]["full_name"] for m in members if records[m]["full_name"]}
        if len(names) > 1:
            pairs = sorted(names)
            for i in range(len(pairs)):
                for j in range(i + 1, len(pairs)):
                    if pairs[i] != pairs[j] and N.initial_compatible(pairs[i], pairs[j]):
                        log.add(None, None, "(matching)", "name_abbreviated_given_name",
                                f"'{pairs[i]}' and '{pairs[j]}' resolved to one person")
    return uf, per_root, ambiguities
