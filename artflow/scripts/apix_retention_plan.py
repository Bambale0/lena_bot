"""One-off APIX retention policy and synthetic guarded-apply contract.

No production adapter is supplied. This module never opens media, the DB, or the
network. Exact private snapshots stay with the caller; public_summary omits IDs.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import ContextManager, Protocol

CUTOFF = datetime(2026, 9, 9, 22, 35, 45, tzinfo=timezone.utc)
CUTOFF_NS = int(CUTOFF.timestamp()) * 1_000_000_000
MAX_PILOT_FILES = 100
MAX_PILOT_BYTES = 512 * 1024**2
KEY_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
AGE_SOURCE = {
    "output": "terminal_finished_and_write_provenance",
    "feed": "verified_publish_and_terminal_write",
    "reference": "immutable_upload_receipt",
    "preview": "verified_derivation_and_birth",
}


@dataclass(frozen=True)
class Link:
    kind: str  # only reviewed old history/feed edges are retirement targets
    group: str
    event_ns: int | None
    retirement_requested: bool = False


@dataclass(frozen=True)
class Asset:
    key: str
    group: str
    project: str
    kind: str
    age_source: str
    origin_ns: int | None
    mount_id: int
    dev: int
    inode: int
    size: int
    allocated: int
    mtime_ns: int
    ctime_ns: int
    links_count: int
    regular: bool
    links: tuple[Link, ...]


@dataclass(frozen=True)
class Group:
    """One indivisible output set plus any positively identified dependents."""

    identifier: str
    expected_keys: tuple[str, ...]
    edges_complete: bool
    assets: tuple[Asset, ...]


@dataclass(frozen=True)
class Snapshot:
    groups: tuple[Group, ...]
    mount_id: int
    dev: int
    exact_source: str
    coverage_complete: bool


@dataclass(frozen=True)
class Plan:
    groups: tuple[Group, ...]
    excluded: tuple[tuple[str, int], ...]
    digest: str
    file_count: int
    allocated_bytes: int

    def public_summary(self) -> dict:
        return {
            "cutoff_utc": CUTOFF.isoformat(),
            "groups": len(self.groups),
            "files": self.file_count,
            "allocated_bytes": self.allocated_bytes,
            "excluded_groups": dict(self.excluded),
        }


class UnsafeRetention(RuntimeError):
    """The operation must stop without attempting another cohort."""


def _approved_link(link: Link, group: str) -> bool:
    return (
        link.kind in {"own_history", "own_feed"}
        and link.group == group
        and link.retirement_requested
        and link.event_ns is not None
        and 0 < link.event_ns < CUTOFF_NS
    )


def _safe_key(key: str) -> bool:
    return bool(key and len(key) <= 512 and all(KEY_PART.fullmatch(x) for x in key.split("/")))


def _reason(asset: Asset, group: Group, snapshot: Snapshot) -> str | None:
    if asset.project != "apix" or asset.group != group.identifier or not _safe_key(asset.key):
        return "foreign_or_ambiguous_owner"
    if (
        not asset.regular or asset.links_count != 1
        or asset.mount_id != snapshot.mount_id or asset.dev != snapshot.dev
        or min(asset.inode, asset.size, asset.allocated, asset.ctime_ns, asset.mtime_ns) <= 0
    ):
        return "unsupported_file_identity"
    if (
        asset.kind not in AGE_SOURCE or asset.age_source != AGE_SOURCE[asset.kind]
        or asset.origin_ns is None or asset.origin_ns <= 0
        or max(asset.origin_ns, asset.mtime_ns, asset.ctime_ns) >= CUTOFF_NS
    ):
        return "unknown_conflicting_or_recent_age"
    if any(not _approved_link(link, group.identifier) for link in asset.links):
        return "protected_or_unknown_reference"
    if asset.kind in {"output", "feed"} and not any(link.kind == "own_history" for link in asset.links):
        return "missing_canonical_history_owner"
    if asset.kind == "feed" and not any(link.kind == "own_feed" for link in asset.links):
        return "missing_feed_publication_proof"
    return None


def plan_retention(snapshot: Snapshot, *, max_files: int, max_bytes: int) -> Plan:
    if not snapshot.coverage_complete or not re.fullmatch(r"[a-f0-9]{40}", snapshot.exact_source):
        raise UnsafeRetention("unverified source/collector coverage")
    if min(snapshot.mount_id, snapshot.dev) <= 0:
        raise UnsafeRetention("unknown source mount")
    if not 0 < max_files <= MAX_PILOT_FILES or not 0 < max_bytes <= MAX_PILOT_BYTES:
        raise UnsafeRetention("explicit pilot caps exceeded")
    if len({g.identifier for g in snapshot.groups}) != len(snapshot.groups):
        raise UnsafeRetention("duplicate logical group")
    keys = Counter(a.key for g in snapshot.groups for a in g.assets)
    inodes = Counter((a.dev, a.inode) for g in snapshot.groups for a in g.assets)
    excluded: Counter[str] = Counter()
    selected: list[Group] = []
    size = count = 0
    for group in sorted(snapshot.groups, key=lambda x: x.identifier):
        observed = {a.key for a in group.assets}
        if (
            not group.edges_complete or not observed
            or sorted(observed) != sorted(group.expected_keys)
            or len(observed) != len(group.assets)
        ):
            excluded["partial_or_unverified_work"] += 1
            continue
        if any(keys[a.key] > 1 or inodes[(a.dev, a.inode)] > 1 for a in group.assets):
            excluded["shared_path_or_inode"] += 1
            continue
        failures = {_reason(asset, group, snapshot) for asset in group.assets} - {None}
        if failures:
            excluded[sorted(failures)[0]] += 1
            continue
        group_size = sum(a.allocated for a in group.assets)
        if count + len(group.assets) > max_files or size + group_size > max_bytes:
            excluded["outside_pilot_caps"] += 1
            continue
        size += group_size
        count += len(group.assets)
        ordered_assets = tuple(sorted(group.assets, key=lambda a: a.key))
        selected.append(Group(group.identifier, tuple(sorted(observed)), True, ordered_assets))
    encoded = json.dumps(
        {
            "schema": 1, "source": snapshot.exact_source, "cutoff_ns": CUTOFF_NS,
            "mount": snapshot.mount_id, "dev": snapshot.dev,
            "groups": [asdict(g) for g in selected], "caps": [max_files, max_bytes],
        },
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode()
    return Plan(tuple(selected), tuple(sorted(excluded.items())), hashlib.sha256(encoded).hexdigest(), count, size)


class FencedStore(Protocol):
    """Synthetic interface; do not bind this to unfenced production writers.

    apply_fenced_work requires one durable per-work state transition, a durable
    expiry/tombstone read model, and restart/reconciliation. POSIX unlink and DB
    commit are NOT an atomic transaction. This interface cannot manufacture that.
    """

    def hold_asset_write_fence(self) -> ContextManager[None]: ...
    def guarded_snapshot(self) -> Snapshot: ...
    def assert_ready(self, digest: str) -> None: ...
    def apply_fenced_work(self, group: Group, digest: str) -> None: ...
    def verify_fenced_work(self, group: Group, digest: str) -> None: ...


def simulate_guarded_apply(
    store: FencedStore, expected: Plan, *, max_files: int, max_bytes: int, approved_digest: str,
) -> None:
    if not expected.groups or expected.digest != approved_digest:
        raise UnsafeRetention("empty or unapproved exact plan")
    with store.hold_asset_write_fence():
        store.assert_ready(expected.digest)
        fresh = plan_retention(store.guarded_snapshot(), max_files=max_files, max_bytes=max_bytes)
        if fresh.digest != expected.digest:
            raise UnsafeRetention("exact plan changed under writer fence")
        for group in fresh.groups:
            store.apply_fenced_work(group, expected.digest)
            store.verify_fenced_work(group, expected.digest)
