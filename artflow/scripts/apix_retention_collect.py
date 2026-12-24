"""Pure, fixture-complete reference collector for a bounded APIX cohort.

No production data adapters, URL fetches, filesystem traversal, or writes.
A caller may pass a closed graph only after every named source is verified.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from urllib.parse import unquote, urlsplit

from scripts.apix_retention_plan import (
    AGE_SOURCE,
    Asset,
    Group,
    Link,
    Snapshot,
    UnsafeRetention,
    _safe_key,
)

REQUIRED_SOURCES = frozenset({
    "generation_results", "generation_inputs", "generation_lineage",
    "feed_publish_audit", "trend_revisions", "published_recipe_assets",
    "saved_media_and_favorites", "active_claims_and_worker_leases", "image_sessions",
    "saved_voices", "registered_uploads", "legacy_and_client_consumers",
})
KNOWN_ROLE = frozenset({
    "generation_input", "active_job", "trend", "template", "favorite",
    "pinned", "saved_media", "image_session", "voice", "repeat_source",
    "derived_dependency", "upload_owner", "unknown",
})


@dataclass(frozen=True)
class LocalAliases:
    # Each pair is exact validated HTTPS authority and local Nginx path prefix.
    rules: tuple[tuple[str, str], ...]
    relative_prefixes: tuple[str, ...]
    # Positive storage classification, never inferred from an unknown hostname.
    verified_external_authorities: frozenset[str] = frozenset()


def normalized_local_key(value: str, aliases: LocalAliases) -> str | None:
    try:
        parts = urlsplit(value)
        if parts.scheme or parts.netloc:
            if parts.scheme != "https" or not parts.netloc or parts.username or parts.password:
                return None
            prefixes = tuple(p for h, p in aliases.rules if h.lower() == parts.netloc.lower())
        else:
            prefixes = aliases.relative_prefixes
        if not parts.path.startswith("/"):
            return None
        path = unquote(parts.path, errors="strict")
    except (ValueError, UnicodeError):
        return None
    for prefix in sorted(set(prefixes), key=len, reverse=True):
        if prefix == "/" or not prefix.endswith("/") or not path.startswith(prefix):
            continue
        key = path[len(prefix):]
        if _safe_key(key):
            return key
    return None


def _is_verified_external(value: str, aliases: LocalAliases) -> bool:
    try:
        parts = urlsplit(value)
        authority = parts.netloc.lower()
        return (
            parts.scheme == "https" and bool(parts.hostname)
            and not parts.username and not parts.password
            and authority in aliases.verified_external_authorities
            and all(host.lower() != authority for host, _ in aliases.rules)
        )
    except ValueError:
        return False


@dataclass(frozen=True)
class ObservedWork:
    identifier: str
    finished_ns: int | None
    terminal_success: bool
    published: bool
    # True/False requires authoritatively known lifetime history, not visibility.
    ever_published: bool | None
    # Must represent the latest publication event, not creation or first use.
    verified_published_ns: int | None
    exact_output_urls: tuple[str, ...]
    # Server-owned write event for every complete result, not a path heuristic.
    write_provenance: frozenset[str]


@dataclass(frozen=True)
class ObservedReference:
    url: str
    role: str
    work: str
    event_ns: int | None


@dataclass(frozen=True)
class Evidence:
    exact_source: str
    mount_id: int
    dev: int
    verified_sources: frozenset[str]
    aliases: LocalAliases
    works: tuple[ObservedWork, ...]
    references: tuple[ObservedReference, ...]
    # These are lstat/statx DTOs supplied by a trusted adapter. No path is opened.
    local_files: tuple[Asset, ...]


def collect_terminal_works(evidence: Evidence) -> tuple[Snapshot, dict[str, int]]:
    if evidence.verified_sources != REQUIRED_SOURCES:
        raise UnsafeRetention("reverse-reference graph not verified")
    if len({a.key for a in evidence.local_files}) != len(evidence.local_files):
        raise UnsafeRetention("duplicate local asset observation")
    if len({w.identifier for w in evidence.works}) != len(evidence.works):
        raise UnsafeRetention("duplicate work observation")
    files = {a.key: a for a in evidence.local_files}
    owners = defaultdict(set)
    work_keys = {}
    refs = defaultdict(list)
    exclusions: Counter[str] = Counter()
    groups = []
    # Include owners of recent/nonterminal/ineligible works in the reverse map.
    for work in evidence.works:
        keys = tuple(normalized_local_key(v, evidence.aliases) for v in work.exact_output_urls)
        if any(
            key is None and not _is_verified_external(url, evidence.aliases)
            for key, url in zip(keys, work.exact_output_urls, strict=True)
        ):
            raise UnsafeRetention("ambiguous output URL in reverse graph")
        work_keys[work.identifier] = keys
        for key in keys:
            if key is not None:
                owners[key].add(work.identifier)
    for ref in evidence.references:
        if ref.role not in KNOWN_ROLE:
            raise UnsafeRetention("unclassified reverse-reference role")
        key = normalized_local_key(ref.url, evidence.aliases)
        if key is None:
            # This input type represents potentially local evidence; collector
            # callers may not silently turn an unparsed URL into a non-reference.
            raise UnsafeRetention("ambiguous reverse-reference URL")
        refs[key].append(Link(ref.role, ref.work, ref.event_ns))
    for work in sorted(evidence.works, key=lambda x: x.identifier):
        if not work.terminal_success or work.finished_ns is None:
            exclusions["unverified_terminal_completion"] += 1
            continue
        if work.ever_published is None or (
            work.ever_published and work.verified_published_ns is None
        ):
            exclusions["unknown_latest_publication_time"] += 1
            continue
        if (
            (work.published and not work.ever_published)
            or (not work.ever_published and work.verified_published_ns is not None)
            or (work.verified_published_ns is not None and work.verified_published_ns < work.finished_ns)
        ):
            exclusions["contradictory_publication_history"] += 1
            continue
        keys = work_keys[work.identifier]
        if not keys or any(key is None or key not in files for key in keys):
            exclusions["partial_remote_or_unrecognized_output"] += 1
            continue
        # A mirror may occur twice in the representation; do not double count it.
        keys = tuple(sorted(set(keys)))
        if set(keys) != work.write_provenance:
            exclusions["incomplete_server_write_provenance"] += 1
            continue
        if any(owners[key] != {work.identifier} for key in keys):
            exclusions["another_work_uses_same_output"] += 1
            continue
        history = Link("own_history", work.identifier, work.finished_ns, True)
        kind = "feed" if work.published else "output"
        retire = (history,)
        if work.published:
            retire += (Link("own_feed", work.identifier, work.verified_published_ns, True),)
        origin = max(work.finished_ns, work.verified_published_ns or 0)
        assets = []
        for key in keys:
            file = files[key]
            if file.group != work.identifier or file.project != "apix":
                break
            links = tuple(sorted((*retire, *file.links, *refs[key]), key=repr))
            assets.append(replace(file, kind=kind, age_source=AGE_SOURCE[kind], origin_ns=origin, links=links))
        if len(assets) != len(keys):
            exclusions["unknown_or_foreign_asset_owner"] += 1
            continue
        groups.append(Group(work.identifier, keys, True, tuple(assets)))
    return Snapshot(tuple(groups), evidence.mount_id, evidence.dev, evidence.exact_source, True), dict(exclusions)
