# Canonical private AV media transfer pilot, metadata v2

This extends the existing signed canonical media upload protocol, not generation, public sharing, provider transport, or MAX client activation. It preserves original bytes and SHA256. Existing image request/response fields and behavior are unchanged. No migration or runtime is deployed by this draft.

## Contract

`POST /internal/v1/media/uploads` accepts the existing request key, SHA256, exact byte length and declared MIME, now `kind: image|video|audio`. AV starts require existing link/media subject gate plus `APIX_CANONICAL_MEDIA_VIDEO_ENABLED` or `APIX_CANONICAL_MEDIA_AUDIO_ENABLED` (both false by default) and explicitly injected AV-capable storage. Same 2 MiB maximum signed sequential chunk protocol, 256-chunk ceiling, bounded operator-configured quota, finite expiry; no arbitrary URL or rewrites. Every status, chunk pre-body and attach, commit, media metadata and download rechecks current owner, identity and kind gate. Unknown or revoked kind/owner yields generic 404, malformed upload or media 422, runtime unavailable 503. Byte-verified complete replay and dedup remain scoped to canonical owner; the same digest under another owner yields independent opaque ID, with no cross-owner oracle.

Complete AV `media` view: `{media_id, kind, mime, size_bytes, sha256, width, height, duration_ms, metadata_version:2}`. Width/height are positive decoded dimensions for video, null for audio. Duration is positive integer milliseconds rounded upward from finite probed container duration; not a provider billing duration. Image view remains exact original seven fields, no new metadata fields. No raw tags, paths or arbitrary URLs. Only dedicated future reviewed generation contracts may opt into AV refs; existing private photo edit resolver still accepts image-only.

## Probe boundary

Already-open verified regular file descriptor only, seekable ffprobe `fd:` with protocol whitelist `fd` and strict fixed demuxer whitelist (ISO BMFF MP4/QuickTime/M4A, WAV/MP3/FLAC, Ogg/Opus and WebM with strict bounded EBML DocType and codec checks). No shell, external files, HTTP, manifests, arbitrary argument, playlist or metadata tags. ffprobe subprocess fixed args/minimal environment, 3s CPU, <=768MiB address space, 64KiB output, 32 file descriptor limit, no core, <=10s wall, per-runtime duration/pixel limit; no decoder/transcode output. Actual synthetic MP4/MOV/WAV/MP3/FLAC/M4A/Ogg-Opus/audio-WebM/video-WebM tested; ordinary Matroska rejected. Other AV containers and unverified demuxers stay disabled pending exact review; no extension-based transformation. Probe metadata is descriptive; not a claim every encoded packet is valid or safe for every provider. Runtime is absent on default deployment: the production FFmpeg version/capability and stricter process isolation must be established before AV activation.

## Migration and rollback

073 adds nullable duration_ms, version default1 and replaces image-only constraints with strict per-kind metadata constraints. Old image rows retain dimensions/version1 and no duration. Audio requires null dimensions; video requires positive dimensions and v2 duration. Guarded downgrade refuses if any AV object or upload exists, preserving evidence and bytes; disable flags rather than delete. Existing 071 owner/digest, ticket, chunks and receipt semantics retained. No paid calls, no real data, no production changes in synthetic tests.

## Explicit staging runtime configuration (default unavailable)

The runtime constructor now accepts an independently provisioned **existing** persistent private volume. It never creates or mounts the root. The operator must supply an absolute no-symlink root, owned by the application effective UID, exact mode0700 and writable/searchable, outside all public upload, webapp, landing, prompt-asset and GPT candidate roots (neither containing nor contained by them). Use an explicit persistent mount, not ephemeral container storage; the constructor validates filesystem security, not deployment durability. Each storage operation verifies root device/inode/UID/mode and no-follow child directories.

Defaults remain blank and all feature flags OFF. Staging-only example (values are operational quotas to review against actual disk, not defaults or a rollout command):

```dotenv
APIX_CANONICAL_MEDIA_PRIVATE_ROOT=/path/to/preprovisioned/private-volume
APIX_CANONICAL_MEDIA_LIMITS={"max_pixels":16777216,"min_free_bytes":1073741824,"chunk_bytes":2097152,"max_object_bytes":134217728,"max_active_owner":3,"max_active_global":20,"max_reserved_bytes":1073741824,"max_owner_bytes":536870912,"ttl_seconds":900,"chunk_timeout_seconds":30,"av_max_pixels":16777216,"av_max_duration_ms":600000,"av_timeout_seconds":5}
```

Explicit existing `APIX_INTERNAL_LINK_ENABLED`, `APIX_CANONICAL_MEDIA_ENABLED`, signed keys and permitted MAX subject list are also required; video/audio flags separately required. Missing/malformed JSON (duplicate/unknown fields, non-integer or out-of-range values) or unsafe/missing root yields runtime unavailable (503 on otherwise authorized routes), not an application startup crash. Photo-only configuration may omit all three AV limits when AV flags are OFF. If one AV flag is ON, all three AV limits and fixed ffprobe/prlimit fd + reviewed demuxer capability checks are required; unsupported capability fails closed. No activation or provider call is part of this draft. Private NB2 edit runtime remains unavailable until independently proven upstream durable multipart result retrieval.
