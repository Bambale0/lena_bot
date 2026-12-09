from dataclasses import replace

import pytest

from scripts.apix_retention_collect import (
    REQUIRED_SOURCES,
    Evidence,
    LocalAliases,
    ObservedReference,
    ObservedWork,
    collect_terminal_works,
    normalized_local_key,
)
from scripts.apix_retention_plan import CUTOFF_NS, Asset, UnsafeRetention, plan_retention

OLD = CUTOFF_NS - 1
ALIASES = LocalAliases(
    (("media.example.test", "/uploads/"),), ("/static/upload/",), frozenset({"provider.example.test"}),
)
STORAGE = "results/file-one.mp4"
LOCAL = "/static/upload/" + STORAGE
EXPLICIT_REMOTE = "https://provider.example.test/" + STORAGE
WORK = ObservedWork("own-old-work", OLD, True, False, False, None, (LOCAL,), frozenset({STORAGE}))
FILE = Asset(STORAGE, WORK.identifier, "apix", "", "", None, 11, 12, 13, 4096, 4096, OLD, OLD, 1, True, ())


def evidence(*, works=(WORK,), refs=(), files=(FILE,), sources=REQUIRED_SOURCES):
    return Evidence("d" * 40, 11, 12, sources, ALIASES, works, refs, files)


def run(value):
    snapshot, diagnostics = collect_terminal_works(value)
    return plan_retention(snapshot, max_files=50, max_bytes=1024**2), diagnostics


def test_exact_old_terminal_owner_and_canonical_aliases():
    second = "https://media.example.test/uploads/results/file%2Done.mp4?fixture=1"
    result, diagnostics = run(evidence(works=(replace(WORK, exact_output_urls=(LOCAL, second)),)))
    assert not diagnostics
    assert result.file_count == 1
    assert result.allocated_bytes == 4096
    assert STORAGE not in repr(result.public_summary())


@pytest.mark.parametrize("role", ("active_job", "trend", "template", "favorite", "pinned", "saved_media", "image_session", "repeat_source", "generation_input"))
def test_known_protected_edges_include_other_authorized_aliases(role):
    ref = ObservedReference("https://media.example.test/uploads/" + STORAGE, role, "new", CUTOFF_NS)
    result, _ = run(evidence(refs=(ref,)))
    assert not result.groups
    assert result.public_summary()["excluded_groups"] == {"protected_or_unknown_reference": 1}


def test_published_work_requires_latest_audit_and_cutoff_in_both_times():
    candidate = replace(WORK, published=True, ever_published=True)
    no_audit, diagnostic = run(evidence(works=(candidate,)))
    assert not no_audit.groups and diagnostic == {"unknown_latest_publication_time": 1}
    republished, _ = run(evidence(works=(replace(candidate, verified_published_ns=CUTOFF_NS),)))
    assert not republished.groups
    terminal, _ = run(evidence(works=(replace(candidate, verified_published_ns=OLD),)))
    assert terminal.file_count == 1
    assert tuple(sorted(link.kind for link in terminal.groups[0].assets[0].links)) == ("own_feed", "own_history")


def test_unknown_age_new_work_and_cloud_remote_do_not_enter_cohort():
    new = replace(WORK, finished_ns=CUTOFF_NS)
    assert not run(evidence(works=(new,)))[0].groups
    no_completion = replace(WORK, finished_ns=None)
    assert run(evidence(works=(no_completion,)))[1] == {"unverified_terminal_completion": 1}
    mixed = replace(WORK, exact_output_urls=(LOCAL, EXPLICIT_REMOTE))
    assert run(evidence(works=(mixed,)))[1] == {"partial_remote_or_unrecognized_output": 1}
    assert run(evidence(works=(replace(WORK, write_provenance=frozenset()),)))[1] == {"incomplete_server_write_provenance": 1}


def test_newer_other_work_protects_shared_blob_even_if_not_a_candidate():
    active = replace(WORK, identifier="new-active-job", finished_ns=None, terminal_success=False)
    plan, diagnostics = run(evidence(works=(WORK, active)))
    assert not plan.groups
    assert diagnostics["another_work_uses_same_output"] == 1


def test_unknown_reference_and_incomplete_graph_fail_closed():
    with pytest.raises(UnsafeRetention, match="graph"):
        run(evidence(sources=REQUIRED_SOURCES - {"legacy_and_client_consumers"}))
    with pytest.raises(UnsafeRetention, match="ambiguous"):
        run(evidence(refs=(ObservedReference(EXPLICIT_REMOTE, "unknown", "recent", None),)))
    assert normalized_local_key(EXPLICIT_REMOTE, ALIASES) is None


def test_local_owner_and_mount_not_inferred_from_url():
    foreign = replace(FILE, project="other-project")
    assert run(evidence(files=(foreign,)))[1] == {"unknown_or_foreign_asset_owner": 1}
    result, _ = run(evidence(files=(replace(FILE, mount_id=77),)))
    assert not result.groups


def test_hidden_work_keeps_latest_publication_gate_and_conflicting_evidence_fails():
    hidden_recent = replace(WORK, ever_published=True, verified_published_ns=CUTOFF_NS)
    result, _ = run(evidence(works=(hidden_recent,)))
    assert not result.groups
    for work in (
        replace(WORK, published=True),
        replace(WORK, verified_published_ns=OLD),
        replace(WORK, ever_published=True, verified_published_ns=OLD - 1),
    ):
        result, diagnostics = run(evidence(works=(work,)))
        assert not result.groups and diagnostics == {"contradictory_publication_history": 1}
    unknown = replace(WORK, ever_published=None)
    assert run(evidence(works=(unknown,)))[1] == {"unknown_latest_publication_time": 1}


def test_ambiguous_other_work_fails_graph_even_when_not_eligible():
    unknown = replace(
        WORK, identifier="other-new-job", terminal_success=False,
        exact_output_urls=("https://unverified-alias.example.test/uploads/" + STORAGE,),
    )
    with pytest.raises(UnsafeRetention, match="ambiguous output URL"):
        run(evidence(works=(WORK, unknown)))
    external = replace(unknown, exact_output_urls=(EXPLICIT_REMOTE,))
    assert run(evidence(works=(WORK, external)))[0].file_count == 1
