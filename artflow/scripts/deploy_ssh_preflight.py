"""Fail closed before uploading a deployment script; never print secret values."""

import ipaddress
import os
import re
import socket
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

HOST_SOURCES = {"LENA_HOST", "DEPLOY_HOST"}
PORT_SOURCES = {"DEPLOY_PORT", "LENA_PORT", "default"}


def fail(code: str, message: str) -> int:
    print(f"::error::{code}: {message}")
    return 1


def valid_host(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return "%" not in host
    except ValueError:
        return bool(
            len(host) <= 253
            and all(
                re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                for label in host.rstrip(".").split(".")
            )
        )


def preflight(env: Mapping[str, str], known_hosts: Path) -> int:
    host_source = env.get("DEPLOY_HOST_SOURCE", "")
    port_source = env.get("DEPLOY_PORT_SOURCE", "")
    print("SSH host source: " + (host_source if host_source in HOST_SOURCES else "unknown"))
    print("SSH port source: " + (port_source if port_source in PORT_SOURCES else "unknown"))
    if env.get("DEPLOY_HOST_CONFLICT") == "true":
        return fail("HOST_SECRET_CONFLICT", "Reconcile LENA_HOST and DEPLOY_HOST in production.")
    host = env.get("DEPLOY_HOST", "")
    raw_port = env.get("DEPLOY_PORT", "")
    if not valid_host(host):
        return fail("INVALID_HOST", "Use a single IP address or hostname in the effective secret.")
    if not (raw_port.isascii() and raw_port.isdigit() and len(raw_port) <= 5):
        return fail("INVALID_PORT", "Set the effective SSH port to an integer from 1 to 65535.")
    port = int(raw_port)
    if not 1 <= port <= 65535:
        return fail("INVALID_PORT", "Set the effective SSH port to an integer from 1 to 65535.")
    if not known_hosts.is_file() or known_hosts.stat().st_size == 0:
        return fail("KNOWN_HOSTS_MISSING", "Provide independently verified DEPLOY_KNOWN_HOSTS.")
    lookup = host if port == 22 else f"[{host}]:{port}"
    try:
        match = subprocess.run(
            ["ssh-keygen", "-F", lookup, "-f", str(known_hosts)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return fail("KNOWN_HOST_CHECK_FAILED", "Could not check the pinned host entry.")
    if match.returncode != 0:
        return fail("KNOWN_HOST_MISMATCH", "Pinned known_hosts has no entry for the effective target and port.")
    print("KNOWN_HOST_MATCH: entry present; SSH must still verify the live host key.")
    try:
        with socket.create_connection((host, port), timeout=5):
            pass
    except socket.gaierror:
        return fail("DNS_FAILED", "Runner could not resolve the configured SSH target.")
    except TimeoutError:
        return fail("TCP_TIMEOUT", "Runner could not reach the configured target; check route and upstream ACLs.")
    except ConnectionRefusedError:
        return fail("TCP_REFUSED", "Target refused the connection; check the listener and port.")
    except OSError:
        return fail("TCP_UNREACHABLE", "Runner network connection failed; check routing and firewall.")
    print("TCP_REACHABLE: network preflight passed; authenticated SSH is still required.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(fail("PREFLIGHT_USAGE", "Pass the known_hosts path."))
    sys.exit(preflight(os.environ, Path(sys.argv[1])))
