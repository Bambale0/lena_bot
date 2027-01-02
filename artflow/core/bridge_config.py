"""Load only dedicated APIX internal read/link configuration; fail closed."""
import json
import logging
import os
import re
import stat
from dataclasses import dataclass

from pydantic import SecretStr

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BridgeConfig:
    enabled: bool
    all_max: bool
    subjects: tuple[int, ...]
    keys: dict[str, SecretStr]


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def load_bridge_config(path: str) -> BridgeConfig | None:
    try:
        if not os.path.isabs(path):
            raise ValueError("absolute config path required")
        if os.path.islink(path):
            raise ValueError("symlink not allowed")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 8192:
                raise ValueError("private regular config required")
            raw = stream.read(8193)
        if len(raw) > 8192:
            raise ValueError("config too large")
        value = json.loads(raw, object_pairs_hook=_unique_pairs)
        if not isinstance(value, dict) or set(value) != {"enabled", "all_max", "subjects", "keys"}:
            raise ValueError("invalid bridge config")
        if type(value["enabled"]) is not bool or type(value["all_max"]) is not bool:
            raise ValueError("invalid read switches")
        subjects = value["subjects"]
        if not isinstance(subjects, list) or len(subjects) > 16 or any(
            type(item) is not int or not 1 <= item < 2**63 for item in subjects
        ):
            raise ValueError("invalid subjects")
        keys = value["keys"]
        if not isinstance(keys, dict) or not 1 <= len(keys) <= 4 or any(
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key)
            or not isinstance(secret, str)
            or not 32 <= len(secret.encode()) <= 256
            or any(ch in secret for ch in "\r\n")
            for key, secret in keys.items()
        ):
            raise ValueError("invalid HMAC key inventory")
        return BridgeConfig(value["enabled"], value["all_max"], tuple(subjects),
                            {key: SecretStr(secret) for key, secret in keys.items()})
    except FileNotFoundError:
        return None
    except (OSError, ValueError, UnicodeError, RecursionError):
        logger.warning("Dedicated bridge configuration invalid; bridge remains disabled")
        return None
