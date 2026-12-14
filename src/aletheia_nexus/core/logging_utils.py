"""Structured redacted JSONL logging and exception root-cause summarization."""

from __future__ import annotations

import ast
import base64
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from pathlib import Path
from threading import RLock
from typing import Any

import httpx

from aletheia_nexus.core.urls import redact_url_for_record

EVENT_LOG_SCHEMA = "aletheia-nexus/event-log/v1"

_SENSITIVE_EXACT_KEYS = re.compile(
    r"^(?:authorization|proxy-authorization|cookie|cookies|set-cookie|apikey|secret|password|passwd|"
    r"token|signature|sig|credential|credentials|key|"
    r"x[-_]an[-_]preview[-_]token|x[-_]amz[-_]signature|"
    r"x[-_]amz[-_]security[-_]token|x[-_]els[-_]apikey|x[-_]els[-_]insttoken)$",
    re.I,
)
_SENSITIVE_COMPOUND_KEYS = re.compile(
    r"(?:^|[-_])(?:api|secret|access|private|auth|signing|encryption|session)[-_]?key$|"
    r"(?:^|[-_])(?:access|bearer|auth|authorization|inst|refresh|session|security|preview)[-_]?token$|"
    r"(?:^|[-_])(?:secret|password|passwd|cookies?|credential|credentials|signature)$",
    re.I,
)
_COOKIE_DICT_ATTRS = frozenset(
    {
        "domain",
        "path",
        "httponly",
        "samesite",
        "secure",
        "expires",
        "max-age",
        "max_age",
    }
)
_ENV_SECRET_KEY = re.compile(
    r"(?:api[_-]?key|secret|password|cookie|authorization|access[_-]?token|token)",
    re.I,
)
_URL_RE = re.compile(r"(?:https?|socks5h?|socks4a?)://[^\s<>\"'`]+", re.I)
_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(Authorization|Proxy-Authorization|WWW-Authenticate|Set-Cookie|Cookie|X-AN-Preview-Token)\s*:\s*[^\r\n]+"
)
_INLINE_PARAM_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])("
    r"X-Amz-Signature|X-Amz-Security-Token|X-Amz-Credential|X-AN-Preview-Token|"
    r"api[-_]?key|access[-_]?token|bearer[-_]?token|auth[-_]?token|"
    r"secret[-_]?key|secret|password|passwd|cookie|auth|token|sig|key"
    r")\s*=\s*[^\s&;,\]\)\"']+"
)
_PDF_FRAGMENT_RE = re.compile(r"%PDF-[\s\S]*")
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
    r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
    re.I,
)
_DOUBLE_QUOTED_KV_RE = re.compile(
    r'"(?P<key>[A-Za-z0-9_.-]{1,64})"\s*:\s*"(?P<val>(?:\\.|[^"\\])*)"'
)
_SINGLE_QUOTED_KV_RE = re.compile(
    r"'(?P<key>[A-Za-z0-9_.-]{1,64})'\s*:\s*'(?P<val>(?:\\.|[^'\\])*)'"
)
_ESCAPED_QUOTED_KV_RE = re.compile(
    r'\\"(?P<key>[A-Za-z0-9_.-]{1,64})\\"\s*:\s*\\"(?P<val>(?:\\\\.|[^"\\])*)\\"'
)
_TRUNCATED_COOKIES_FALLBACK_RE = re.compile(
    r"""(?i)(["']cookies["']\s*:\s*)\[[\s\S]*?(?:\]|$)"""
)
_STANDALONE_BASIC_RE = re.compile(
    r"\b(Basic)\s+([A-Za-z0-9+/]{8,}={0,2})(?![A-Za-z0-9+/=])",
    re.I,
)
_STANDALONE_BEARER_RE = re.compile(r"\b(Bearer)\s+([A-Za-z0-9._~+/=-]{8,})", re.I)
_JWT_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}$")
_PREFIXED_TOKEN_RE = re.compile(
    r"^(?:sk|pk|rk|ak|ghp|gho|ghu|ghs|ghr|glpat|xox[baprs]|pat|tok|eyJ)[A-Za-z0-9._~+/=-]{5,}$"
)
_BARE_SECRET_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"sk-[A-Za-z0-9_-]{12,}"
    r"|sk_(?:live|test|proj|ant)_[A-Za-z0-9_-]{8,}"
    r"|pk_(?:live|test)_[A-Za-z0-9_-]{8,}"
    r"|rk_(?:live|test)_[A-Za-z0-9_-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9_]{12,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{12,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|xox[baprs]-[0-9A-Za-z-]{10,}"
    r"|AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"
    r"|eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}"
    r")"
)
_SAFE_EVENT_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,99}$")
_SAFE_EVENT_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_LEGACY_EXC_PREFIX_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Interrupt|Exit|Cancelled|Failure))\s*:"
)
_DIAGNOSTIC_SENSITIVE_EXACT_KEYS = frozenset(
    {
        "objective",
        "query",
        "rules",
        "notes",
        "note",
        "raw_value",
        "text",
        "quote",
        "raw_input",
        "filename",
        "pdf_path",
        "path",
        "file_path",
        "source_path",
        "sidecar_path",
        "claims",
        "issues",
        "records",
        "requests",
        "items",
        "documents",
        "label",
        "canonical",
        "folder",
        "library_root",
        "executable_path",
        "detected_executable",
        "expected_title",
        "requested_title",
        "validation_title",
    }
)
_DIAGNOSTIC_SENSITIVE_PREFIXES = ("title", "unvalidated_candidate")
_DIAGNOSTIC_INLINE_PARAM_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])("
    r"objective|query|rules|notes|raw_value|raw_input|filename|pdf_path|file_path|source_path|"
    r"title[A-Za-z0-9_-]*|unvalidated_candidate[A-Za-z0-9_-]*"
    r")\s*=\s*[^\s&;,\]\)\"']+"
)
_DIAGNOSTIC_FILENAME_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])[^\s\"'<>\\/]+\.(?:pdf|xlsx|xls|csv|tsv)(?![A-Za-z0-9_])",
    re.I,
)
_FILE_URL_RE = re.compile(r"file://[^\s\"'<>\]\)]+", re.I)
_WIN_USERS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)Users(?:\\\\|\\|/)[^\\/\s\"'`<>|]+(?:(?:\\\\|\\|/)[^\s\"'`<>|;\]\)}]*)?",
    re.I,
)
_POSIX_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/-])/(?:Users|home)/[^/\s\"'`<>|]+(?:/[^\s\"'`<>|;\]\)}]*)?"
)
_POSIX_TEMP_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/-])/(?:private/)?(?:tmp|var/folders)(?:/[^\s\"'`<>|;\]\)}]*)?"
)
_QUOTED_WIN_PATH_RE = re.compile(r"([\"'])([A-Za-z]:(?:\\\\|\\|/)[^\"'\r\n]+?)\1")
_UNQUOTED_WIN_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s\"'`<>|;\]\)}]*"
)
_UNC_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.:/])(?:\\\\\\\\|\\\\)[^\s\"'`<>|;\]\)}]+")
_POSIX_LOCAL_ROOT_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/-])/(?:var|opt|mnt|Volumes|srv|data)/[^\s\"'`<>|;\]\)}]+"
)


