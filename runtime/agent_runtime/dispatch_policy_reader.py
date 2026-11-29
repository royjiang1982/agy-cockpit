"""Read the local dispatch policy without depending on its producer."""
import stat
import threading
from typing import Optional

from .policy_contract import resolve_policy_path, strict_json_loads

_LOCK = threading.Lock()
_CACHE = None


def _read_policy():
    global _CACHE
    with _LOCK:
        try:
            path = resolve_policy_path()
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                _CACHE = None
                return {}
            key = (path, info.st_mtime_ns, info.st_size)
            if _CACHE is not None and _CACHE[0] == key:
                return _CACHE[1]
            raw = path.read_bytes()
        except (OSError, RuntimeError, ValueError):
            _CACHE = None
            return {}
        try:
            doc = strict_json_loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            doc = {}
        version = doc.get("schema_version") if isinstance(doc, dict) else None
        if type(version) is not int or version != 1 or ("enabled" in doc and doc["enabled"] is not True):
            doc = {}
        _CACHE = (key, doc)
        return doc


def read_codex_fast() -> Optional[bool]:
    """Return the specified preference, or None to preserve the CLI default."""
    value = _read_policy().get("codex_fast")
    return value if isinstance(value, bool) else None
