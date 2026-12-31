"""Direct one-image ticket preparation only; no generation or live wiring.

The authenticated supplier ticket is authoritative only for the two URLs and
expiry. No upload receipt/status API is documented. Store the read ticket
privately before the single PUT; an unknown outcome is resolved by GET only.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote_to_bytes, urlsplit

import httpx

PROVIDER_ORIGIN = "https://api.xn--e1aikcel5c5a.online"
PROVIDER_HOST = urlsplit(PROVIDER_ORIGIN).hostname
POLICY = "neironych-one-image-ticket-v1"
PUBLIC_MIME = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif", "image/bmp"})
PRODUCTS = {"happywan": "happywan", "bytedance/seedance-2-5": "seedance-2.5"}
MIN_READ_LIFETIME = timedelta(minutes=125)
MIN_WRITE_LIFETIME = timedelta(seconds=60)
MAX_TICKET_BYTES = 16 * 1024
MAX_RECORD_BYTES = 24 * 1024
CHUNK = 64 * 1024
TOTAL_TIMEOUT = 45
TIMEOUT = {"connect": 5.0, "read": 15.0, "write": 15.0, "pool": 5.0}
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
SHA256 = re.compile(r"[0-9a-f]{64}")
_TRANSLATION = tuple(
    ipaddress.ip_network(x)
    for x in (
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "2002::/16",
        "2001::/32",
        "::/96",
        "192.0.0.0/24",
        "192.88.99.0/24",
    )
)


class PreparationRejected(RuntimeError):
    """Definitive no-paid preparation rejection; no retry or provider submission."""


class PreparationUnknown(RuntimeError):
    """Unknown ticket/PUT/GET; hold and recover with GET only if read record exists."""


def now():
    return datetime.now(timezone.utc)


def canonical_hash(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _utc(value):
    try:
        if type(value) is int:
            return datetime.fromtimestamp(value, timezone.utc)
        if isinstance(value, str) and len(value) <= 64:
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if date.tzinfo is not None:
                return date.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    raise PreparationRejected("invalid_ticket_expiry")


def _host(host):
    if (
        not isinstance(host, str)
        or len(host) > 253
        or not host.isascii()
        or host != host.lower()
        or host.endswith(".")
        or len(host.split(".")) < 2
        or not all(HOST_LABEL.fullmatch(label) for label in host.split("."))
    ):
        raise PreparationRejected("invalid_storage_host")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    raise PreparationRejected("ip_storage_host_forbidden")


def _storage_url(value, hosts):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 8192
        or not value.isascii()
        or any(ord(char) <= 32 or ord(char) == 127 for char in value)
        or "\\" in value
    ):
        raise PreparationRejected("invalid_storage_url")
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or parsed.username
            or parsed.password
            or parsed.fragment
            or parsed.port is not None
            and parsed.port != 443
            or not parsed.path.startswith("/")
            or _host(parsed.hostname) not in hosts
            or parsed.netloc not in (parsed.hostname, parsed.hostname + ":443")
            or str(httpx.URL(value)) != value
        ):
            raise PreparationRejected("invalid_storage_url")
    except (ValueError, httpx.InvalidURL):
        raise PreparationRejected("invalid_storage_url") from None
    return value


def _public_address(value):
    if "%" in value:
        return False
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    return bool(
        ip.is_global
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_loopback
        and not ip.is_link_local
        and not getattr(ip, "is_site_local", False)
        and not getattr(ip, "ipv4_mapped", None)
        and not any(ip in network for network in _TRANSLATION)
    )


async def resolve_public_host(host):
    infos = await asyncio.wait_for(
        asyncio.to_thread(socket.getaddrinfo, host, 443, type=socket.SOCK_STREAM), 5
    )
    return list(dict.fromkeys(info[4][0] for info in infos))


def default_transport():
    return httpx.AsyncHTTPTransport(
        trust_env=False,
        retries=0,
        verify=True,
        limits=httpx.Limits(max_connections=2, max_keepalive_connections=0),
    )


class PinnedHTTPS:
    """Direct transport calls avoid httpx request INFO logs containing ticket URLs.

    All DNS answers must be public, connect to exactly one validated address,
    preserve original Host and TLS SNI and never follow a redirect. No proxies.
    """

    def __init__(self, *, resolver=resolve_public_host, transport_factory=default_transport):
        self.resolver = resolver
        self.transport_factory = transport_factory

    async def request(self, method, url, *, allowed_hosts, headers, content=None, consume):
        _storage_url(url, allowed_hosts)
        parsed = urlsplit(url)
        try:
            addresses = await asyncio.wait_for(self.resolver(parsed.hostname), 5)
            if (
                not isinstance(addresses, (list, tuple))
                or not addresses
                or len(addresses) > 64
                or not all(
                    isinstance(address, str) and _public_address(address) for address in addresses
                )
            ):
                raise PreparationRejected("non_public_dns")
            original = httpx.URL(url)
            request = httpx.Request(
                method,
                original.copy_with(host=addresses[0]),
                content=content,
                headers={**headers, "Host": parsed.netloc},
                extensions={"sni_hostname": parsed.hostname, "timeout": TIMEOUT.copy()},
            )
            if request.url.raw_path != original.raw_path or "transfer-encoding" in request.headers:
                raise PreparationRejected("signed_url_changed")
            async with self.transport_factory() as transport:
                response = await transport.handle_async_request(request)
                try:
                    if 300 <= response.status_code < 400:
                        raise PreparationRejected("redirect_forbidden")
                    return await consume(response)
                finally:
                    await response.aclose()
        except PreparationRejected:
            raise
        except (httpx.HTTPError, OSError, TimeoutError, ValueError):
            raise PreparationUnknown("transport_unknown") from None


def _uuid(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError
        return value
    except (TypeError, ValueError):
        raise PreparationRejected("invalid_preparation_identity") from None


def _strict_json(raw):
    def pairs(items):
        values = dict(items)
        if len(values) != len(items):
            raise ValueError("duplicate key")
        return values

    try:
        data = json.loads(raw, object_pairs_hook=pairs)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, UnicodeError):
        raise PreparationRejected("invalid_ticket_json") from None


async def _body(response, maximum):
    if response.headers.get("content-encoding", "identity") != "identity":
        raise PreparationRejected("unexpected_content_encoding")
    declared = response.headers.get("content-length")
    if declared is not None and (not declared.isdecimal() or not 0 < int(declared) <= maximum):
        raise PreparationRejected("invalid_content_length")
    result = bytearray()
    async for chunk in response.aiter_raw(chunk_size=CHUNK):
        result.extend(chunk)
        if len(result) > maximum:
            raise PreparationRejected("oversized_response")
    if not result or (declared is not None and len(result) != int(declared)):
        raise PreparationRejected("truncated_response")
    return bytes(result)


def _root(path, other_roots):
    path = Path(path)
    if (
        not path.is_absolute()
        or path.resolve() != path
        or not path.is_dir()
        or stat.S_IMODE(path.stat().st_mode) != 0o700
        or path.stat().st_uid != os.geteuid()
        or not os.access(path, os.W_OK | os.X_OK)
        or any(
            path.is_relative_to(Path(p).resolve()) or Path(p).resolve().is_relative_to(path)
            for p in other_roots
        )
    ):
        raise PreparationRejected("private_ticket_root_required")
    return path


class TicketVault:
    """Private immutable read-only record; no write URL persisted, no DB secret."""

    def __init__(self, path, *, other_roots):
        self.root = _root(path, other_roots)
        self.other_roots = tuple(other_roots)
        info = self.root.stat()
        self.identity = (info.st_dev, info.st_ino)

    @contextmanager
    def _fd(self):
        fd = os.open(
            _root(self.root, self.other_roots), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        try:
            info = os.fstat(fd)
            if (
                stat.S_IMODE(info.st_mode) != 0o700
                or info.st_uid != os.geteuid()
                or (info.st_dev, info.st_ino) != self.identity
            ):
                raise PreparationRejected("private_ticket_root_changed")
            yield fd
        finally:
            os.close(fd)

    def _store_once(self, name, record):
        data = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
        if not 0 < len(data) <= MAX_RECORD_BYTES:
            raise PreparationRejected("private_ticket_record_too_large")
        with self._fd() as directory:
            tmp = "tmp-" + uuid.uuid4().hex
            created = False
            try:
                fd = os.open(
                    tmp,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory,
                )
                created = True
                with os.fdopen(fd, "wb") as file:
                    file.write(data)
                    file.flush()
                    os.fsync(file.fileno())
                # Never replace/reuse a ticket even if a duplicate worker exists.
                os.link(
                    tmp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False
                )
                os.fsync(directory)
            except FileExistsError:
                raise PreparationUnknown("read_ticket_already_exists") from None
            finally:
                if created:
                    try:
                        os.unlink(tmp, dir_fd=directory)
                    except FileNotFoundError:
                        pass
                    os.fsync(directory)
        return canonical_hash(record)

    def _load(self, name):
        with self._fd() as directory:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_uid != os.geteuid()
                    or info.st_nlink != 1
                    or not 0 < info.st_size <= MAX_RECORD_BYTES
                ):
                    raise PreparationRejected("private_ticket_record_invalid")
                raw = file.read(MAX_RECORD_BYTES + 1)
        if len(raw) != info.st_size:
            raise PreparationRejected("private_ticket_record_invalid")
        return _strict_json(raw)

    def begin_once(self, preparation_id, manifest):
        # Durable before ticket POST, even if response disappears before read URL is known.
        return self._store_once(_uuid(preparation_id) + ".attempt", manifest)

    def verify_attempt(self, preparation_id, manifest):
        if self._load(_uuid(preparation_id) + ".attempt") != manifest:
            raise PreparationRejected("ticket_attempt_mismatch")

    @staticmethod
    def _object_pointer(url):
        decoded = unquote_to_bytes(urlsplit(url).path)
        if (
            b"\x00" in decoded
            or b"\\" in decoded
            or b"%" in decoded
            or any(segment in (b".", b"..") for segment in decoded.split(b"/"))
        ):
            raise PreparationRejected("storage_object_identity_unproven")
        # Conservative across all approved hosts and equivalent percent/slash encoding.
        path = b"/" + b"/".join(segment for segment in decoded.split(b"/") if segment)
        if path == b"/":
            raise PreparationRejected("storage_object_identity_unproven")
        return hashlib.sha256(path).hexdigest()

    def reserve_objects(self, preparation_id, manifest, put, read):
        self.verify_attempt(preparation_id, manifest)
        # Query is authorization, not object identity. Require unique decoded path
        # across preparation IDs with this private vault; no reusing provider objects.
        pointers = sorted({self._object_pointer(put), self._object_pointer(read)})
        for pointer in pointers:
            try:
                self._store_once(
                    "object-" + pointer,
                    {"preparation_id": preparation_id, "manifest_hash": canonical_hash(manifest)},
                )
            except PreparationUnknown:
                raise PreparationRejected("storage_object_reuse") from None
        return pointers

    def verify_objects(self, preparation_id, manifest, record):
        pointers = record.get("object_pointers")
        if (
            not isinstance(pointers, list)
            or not 1 <= len(pointers) <= 2
            or any(not isinstance(x, str) or not SHA256.fullmatch(x) for x in pointers)
            or pointers != sorted(set(pointers))
            or self._object_pointer(record["read_url"]) not in pointers
        ):
            raise PreparationRejected("storage_object_proof_invalid")
        for pointer in pointers:
            if self._load("object-" + pointer) != {
                "preparation_id": preparation_id,
                "manifest_hash": canonical_hash(manifest),
            }:
                raise PreparationRejected("storage_object_proof_invalid")

    def store_once(self, preparation_id, record):
        return self._store_once(_uuid(preparation_id) + ".json", record)

    def load(self, preparation_id):
        return self._load(_uuid(preparation_id) + ".json")


class NeironychImagePreparation:
    """Real contract adapter, only construct explicitly in scoped prep-only runtime."""

    def __init__(self, *, origin, api_key, storage_hosts, vault, max_bytes, transport=None):
        if (
            origin != PROVIDER_ORIGIN
            or not isinstance(api_key, str)
            or not api_key
            or api_key != api_key.strip()
        ):
            raise PreparationRejected("provider_origin_or_credential_unavailable")
        if not isinstance(storage_hosts, (list, tuple)) or not 1 <= len(storage_hosts) <= 16:
            raise PreparationRejected("reviewed_storage_allowlist_required")
        hosts = frozenset(_host(host) for host in storage_hosts)
        if len(hosts) != len(storage_hosts) or PROVIDER_HOST in hosts:
            raise PreparationRejected("invalid_storage_allowlist")
        if type(max_bytes) is not int or max_bytes <= 0 or max_bytes > 100 * 1024**2:
            raise PreparationRejected("invalid_reference_byte_budget")
        self.hosts, self.vault, self.max_bytes = hosts, vault, max_bytes
        if any(ord(c) < 33 or ord(c) > 126 for c in api_key):
            raise PreparationRejected("provider_origin_or_credential_unavailable")
        self._api_key = api_key
        self.transport = transport or PinnedHTTPS()
        # Hash only, never raw credential or ticket in DB. Any scope/root change holds old receipt.
        self.scope = self.config_scope(
            origin, api_key, hosts, str(vault.root), max_bytes, vault.identity
        )

    @staticmethod
    def config_scope(origin, api_key, hosts, root, max_bytes, root_identity):
        return "real-v1:" + canonical_hash(
            {
                "origin": origin,
                "credential": hashlib.sha256(api_key.encode()).hexdigest(),
                "hosts": sorted(hosts),
                "root": str(root),
                "root_identity": list(root_identity),
                "max_bytes": max_bytes,
            }
        )

    def _manifest(self, preparation_id, descriptor, model):
        if (
            model not in PRODUCTS
            or descriptor.get("kind") != "image"
            or descriptor.get("mime") not in PUBLIC_MIME
            or type(descriptor.get("size_bytes")) is not int
            or not 0 < descriptor["size_bytes"] <= self.max_bytes
            or not isinstance(descriptor.get("sha256"), str)
            or not SHA256.fullmatch(descriptor["sha256"])
            or not isinstance(descriptor.get("owner_binding"), str)
            or not SHA256.fullmatch(descriptor["owner_binding"])
        ):
            raise PreparationRejected("invalid_reference_manifest")
        return {
            "policy": POLICY,
            "scope": self.scope,
            "preparation_id": _uuid(preparation_id),
            "model": model,
            "media_id": _uuid(descriptor["media_id"]),
            "owner_binding": descriptor["owner_binding"],
            "mime": descriptor["mime"],
            "size_bytes": descriptor["size_bytes"],
            "sha256": descriptor["sha256"],
        }

    async def _ticket(self, manifest):
        async def consume(response):
            if response.status_code != 201:
                if response.status_code in {400, 401, 403, 404, 415, 422}:
                    raise PreparationRejected("ticket_rejected")
                raise PreparationUnknown("ticket_unknown")
            if (
                response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                != "application/json"
            ):
                raise PreparationRejected("invalid_ticket_content_type")
            return _strict_json(await _body(response, MAX_TICKET_BYTES))

        payload = {
            "model": PRODUCTS[manifest["model"]],
            "type": "image",
            "content_type": manifest["mime"],
            "size_bytes": manifest["size_bytes"],
        }
        return await self.transport.request(
            "POST",
            PROVIDER_ORIGIN + "/v1/media/uploads",
            allowed_hosts={PROVIDER_HOST},
            headers={
                "Authorization": "Bearer " + self._api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
            content=json.dumps(payload, separators=(",", ":")).encode(),
            consume=consume,
        )

    def _ticket_record(self, manifest, ticket):
        if set(ticket) != {"upload_url", "media_url", "upload_expires_at", "expires_at"}:
            raise PreparationRejected("invalid_ticket_fields")
        put = _storage_url(ticket["upload_url"], self.hosts)
        read = _storage_url(ticket["media_url"], self.hosts)
        issued, write_expiry, read_expiry = (
            now(),
            _utc(ticket["upload_expires_at"]),
            _utc(ticket["expires_at"]),
        )
        if (
            put == read
            or write_expiry < issued + MIN_WRITE_LIFETIME
            or read_expiry < issued + MIN_READ_LIFETIME
            or write_expiry >= read_expiry
        ):
            raise PreparationRejected("unsafe_ticket_expiry")
        return put, {
            **manifest,
            "read_url": read,
            "ticket_issued_at": issued.isoformat(),
            "upload_expires_at": write_expiry.isoformat(),
            "expires_at": read_expiry.isoformat(),
        }

    def _validate_record(self, manifest, record):
        if set(record) != set(manifest) | {
            "read_url",
            "ticket_issued_at",
            "upload_expires_at",
            "expires_at",
            "object_pointers",
        } or any(record[k] != v for k, v in manifest.items()):
            raise PreparationRejected("ticket_manifest_mismatch")
        _storage_url(record["read_url"], self.hosts)
        self.vault.verify_objects(manifest["preparation_id"], manifest, record)
        issued, write_expiry, expires = (
            _utc(record[k]) for k in ("ticket_issued_at", "upload_expires_at", "expires_at")
        )
        if (
            issued > now()
            or write_expiry < issued + MIN_WRITE_LIFETIME
            or expires < now() + MIN_READ_LIFETIME
            or write_expiry >= expires
        ):
            raise PreparationRejected("private_ticket_expired")
        return record

    async def _verify_original(self, manifest, file):
        file.seek(0)
        digest, size = hashlib.sha256(), 0
        while chunk := await asyncio.to_thread(file.read, CHUNK):
            size += len(chunk)
            if size > manifest["size_bytes"]:
                raise PreparationRejected("reference_integrity_failed")
            digest.update(chunk)
        if size != manifest["size_bytes"] or digest.hexdigest() != manifest["sha256"]:
            raise PreparationRejected("reference_integrity_failed")
        file.seek(0)

    async def _upload(self, put, manifest, record, file):
        if _utc(record["upload_expires_at"]) < now() + MIN_WRITE_LIFETIME:
            raise PreparationRejected("write_ticket_expired")

        async def chunks():
            digest, size = hashlib.sha256(), 0
            while chunk := await asyncio.to_thread(file.read, CHUNK):
                size += len(chunk)
                if size > manifest["size_bytes"]:
                    raise PreparationRejected("reference_integrity_failed")
                digest.update(chunk)
                yield chunk
            if size != manifest["size_bytes"] or digest.hexdigest() != manifest["sha256"]:
                raise PreparationRejected("reference_integrity_failed")

        async def consume(response):
            if response.status_code not in {200, 201, 204}:
                raise PreparationUnknown("write_outcome_unknown")

        await self.transport.request(
            "PUT",
            put,
            allowed_hosts=self.hosts,
            headers={
                "Content-Type": manifest["mime"],
                "Content-Length": str(manifest["size_bytes"]),
                "Accept-Encoding": "identity",
            },
            content=chunks(),
            consume=consume,
        )

    async def _verify_read(self, manifest, record):
        self._validate_record(manifest, record)

        async def consume(response):
            if response.status_code != 200:
                raise PreparationUnknown("read_outcome_unknown")
            if response.headers.get("content-encoding", "identity") != "identity":
                raise PreparationRejected("unexpected_read_encoding")
            if (
                response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                != manifest["mime"]
            ):
                raise PreparationRejected("read_mime_mismatch")
            length = response.headers.get("content-length")
            if length != str(manifest["size_bytes"]):
                raise PreparationRejected("read_length_mismatch")
            digest, size = hashlib.sha256(), 0
            async for chunk in response.aiter_raw(chunk_size=CHUNK):
                size += len(chunk)
                if size > manifest["size_bytes"]:
                    raise PreparationRejected("read_length_mismatch")
                digest.update(chunk)
            if size != manifest["size_bytes"] or digest.hexdigest() != manifest["sha256"]:
                raise PreparationRejected("read_digest_mismatch")

        await self.transport.request(
            "GET",
            record["read_url"],
            allowed_hosts=self.hosts,
            headers={"Accept-Encoding": "identity"},
            consume=consume,
        )
        self._validate_record(manifest, record)
        return {
            **manifest,
            "ticket_hash": canonical_hash(record),
            "verified_at": now().isoformat(),
            "ticket_issued_at": record["ticket_issued_at"],
            "upload_expires_at": record["upload_expires_at"],
            "expires_at": record["expires_at"],
        }

    async def prepare(self, preparation_id, descriptor, model, file):
        manifest = self._manifest(preparation_id, descriptor, model)
        async with asyncio.timeout(TOTAL_TIMEOUT):
            await self._verify_original(manifest, file)
            await asyncio.to_thread(self.vault.begin_once, preparation_id, manifest)
            ticket = await self._ticket(manifest)
            put, record = self._ticket_record(manifest, ticket)
            record["object_pointers"] = await asyncio.to_thread(
                self.vault.reserve_objects, preparation_id, manifest, put, record["read_url"]
            )
            await asyncio.to_thread(self.vault.store_once, preparation_id, record)
            await self._upload(put, manifest, record, file)
            return await self._verify_read(manifest, record)

    async def observe(self, preparation_id, descriptor, model):
        manifest = self._manifest(preparation_id, descriptor, model)
        async with asyncio.timeout(TOTAL_TIMEOUT):
            try:
                await asyncio.to_thread(self.vault.verify_attempt, preparation_id, manifest)
                record = await asyncio.to_thread(self.vault.load, preparation_id)
            except FileNotFoundError:
                return None  # ticket outcome itself unknown: no replay/second allocation
            return await self._verify_read(manifest, record)

    def verify_receipt(self, preparation_id, descriptor, model, proof, created_at):
        manifest = self._manifest(preparation_id, descriptor, model)
        if (
            not isinstance(proof, dict)
            or set(proof)
            != set(manifest)
            | {"ticket_hash", "verified_at", "ticket_issued_at", "upload_expires_at", "expires_at"}
            or any(proof[k] != v for k, v in manifest.items())
        ):
            raise PreparationRejected("proof_manifest_mismatch")
        self.vault.verify_attempt(preparation_id, manifest)
        record = self._validate_record(manifest, self.vault.load(preparation_id))
        if (
            proof["ticket_hash"] != canonical_hash(record)
            or any(
                proof[k] != record[k]
                for k in ("ticket_issued_at", "upload_expires_at", "expires_at")
            )
            or not created_at
            <= _utc(record["ticket_issued_at"])
            <= _utc(proof["verified_at"])
            <= now()
        ):
            raise PreparationRejected("proof_record_mismatch")
        return proof