def is_diagnostic_sensitive_key(key: str) -> bool:
    """Return True for keys that may carry research content, filenames, or paths."""
    if is_sensitive_key(key):
        return True
    normalized = key.strip().lower()
    if normalized in _DIAGNOSTIC_SENSITIVE_EXACT_KEYS:
        return True
    return any(
        normalized == prefix or normalized.startswith(f"{prefix}_")
        for prefix in _DIAGNOSTIC_SENSITIVE_PREFIXES
    )


def _is_key_for_mode(key: str, *, diagnostic: bool) -> bool:
    return is_diagnostic_sensitive_key(key) if diagnostic else is_sensitive_key(key)


def is_sensitive_key(key: str) -> bool:
    """Return True only for explicit credential/secret keys (never benign *_key)."""
    normalized = key.strip()
    return bool(
        _SENSITIVE_EXACT_KEYS.match(normalized)
        or _SENSITIVE_COMPOUND_KEYS.search(normalized)
    )


def contains_bare_secret_token(text: str) -> bool:
    """Return True if text contains a known bare API key / credential token pattern."""
    return bool(_BARE_SECRET_TOKEN_RE.search(text))


def is_reparse_point(path: Path) -> bool:
    """Return True if path is a symlink or Windows junction/reparse point."""
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        return True
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    return bool(
        getattr(st, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _redact_url_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    trailing = ""
    while raw and raw[-1] in ").,;]}":
        if raw[-1] == ")" and raw.count("(") >= raw.count(")"):
            break
        if raw[-1] == "]" and raw.count("[") >= raw.count("]"):
            break
        trailing = raw[-1] + trailing
        raw = raw[:-1]
    redacted = redact_url_for_record(raw)
    return f"{redacted or ''}{trailing}"


def _is_cookie_entry_mapping(mapping: Mapping[Any, Any]) -> bool:
    """Detect unwrapped browser/HTTP cookie dicts ({name, value, domain/httpOnly/...})."""
    lowered_keys = {str(k).strip().lower() for k in mapping}
    if "name" not in lowered_keys or "value" not in lowered_keys:
        return False
    if lowered_keys & _COOKIE_DICT_ATTRS:
        return True
    name_val = str(mapping.get("name") or mapping.get("Name") or "").strip()
    return bool(name_val) and (
        is_sensitive_key(name_val)
        or name_val.lower()
        in {"session", "sessionid", "sid", "jsessionid", "phpsessid", "csrftoken"}
    )


def _is_rfc7617_basic_token(token: str) -> bool:
    if len(token) < 8 or len(token) % 4 != 0:
        return False
    try:
        decoded = base64.b64decode(token, validate=True)
        text = decoded.decode("utf-8")
    except Exception:
        return False
    if ":" not in text:
        return False
    return all(32 <= ord(ch) < 127 for ch in text)


def _is_bearer_credential_token(token: str) -> bool:
    if _JWT_TOKEN_RE.match(token) or _PREFIXED_TOKEN_RE.match(token):
        return True
    if len(token) < 16:
        return False
    has_digit = any(ch.isdigit() for ch in token)
    has_upper = any(ch.isupper() for ch in token)
    has_lower = any(ch.islower() for ch in token)
    has_symbol = any(ch in "._~+/=-" for ch in token)
    # Plain lowercase/titlecase English words are never standalone bearer tokens.
    if has_digit and (has_lower or has_upper):
        return True
    if has_symbol and (has_digit or has_upper or token.count(".") >= 2 or "_" in token):
        return True
    if has_upper and has_lower and sum(ch.isupper() for ch in token) >= 2:
        return True
    return False


def _redact_basic_match(match: re.Match[str]) -> str:
    if _is_rfc7617_basic_token(match.group(2)):
        return f"{match.group(1)} [REDACTED]"
    return match.group(0)


def _redact_bearer_match(match: re.Match[str]) -> str:
    if _is_bearer_credential_token(match.group(2)):
        return f"{match.group(1)} [REDACTED]"
    return match.group(0)


def _redact_quoted_kv_factory(quote: str, *, diagnostic: bool = False):
    def _replace(match: re.Match[str]) -> str:
        key = match.group("key")
        if not _is_key_for_mode(key, diagnostic=diagnostic):
            return match.group(0)
        return f"{quote}{key}{quote}: {quote}[REDACTED]{quote}"

    return _replace


def _path_variants(raw_path: str | Path | None) -> list[str]:
    if raw_path is None:
        return []
    text = str(raw_path).strip()
    if not text:
        return []
    candidates: list[str] = []
    try:
        p = Path(text).expanduser()
        candidates.append(str(p))
        candidates.append(os.path.abspath(str(p)))
        if not is_reparse_point(p):
            try:
                candidates.append(str(p.resolve()))
            except OSError:
                pass
    except OSError:
        candidates.append(text)

    variants: set[str] = set()
    for cand in candidates:
        cleaned = cand.rstrip("\\/")
        if len(cleaned) < 2:
            continue
        posix = cleaned.replace("\\", "/")
        win = cleaned.replace("/", "\\")
        escaped_win = win.replace("\\", "\\\\")
        variants.add(cleaned)
        variants.add(posix)
        variants.add(win)
        variants.add(escaped_win)
        if re.match(r"^[A-Za-z]:/", posix):
            variants.add(f"file:///{posix}")
            variants.add(f"file://{posix}")
        elif posix.startswith("/"):
            variants.add(f"file://{posix}")
    return sorted(variants, key=len, reverse=True)


def normalize_local_paths(
    text: str,
    *,
    workspace: str | Path | None = None,
    library: str | Path | None = None,
    library_state_dir: str | Path | None = None,
    home: str | Path | None = None,
    temp: str | Path | None = None,
) -> str:
    """Normalize local filesystem prefixes and strip usernames, drives, and tails."""
    if not text:
        return text
    scrubbed = text

    root_specs: list[tuple[str | Path | None, str]] = [
        (workspace, "<WORKSPACE>"),
        (library_state_dir, "<LIBRARY_STATE>"),
        (library, "<LIBRARY>"),
        (temp, "<TEMP>"),
        (os.environ.get("TEMP"), "<TEMP>"),
        (os.environ.get("TMP"), "<TEMP>"),
        (tempfile.gettempdir(), "<TEMP>"),
        (home, "<HOME>"),
        (os.environ.get("HOME"), "<HOME>"),
        (os.environ.get("USERPROFILE"), "<HOME>"),
        (os.environ.get("APPDATA"), "<HOME>"),
        (os.environ.get("LOCALAPPDATA"), "<HOME>"),
    ]
    try:
        root_specs.append((Path.home(), "<HOME>"))
    except RuntimeError:
        pass

    variant_pairs: list[tuple[str, str]] = []
    seen_variants: set[str] = set()
    for root_val, placeholder in root_specs:
        for variant in _path_variants(root_val):
            key = variant.lower()
            if key not in seen_variants:
                seen_variants.add(key)
                variant_pairs.append((variant, placeholder))
    variant_pairs.sort(key=lambda item: len(item[0]), reverse=True)

    for variant, placeholder in variant_pairs:
        escaped_pat = re.escape(variant)
        is_windows_like = bool(
            re.match(r"^(?:file:///)?[A-Za-z]:", variant, re.I) or "\\" in variant
        )
        flags = re.I if is_windows_like else 0
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_]){escaped_pat}(?P<tail>(?:\\\\|\\|/)[^\s\"'`<>|;\]\)\}}]+)?(?=$|[\s\"'`<>|,;\]\)\}}])",
            flags,
        )

        def _replace_root(m: re.Match[str], ph: str = placeholder) -> str:
            tail = m.group("tail") or ""
            return f"{ph}/<redacted>" if tail else ph

        scrubbed = pattern.sub(_replace_root, scrubbed)

    scrubbed = _FILE_URL_RE.sub("<LOCAL_PATH>", scrubbed)
    scrubbed = _WIN_USERS_PATH_RE.sub(
        lambda m: (
            "<HOME>/<redacted>"
            if m.group(0).count("/") + m.group(0).count("\\") >= 3
            else "<HOME>"
        ),
        scrubbed,
    )
    scrubbed = _POSIX_HOME_PATH_RE.sub(
        lambda m: "<HOME>/<redacted>" if m.group(0).count("/") >= 3 else "<HOME>",
        scrubbed,
    )
    scrubbed = _POSIX_TEMP_PATH_RE.sub(
        lambda m: "<TEMP>/<redacted>" if m.group(0).count("/") >= 2 else "<TEMP>",
        scrubbed,
    )

    def _replace_quoted_win(match: re.Match[str]) -> str:
        quote, inner = match.group(1), match.group(2)
        if '": ' in inner or "': " in inner:
            return match.group(0)
        return f"{quote}<LOCAL_PATH>{quote}"

    scrubbed = _QUOTED_WIN_PATH_RE.sub(_replace_quoted_win, scrubbed)
    scrubbed = _UNQUOTED_WIN_PATH_RE.sub("<LOCAL_PATH>", scrubbed)
    scrubbed = _UNC_PATH_RE.sub("<LOCAL_PATH>", scrubbed)
    scrubbed = _POSIX_LOCAL_ROOT_RE.sub("<LOCAL_PATH>", scrubbed)
    return scrubbed


def _find_balanced_end(text: str, start: int, max_span: int = 65536) -> int | None:
    open_ch = text[start]
    close_ch = "}" if open_ch == "{" else "]"
    depth = 0
    in_quote: str | None = None
    escaped = False
    limit = min(len(text), start + max_span)
    for idx in range(start, limit):
        ch = text[idx]
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return idx + 1
    return None


def _try_decode_escaped_json_fragment(snippet: str) -> Any | None:
    if '\\"' not in snippet:
        return None
    try:
        unescaped = json.loads(f'"{snippet}"')
    except ValueError:
        return None
    if not isinstance(unescaped, str) or not unescaped or unescaped == snippet:
        return None
    try:
        parsed = json.loads(unescaped)
    except ValueError:
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def _redact_embedded_structures(
    text: str,
    *,
    _depth: int = 0,
    _diagnostic: bool = False,
    _path_roots: Mapping[str, str | Path | None] | None = None,
) -> str:
    if _depth >= 6 or ("{" not in text and "[" not in text and '\\"' not in text):
        return text
    decoder = json.JSONDecoder()
    out: list[str] = []
    pos = 0
    attempts = 0
    length = len(text)
    while pos < length and attempts < 64:
        next_obj = text.find("{", pos)
        next_arr = text.find("[", pos)
        next_str = text.find('"', pos)
        candidates = [idx for idx in (next_obj, next_arr, next_str) if idx != -1]
        if not candidates:
            out.append(text[pos:])
            return "".join(out)
        start = min(candidates)
        if start > pos:
            out.append(text[pos:start])
        attempts += 1
        if text[start] == '"':
            try:
                decoded_str, str_end = decoder.raw_decode(text, start)
            except ValueError:
                out.append(text[start])
                pos = start + 1
                continue
            if isinstance(decoded_str, str) and (
                "{" in decoded_str
                or "[" in decoded_str
                or "://" in decoded_str
                or ":\\" in decoded_str
                or ":/" in decoded_str
                or "=" in decoded_str
                or ":" in decoded_str
                or "\\" in decoded_str
            ):
                redacted_inner = _redact_string(
                    decoded_str,
                    max_str_len=None,
                    _depth=_depth + 1,
                    _diagnostic=_diagnostic,
                    _path_roots=_path_roots,
                )
                if redacted_inner != decoded_str:
                    out.append(json.dumps(redacted_inner, ensure_ascii=False))
                else:
                    out.append(text[start:str_end])
            else:
                out.append(text[start:str_end])
            pos = str_end
            continue

        parsed: Any = None
        end: int | None = None
        was_escaped_json = False
        try:
            parsed, end = decoder.raw_decode(text, start)
        except ValueError:
            span_end = _find_balanced_end(text, start)
            if span_end is not None:
                snippet = text[start:span_end]
                try:
                    parsed = ast.literal_eval(snippet)
                    end = span_end
                except (SyntaxError, ValueError, MemoryError):
                    escaped_parsed = _try_decode_escaped_json_fragment(snippet)
                    if escaped_parsed is not None:
                        parsed = escaped_parsed
                        end = span_end
                        was_escaped_json = True
                    else:
                        parsed = None
                        end = None
        if isinstance(parsed, (dict, list)) and end is not None:
            redacted_obj = _redact_value(
                parsed,
                max_str_len=None,
                _depth=_depth + 1,
                _diagnostic=_diagnostic,
                _path_roots=_path_roots,
            )
            if redacted_obj != parsed:
                dumped = json.dumps(redacted_obj, ensure_ascii=False)
                if was_escaped_json:
                    out.append(json.dumps(dumped, ensure_ascii=False)[1:-1])
                else:
                    out.append(dumped)
            else:
                out.append(text[start:end])
            pos = end
        else:
            out.append(text[start])
            pos = start + 1
    if pos < length:
        out.append(text[pos:])
    return "".join(out)


def _redact_string(
    text: str,
    *,
    max_str_len: int | None = 4096,
    _depth: int = 0,
    _diagnostic: bool = False,
    _path_roots: Mapping[str, str | Path | None] | None = None,
) -> str:
    scrubbed = _PDF_FRAGMENT_RE.sub("<pdf-bytes-redacted>", text)
    scrubbed = _PEM_PRIVATE_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", scrubbed)
    scrubbed = _redact_embedded_structures(
        scrubbed,
        _depth=_depth,
        _diagnostic=_diagnostic,
        _path_roots=_path_roots,
    )
    scrubbed = _TRUNCATED_COOKIES_FALLBACK_RE.sub(r'\1"[REDACTED]"', scrubbed)
    scrubbed = _URL_RE.sub(_redact_url_match, scrubbed)
    scrubbed = _DOUBLE_QUOTED_KV_RE.sub(
        _redact_quoted_kv_factory('"', diagnostic=_diagnostic), scrubbed
    )
    scrubbed = _SINGLE_QUOTED_KV_RE.sub(
        _redact_quoted_kv_factory("'", diagnostic=_diagnostic), scrubbed
    )
    scrubbed = _ESCAPED_QUOTED_KV_RE.sub(
        _redact_quoted_kv_factory('\\"', diagnostic=_diagnostic), scrubbed
    )
    scrubbed = _HEADER_RE.sub(lambda m: f"{m.group(1)}: [REDACTED]", scrubbed)
    scrubbed = _INLINE_PARAM_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", scrubbed)
    if _diagnostic:
        scrubbed = _DIAGNOSTIC_INLINE_PARAM_RE.sub(
            lambda m: f"{m.group(1)}=[REDACTED]", scrubbed
        )
    scrubbed = _STANDALONE_BASIC_RE.sub(_redact_basic_match, scrubbed)
    scrubbed = _STANDALONE_BEARER_RE.sub(_redact_bearer_match, scrubbed)
    scrubbed = _BARE_SECRET_TOKEN_RE.sub("[REDACTED]", scrubbed)
    env_secrets = sorted(
        {
            secret
            for env_key, secret in os.environ.items()
            if _ENV_SECRET_KEY.search(env_key) and len(secret) >= 8
        },
        key=len,
        reverse=True,
    )
    for secret in env_secrets:
        if secret in scrubbed:
            scrubbed = scrubbed.replace(secret, "[REDACTED]")
    if _path_roots is not None:
        scrubbed = normalize_local_paths(
            scrubbed,
            workspace=_path_roots.get("workspace"),
            library=_path_roots.get("library"),
            library_state_dir=_path_roots.get("library_state_dir"),
            home=_path_roots.get("home"),
            temp=_path_roots.get("temp"),
        )
    if _diagnostic:
        scrubbed = _DIAGNOSTIC_FILENAME_RE.sub("<REDACTED_FILE>", scrubbed)
    if max_str_len is not None and len(scrubbed) > max_str_len:
        return scrubbed[:max_str_len]
    return scrubbed


def _safe_getattr(obj: object, name: str, default: Any = None) -> Any:
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _safe_str(obj: object) -> str:
    try:
        return str(obj)
    except Exception:
        return type(obj).__name__


def _first_int(values: list[object]) -> int | None:
    for item in values:
        if isinstance(item, int) and not isinstance(item, bool):
            return item
    return None


def _extract_url_from_exc(chain: list[BaseException], attr: str) -> str | None:
    for err in chain:
        holder = _safe_getattr(err, attr, None)
        raw_url = _safe_getattr(holder, "url", None) if holder is not None else None
        if raw_url is not None:
            redacted = redact_url_for_record(_safe_str(raw_url))
            if redacted is not None:
                return _redact_string(redacted, max_str_len=1200)
    return None


def summarize_exception(exc: BaseException) -> dict[str, Any]:
    """Summarize an exception and its deepest root cause without leaking secrets."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        next_cause = _safe_getattr(current, "__cause__", None)
        next_context = _safe_getattr(current, "__context__", None)
        current = (
            next_cause
            if isinstance(next_cause, BaseException)
            else (next_context if isinstance(next_context, BaseException) else None)
        )
    root_cause = chain[-1]

    http_status = _first_int(
        [
            val
            for err in chain
            for val in (
                _safe_getattr(
                    _safe_getattr(err, "response", None), "status_code", None
                ),
                _safe_getattr(err, "http_status", None),
            )
        ]
    )
    winerror = _first_int([_safe_getattr(err, "winerror", None) for err in chain])
    raw_errno = _first_int([_safe_getattr(err, "errno", None) for err in chain])
    effective_errno = winerror if winerror is not None else raw_errno

    explicit_code: str | None = None
    for err in chain:
        candidate = _safe_getattr(err, "code", None)
        if candidate is not None:
            candidate_text = _safe_str(candidate).strip()
            if candidate_text:
                explicit_code = candidate_text
                break

    if explicit_code:
        code = _redact_string(explicit_code, max_str_len=120)
    elif http_status is not None:
        code = f"http_{http_status}"
    elif effective_errno is not None:
        code = f"errno_{effective_errno}"
    else:
        code = type(exc).__name__

    safe_types = (ValueError, FileNotFoundError, OSError, httpx.HTTPError)
    if isinstance(exc, safe_types):
        message = _redact_string(_safe_str(exc), max_str_len=1200)[:1200]
    elif isinstance(root_cause, safe_types):
        message = _redact_string(_safe_str(root_cause), max_str_len=1200)[:1200]
    else:
        message = _redact_string(code or "See service diagnostics", max_str_len=1200)[
            :1200
        ]

    summary: dict[str, Any] = {
        "type": type(exc).__name__,
        "code": code,
        "cause_type": type(root_cause).__name__,
        "http_status": http_status,
        "errno": effective_errno,
        "message": message,
    }
    if winerror is not None:
        summary["winerror"] = winerror

    request_url = _extract_url_from_exc(chain, "request")
    if request_url is not None:
        summary["request_url"] = request_url
    response_url = _extract_url_from_exc(chain, "response")
    if response_url is not None:
        summary["response_url"] = response_url

    return summary


def _redact_value(
    value: Any,
    *,
    max_str_len: int | None = 4096,
    _depth: int = 0,
    _diagnostic: bool = False,
    _path_roots: Mapping[str, str | Path | None] | None = None,
) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<bytes len={len(value)}>"
    if isinstance(value, Path):
        return _redact_string(
            str(value),
            max_str_len=max_str_len,
            _depth=_depth,
            _diagnostic=_diagnostic,
            _path_roots=_path_roots,
        )
    if isinstance(value, BaseException):
        return _redact_value(
            summarize_exception(value),
            max_str_len=max_str_len,
            _depth=_depth + 1,
            _diagnostic=_diagnostic,
            _path_roots=_path_roots,
        )
    if isinstance(value, str):
        return _redact_string(
            value,
            max_str_len=max_str_len,
            _depth=_depth,
            _diagnostic=_diagnostic,
            _path_roots=_path_roots,
        )
    if isinstance(value, (CookieJar, httpx.Cookies)) or (
        "cookie" in type(value).__name__.lower()
    ):
        return "[REDACTED_COOKIES]"
    if isinstance(value, Mapping):
        if _is_cookie_entry_mapping(value):
            result: dict[str, Any] = {}
            for raw_key, item in value.items():
                key_str = str(raw_key)
                if key_str.strip().lower() == "value" or _is_key_for_mode(
                    key_str, diagnostic=_diagnostic
                ):
                    result[key_str] = "[REDACTED]"
                else:
                    result[key_str] = _redact_value(
                        item,
                        max_str_len=max_str_len,
                        _depth=_depth,
                        _diagnostic=_diagnostic,
                        _path_roots=_path_roots,
                    )
            return result
        result = {}
        for raw_key, item in value.items():
            key_str = str(raw_key)
            if _is_key_for_mode(key_str, diagnostic=_diagnostic):
                result[key_str] = "[REDACTED]"
            else:
                result[key_str] = _redact_value(
                    item,
                    max_str_len=max_str_len,
                    _depth=_depth,
                    _diagnostic=_diagnostic,
                    _path_roots=_path_roots,
                )
        return result
    if isinstance(value, (list, tuple)):
        return [
            _redact_value(
                item,
                max_str_len=max_str_len,
                _depth=_depth,
                _diagnostic=_diagnostic,
                _path_roots=_path_roots,
            )
            for item in value
        ]
    if isinstance(value, (set, frozenset)):
        items = [
            _redact_value(
                item,
                max_str_len=max_str_len,
                _depth=_depth,
                _diagnostic=_diagnostic,
                _path_roots=_path_roots,
            )
            for item in value
        ]
        return sorted(items, key=str)
    return _redact_string(
        str(value),
        max_str_len=max_str_len,
        _depth=_depth,
        _diagnostic=_diagnostic,
        _path_roots=_path_roots,
    )


def redact_sensitive(value: Any, *, max_str_len: int | None = 4096) -> Any:
    """Recursively redact secrets, headers, tokens, URLs, and raw PDF/binary bytes."""
    return _redact_value(value, max_str_len=max_str_len, _depth=0)


def sanitize_diagnostic_value(
    value: Any,
    *,
    max_str_len: int | None = 4096,
    workspace: str | Path | None = None,
    library: str | Path | None = None,
    library_state_dir: str | Path | None = None,
    home: str | Path | None = None,
    temp: str | Path | None = None,
) -> Any:
    """Recursively sanitize secrets, research content, filenames, and local paths for diagnostics."""
    path_roots: dict[str, str | Path | None] = {
        "workspace": workspace,
        "library": library,
        "library_state_dir": library_state_dir,
        "home": home,
        "temp": temp,
    }
    return _redact_value(
        value,
        max_str_len=max_str_len,
        _depth=0,
        _diagnostic=True,
        _path_roots=path_roots,
    )


def _sanitize_event_code(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if _SAFE_EVENT_CODE_RE.fullmatch(cleaned) and not contains_bare_secret_token(
        cleaned
    ):
        return cleaned
    return "unclassified_error"


def _sanitize_event_root_cause(root_cause: Any) -> dict[str, Any] | None:
    """Persist only structured root-cause fields in event logs (never raw exception text)."""
    if root_cause is None:
        return None
    if isinstance(root_cause, BaseException):
        root_cause = summarize_exception(root_cause)
    if isinstance(root_cause, str):
        match = _LEGACY_EXC_PREFIX_RE.match(root_cause)
        if match:
            exc_type = match.group(1)
            return {"type": exc_type, "code": exc_type}
        if _SAFE_EVENT_IDENTIFIER_RE.fullmatch(
            root_cause.strip()
        ) and not contains_bare_secret_token(root_cause.strip()):
            token = root_cause.strip()
            return {"type": token, "code": token}
        return {"type": "unstructured_error", "code": "unstructured_error"}
    if not isinstance(root_cause, Mapping):
        return {"type": "unstructured_error", "code": "unstructured_error"}

    sanitized: dict[str, Any] = {}
    for ident_key in ("type", "cause_type"):
        if ident_key in root_cause:
            val = root_cause.get(ident_key)
            if (
                isinstance(val, str)
                and _SAFE_EVENT_IDENTIFIER_RE.fullmatch(val.strip())
                and not contains_bare_secret_token(val.strip())
            ):
                sanitized[ident_key] = val.strip()
    if "code" in root_cause:
        safe_code = _sanitize_event_code(root_cause.get("code"))
        if safe_code is not None:
            sanitized["code"] = safe_code
    for int_key in ("http_status", "errno"):
        if int_key in root_cause:
            val = root_cause.get(int_key)
            if val is None or (isinstance(val, int) and not isinstance(val, bool)):
                sanitized[int_key] = val
    if "winerror" in root_cause:
        win_val = root_cause.get("winerror")
        if isinstance(win_val, int) and not isinstance(win_val, bool):
            sanitized["winerror"] = win_val
    for url_key in ("request_url", "response_url"):
        val = root_cause.get(url_key)
        if isinstance(val, str) and val:
            redacted_url = redact_url_for_record(val)
            if redacted_url is not None:
                sanitized[url_key] = _redact_string(redacted_url, max_str_len=1200)
    if "truncated" in root_cause:
        sanitized["truncated"] = bool(root_cause.get("truncated"))
    return sanitized


class WorkspaceEventLogger:
    """Thread-safe 10 MiB rotating JSONL event logger under <workspace>/logs/."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 5,
    ) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if backup_count < 0:
            raise ValueError("backup_count must be non-negative")
        self.workspace = Path(workspace).expanduser()
        self.log_dir = self.workspace / "logs"
        self.log_path = self.log_dir / "an-events.jsonl"
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self._lock = RLock()

    def _backup_path(self, index: int) -> Path:
        return self.log_path.with_name(f"{self.log_path.name}.{index}")

    def _validate_paths(self) -> None:
        targets = [self.workspace, self.log_dir, self.log_path]
        for idx in range(1, self.backup_count + 1):
            targets.append(self._backup_path(idx))
        for target in targets:
            if is_reparse_point(target):
                raise ValueError(
                    "Workspace event log cannot traverse symbolic links or junctions"
                )
        if self.log_dir.exists() and self.workspace.exists():
            ws_resolved = self.workspace.resolve()
            dir_resolved = self.log_dir.resolve()
            if not dir_resolved.is_relative_to(ws_resolved):
                raise ValueError(
                    "Workspace event log directory cannot escape workspace"
                )

    def _rotate_if_needed(self, next_bytes: int) -> None:
        if not self.log_path.exists():
            return
        if self.log_path.stat().st_size + next_bytes <= self.max_bytes:
            return
        if self.backup_count == 0:
            self.log_path.unlink(missing_ok=True)
            return
        for idx in range(self.backup_count, 1, -1):
            src = self._backup_path(idx - 1)
            dst = self._backup_path(idx)
            if src.exists():
                if is_reparse_point(src) or is_reparse_point(dst):
                    raise ValueError("Backup log file cannot be a symbolic link")
                os.replace(src, dst)
        first_backup = self._backup_path(1)
        if is_reparse_point(first_backup):
            raise ValueError("Backup log file cannot be a symbolic link")
        os.replace(self.log_path, first_backup)

    def _encode_record(self, record: dict[str, Any]) -> bytes:
        line = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
        return line.encode("utf-8")

    def _bound_record_to_max_bytes(
        self, record: dict[str, Any]
    ) -> tuple[dict[str, Any], bytes]:
        encoded = self._encode_record(record)
        if len(encoded) <= self.max_bytes:
            return record, encoded

        original_bytes = len(encoded)
        bounded = dict(record)
        bounded["truncated"] = True
        bounded["details"] = {
            "_truncated": True,
            "original_bytes": original_bytes,
            "max_bytes": self.max_bytes,
        }
        encoded = self._encode_record(bounded)
        if len(encoded) <= self.max_bytes:
            return bounded, encoded

        if isinstance(bounded.get("root_cause"), dict):
            rc = bounded["root_cause"]
            bounded["root_cause"] = {
                "type": rc.get("type"),
                "code": rc.get("code"),
                "cause_type": rc.get("cause_type"),
                "http_status": rc.get("http_status"),
                "errno": rc.get("errno"),
                "truncated": True,
            }
        elif isinstance(bounded.get("root_cause"), str):
            bounded["root_cause"] = bounded["root_cause"][:256]
        encoded = self._encode_record(bounded)
        if len(encoded) <= self.max_bytes:
            return bounded, encoded

        bounded["details"] = None
        for key in ("stage", "doi", "job_id", "error_code", "event"):
            val = bounded.get(key)
            if isinstance(val, str) and len(val) > 64:
                bounded[key] = val[:64]
        encoded = self._encode_record(bounded)
        if len(encoded) <= self.max_bytes:
            return bounded, encoded

        minimal: dict[str, Any] = {
            "schema": EVENT_LOG_SCHEMA,
            "timestamp": bounded["timestamp"],
            "level": bounded.get("level"),
            "event": str(bounded.get("event") or "")[:32],
            "truncated": True,
        }
        encoded = self._encode_record(minimal)
        if len(encoded) <= self.max_bytes:
            return minimal, encoded

        tiny: dict[str, Any] = {"truncated": True}
        encoded = self._encode_record(tiny)
        if len(encoded) <= self.max_bytes:
            return tiny, encoded
        raise ValueError(
            f"max_bytes ({self.max_bytes}) is too small to store a valid JSONL record"
        )

    def log_event(
        self,
        event: str,
        *,
        level: str = "INFO",
        job_id: str | None = None,
        doi: str | None = None,
        stage: str | None = None,
        error_code: str | None = None,
        root_cause: dict[str, Any] | str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        record: dict[str, Any] = {
            "schema": EVENT_LOG_SCHEMA,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": redact_sensitive(level),
            "event": redact_sensitive(event),
            "job_id": redact_sensitive(job_id),
            "doi": redact_sensitive(doi),
            "stage": redact_sensitive(stage),
            "error_code": _sanitize_event_code(error_code),
            "root_cause": _sanitize_event_root_cause(root_cause),
            "details": redact_sensitive(details) if details is not None else None,
        }
        record, encoded = self._bound_record_to_max_bytes(record)
        with self._lock:
            self._validate_paths()
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self._validate_paths()
            self._rotate_if_needed(len(encoded))
            with self.log_path.open("ab") as handle:
                handle.write(encoded)
                handle.flush()
        return record
