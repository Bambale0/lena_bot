from contextlib import contextmanager
from dataclasses import replace

import pytest

from scripts.apix_retention_plan import (
    AGE_SOURCE,
    CUTOFF_NS,
    Asset,
    Group,
    Link,
    Snapshot,
    UnsafeRetention,
    plan_retention,
    simulate_guarded_apply,
)

OLD = CUTOFF_NS - 1
CAPS = {"max_files": 2, "max_bytes": 64}


def work(identifier="fixture", *, files=1):
    keys = tuple(f"results/{identifier}-{i}.jpg" for i in range(files))
    assets = tuple(
        Asset(
            key, identifier, "apix", "output", AGE_SOURCE["output"], OLD,
            11, 12, 14 + i, 15, 16, OLD, OLD, 1, True,
            (Link("own_history", identifier, OLD, True),),
        )
        for i, key in enumerate(keys)
    )
    return Group(identifier, keys, True, assets)


def snap(*groups):
    return Snapshot(groups, 11, 12, "a" * 40, True)


def altered(group, **changes):
    return replace(group, assets=(replace(group.assets[0], **changes), *group.assets[1:]))


def test_strict_cutoff_and_cohort_redacts_paths():
    group = work(files=2)
    result = plan_retention(snap(group), **CAPS)
    assert result.file_count == 2 and result.allocated_bytes == 32
    assert group.expected_keys[0] not in repr(result.public_summary())
    assert plan_retention(snap(altered(group, origin_ns=CUTOFF_NS)), **CAPS).file_count == 0


@pytest.mark.parametrize(
    "change",
    [
        {"mtime_ns": CUTOFF_NS},
        {"ctime_ns": CUTOFF_NS},
        {"origin_ns": None},
        {"age_source": "mtime"},
        {"age_source": AGE_SOURCE["output"], "kind": "feed"},
        {"age_source": AGE_SOURCE["feed"], "kind": "feed"},
        {"mount_id": 20},
        {"dev": 20},
        {"links_count": 2},
        {"regular": False},
        {"project": "another-project"},
        {"key": "results/../other.jpg"},
    ],
)
def test_wrong_boundary_age_origin_or_file_identity_skips_whole_group(change):
    assert plan_retention(snap(altered(work(files=2), **change)), **CAPS).file_count == 0


@pytest.mark.parametrize(
    "link",
    [
        Link("own_history", "fixture", CUTOFF_NS, True),
        Link("own_history", "new-work", OLD, True),
        Link("active_job", "fixture", OLD),
        Link("pinned", "fixture", OLD),
        Link("favorite", "fixture", OLD),
        Link("template", "fixture", OLD),
        Link("trend", "fixture", OLD),
        Link("unknown", "fixture", None),
    ],
)
def test_protected_link_prevents_entire_work(link):
    g = work(files=2)
    changed = altered(g, links=g.assets[0].links + (link,))
    assert plan_retention(snap(changed), **CAPS).file_count == 0


def test_partial_over_cap_and_duplicate_inode_fail_closed():
    old = work(files=2)
    assert not plan_retention(snap(old), max_files=1, max_bytes=64).groups
    assert not plan_retention(snap(replace(old, assets=old.assets[:1])), **CAPS).groups
    assert not plan_retention(snap(old, work("another")), **CAPS).groups
    with pytest.raises(UnsafeRetention, match="coverage"):
        plan_retention(replace(snap(old), coverage_complete=False), **CAPS)


class InMemoryFencedStore:
    def __init__(self, snapshot, ready=True):
        self.snapshot = snapshot
        self.locked = False
        self.applied = []
        self.ready = ready

    @contextmanager
    def hold_asset_write_fence(self):
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def assert_ready(self, digest):
        assert self.locked and digest
        if not self.ready:
            raise UnsafeRetention("writer election/tombstone unavailable")

    def guarded_snapshot(self):
        assert self.locked
        return self.snapshot

    def apply_fenced_work(self, group, digest):
        assert self.locked
        self.applied.append(group)

    def verify_fenced_work(self, group, digest):
        assert self.locked
        assert group in self.applied


def test_fenced_apply_changes_nothing_when_recent_shared_use_arrives():
    group = work()
    planned = plan_retention(snap(group), **CAPS)
    fresh = altered(group, links=group.assets[0].links + (Link("active_job", "new-work", CUTOFF_NS),))
    fake = InMemoryFencedStore(snap(fresh))
    with pytest.raises(UnsafeRetention, match="changed"):
        simulate_guarded_apply(fake, planned, approved_digest=planned.digest, **CAPS)
    assert not fake.applied and not fake.locked


def test_fenced_apply_rejects_replaced_inode_and_missing_writer_fence():
    group = work()
    planned = plan_retention(snap(group), **CAPS)
    for fake in (InMemoryFencedStore(snap(altered(group, inode=55))), InMemoryFencedStore(snap(group), ready=False)):
        with pytest.raises(UnsafeRetention):
            simulate_guarded_apply(fake, planned, approved_digest=planned.digest, **CAPS)
        assert not fake.applied and not fake.locked


def test_fenced_apply_requires_exact_review_and_holds_barrier_through_verify():
    group = work()
    planned = plan_retention(snap(group), **CAPS)
    fake = InMemoryFencedStore(snap(group))
    with pytest.raises(UnsafeRetention, match="unapproved"):
        simulate_guarded_apply(fake, planned, approved_digest="0" * 64, **CAPS)
    assert not fake.applied
    simulate_guarded_apply(fake, planned, approved_digest=planned.digest, **CAPS)
    assert fake.applied == [group] and not fake.locked
