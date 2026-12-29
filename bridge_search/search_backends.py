from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple, cast

from .config import anytxt_search_url, backend_enabled, clamp_int, command_timeout_seconds, get_bridge_config, get_wsl_host_ip, lim, persist_anytxt_url
from .constants import ErrorCodes
from .path_policy import allowlist_filters_search_results, canonical_path, is_path_allowed, looks_like_windows_abs_path, path_allowed_for_search_result, resolve_path
from .result_models import error_response, make_issue, success_response

_GREP_LINE_RE = re.compile(r"^(.+?):(\d+):(.*)$", re.DOTALL)
_EVERYTHING_HELP_CACHE: Optional[str] = None
_CACHE_LOCK = threading.RLock()
_WSL_LOCATE_REFRESH_LOCK = threading.Lock()
_WSL_LOCATE_REFRESH_IN_FLIGHT: set[str] = set()


class AnyTxtEndpointError(Exception):
    """Raised when AnyTXT is reachable but is not exposing a compatible HTTP search API."""

    def __init__(self, message: str, *, code: str = ErrorCodes.ANYTXT_INCOMPATIBLE_ENDPOINT):
        super().__init__(message)
        self.code = code


def get_effective_anytxt_urls() -> List[str]:
    """Return a list of URLs to try for AnyTXT, with WSL2 host IP fallback if localhost is configured."""
    primary = anytxt_search_url()
    urls = [primary]
    svc = get_bridge_config().get("service", {})
    configured_known_good = str(svc.get("last_known_good_anytxt_url", "")).strip()
    if configured_known_good and configured_known_good not in urls:
        urls.append(configured_known_good)
    parsed = urllib.parse.urlparse(primary)
    if parsed.hostname in ("127.0.0.1", "localhost"):
        host_ip = get_wsl_host_ip()
        if host_ip and host_ip != "127.0.0.1":
            netloc = f"{host_ip}:{parsed.port}" if parsed.port else host_ip
            fallback = urllib.parse.urlunparse(parsed._replace(netloc=netloc))
            if fallback not in urls:
                urls.append(fallback)
    if configured_known_good:
        known_parsed = urllib.parse.urlparse(configured_known_good)
        if known_parsed.hostname in ("127.0.0.1", "localhost"):
            host_ip = get_wsl_host_ip()
            if host_ip and host_ip != "127.0.0.1":
                netloc = f"{host_ip}:{known_parsed.port}" if known_parsed.port else host_ip
                fallback = urllib.parse.urlunparse(known_parsed._replace(netloc=netloc))
                if fallback not in urls:
                    urls.append(fallback)
    return urls


def _record_anytxt_runtime_url(url: str, *, source: str, probe_query: str) -> str:
    """Persist the last verified AnyTXT endpoint for future discovery."""
    return persist_anytxt_url(url, source=source, probe_query=probe_query)


def _anytxt_uses_legacy_search(url: str) -> bool:
    """Detect the older GET /search?q=... endpoint."""
    parsed = urllib.parse.urlparse(url)
    return parsed.path.rstrip("/").endswith("/search")


def _build_anytxt_rpc_payload(method: str, input_payload: Dict[str, Any], request_id: int = 123) -> Dict[str, Any]:
    return {
        "id": request_id,
        "jsonrpc": "2.0",
        "method": method,
        "params": {"input": input_payload},
    }


def _extract_anytxt_result_items(data: Any) -> List[Dict[str, Any]]:
    """Pull the result list out of the many JSON shapes AnyTXT may return."""
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("results", "files", "items"):
        val = data.get(key)
        if isinstance(val, list):
            return [item for item in val if isinstance(item, dict)]
    for key in ("result", "output", "data", "response"):
        val = data.get(key)
        items = _extract_anytxt_result_items(val)
        if items:
            return items
    return []


def _has_anytxt_result_container(data: Any) -> bool:
    """Return True when JSON has a recognised AnyTXT result list, even if empty."""
    if isinstance(data, list):
        return True
    if not isinstance(data, dict):
        return False
    for key in ("results", "files", "items"):
        if isinstance(data.get(key), list):
            return True
    for key in ("result", "output", "data", "response"):
        if _has_anytxt_result_container(data.get(key)):
            return True
    return False


def _extract_anytxt_count(value: Any) -> Optional[int]:
    """Extract a best-effort count from a nested AnyTXT JSON payload."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        return int(stripped) if stripped.isdigit() else None
    if isinstance(value, list):
        return len(value)
    if not isinstance(value, dict):
        return None
    for key in ("count", "total", "totalCount", "resultCount", "hitCount", "matches", "num", "numFiles", "fileCount"):
        count = _extract_anytxt_count(value.get(key))
        if count is not None:
            return count
    for key in ("result", "output", "data", "response", "results", "files", "items"):
        count = _extract_anytxt_count(value.get(key))
        if count is not None:
            return count
    return None


def _extract_anytxt_snippet(value: Any) -> str:
    """Extract a snippet/fragment string from a nested AnyTXT response payload."""
    snippet_keys = ("snippet", "content", "fragment", "text", "matchedText", "preview", "excerpt")
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        for item in value:
            snippet = _extract_anytxt_snippet(item)
            if snippet:
                return snippet
        return ""
    if not isinstance(value, dict):
        return ""
    for key in snippet_keys:
        val = value.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for key in ("fragments", "fragment", "result", "output", "data", "response", "items", "results", "files"):
        snippet = _extract_anytxt_snippet(value.get(key))
        if snippet:
            return snippet
    return ""


def _query_anytxt_rpc(url: str, method: str, input_payload: Dict[str, Any], *, max_bytes: int) -> Dict[str, Any]:
    payload = json.dumps(_build_anytxt_rpc_payload(method, input_payload), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
    return _load_anytxt_json_response(req, timeout=_subprocess_timeout(), max_bytes=max_bytes)


def _hydrate_anytxt_snippets(url: str, query: str, hits: List[Dict[str, Any]], *, max_bytes: int, max_hydrate: int = 5) -> None:
    """Fill in missing AnyTXT snippets with GetFragment/GetFragmentAll when available."""
    if _anytxt_uses_legacy_search(url):
        return
    attempted = 0
    for hit in hits:
        if attempted >= max_hydrate:
            break
        if str(hit.get("snippet") or "").strip():
            continue
        fid = hit.get("fid")
        if fid in (None, ""):
            continue
        attempted += 1
        snippet = ""
        for method in ("ATRpcServer.Searcher.V1.GetFragment", "ATRpcServer.Searcher.V1.GetFragmentAll"):
            try:
                data = _query_anytxt_rpc(url, method, {"fid": fid, "pattern": query}, max_bytes=max_bytes)
            except (AnyTxtEndpointError, OSError, urllib.error.URLError):
                continue
            snippet = _extract_anytxt_snippet(data)
            if snippet:
                break
        if snippet:
            hit["snippet"] = snippet


def _extract_anytxt_hit(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    path_keys = ("path", "filePath", "filepath", "fullPath", "fullpath", "file_path", "name")
    fid_keys = ("fid", "fileId", "file_id", "id")
    line_keys = ("line_number", "lineNumber", "line", "ln")
    raw_path = ""
    for key in path_keys:
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            raw_path = val.strip()
            break
    if not raw_path:
        return None
    snippet = _extract_anytxt_snippet(item)
    hit: Dict[str, Any] = {"type": "content_hit", "path": raw_path, "raw_path": raw_path, "snippet": snippet, "source": "windows-anytxt"}
    for key in fid_keys:
        val = item.get(key)
        if val not in (None, ""):
            hit["fid"] = val
            break
    for key in line_keys:
        val = item.get(key)
        if isinstance(val, int):
            hit["line_number"] = val
            break
        if isinstance(val, str) and val.strip().isdigit():
            hit["line_number"] = int(val.strip())
            break
    return hit


def _strip_tags(value: str) -> str:
    return re.sub(r"<[^>]+>", " ", value).replace("\xa0", " ")


def _html_unescape_text(value: str) -> str:
    import html as _html

    return _html.unescape(value)


def _extract_anytxt_wt_token(page_html: str) -> Optional[str]:
    m = re.search(r"\?wtd=([A-Za-z0-9]+)", page_html)
    return m.group(1) if m else None


def _extract_anytxt_wt_sid(page_html: str) -> Optional[str]:
    m = re.search(r"var\s+w\s*=\s*['\"]\?wtd=[^'\"]+['\"]\s*\+\s*[\"']&sid=[\"']\s*\+\s*(\d+)", page_html)
    return m.group(1) if m else None


def _extract_anytxt_wt_ack(page_html: str) -> Optional[str]:
    for pattern in (r"Wt\._p_\.response\((\d+)", r"\bZ=(\d+),Va="):
        m = re.search(pattern, page_html, re.S)
        if m:
            return m.group(1)
    return None


def _extract_anytxt_wt_page_id(page_html: str) -> str:
    m = re.search(r"Wt\._p_\.setPage\((\d+)\)", page_html)
    return m.group(1) if m else "1"


def _normalise_anytxt_wt_markup(page_html: str) -> str:
    """Make Wt JavaScript string fragments parseable without corrupting Windows paths."""
    # Wt embeds HTML in JavaScript strings. Protect escaped Windows path
    # separators before decoding JavaScript whitespace escapes; otherwise a
    # segment such as ``\\timm`` becomes a tab and ``\\rules`` a carriage return.
    escaped_backslash = "\ue000BRIDGE_SEARCH_BACKSLASH\ue001"
    return (
        page_html
        .replace(r"\\", escaped_backslash)
        .replace(r"\r", "\r")
        .replace(r"\n", "\n")
        .replace(r"\t", "\t")
        .replace(r"\"", '"')
        .replace(r"\'", "'")
        .replace(r"\/", "/")
        .replace(escaped_backslash, "\\")
    )


def _extract_anytxt_wt_search_button_id(page_html: str) -> Optional[str]:
    html = _normalise_anytxt_wt_markup(page_html)
    for m in re.finditer(r"<button([^>]*)>(.*?)</button>", html, re.I | re.S):
        attrs = m.group(1)
        inner = _strip_tags(m.group(2)).strip()
        if inner.lower() != "search":
            continue
        button_id = re.search(r"id=[\"']([^\"']+)[\"']", attrs, re.I)
        if button_id:
            return button_id.group(1)
    return None


def _extract_anytxt_wt_controls(page_html: str) -> Tuple[Optional[str], Optional[str], Optional[str], List[Tuple[str, str]]]:
    html = _normalise_anytxt_wt_markup(page_html)
    text_input = None
    select_name = None
    search_signal = None
    drive_options: List[Tuple[str, str]] = []

    for m in re.finditer(r"<input([^>]*)>", html, re.I | re.S):
        attrs = m.group(1)
        typ = re.search(r"type=[\"']([^\"']+)[\"']", attrs, re.I)
        name = re.search(r"name=[\"']([^\"']+)[\"']", attrs, re.I)
        if typ and name and typ.group(1).lower() == "text":
            text_input = name.group(1)
            break

    # Prefer the compact search-bar select, not the larger filter modal selects.
    for m in re.finditer(r"<select([^>]*)>(.*?)</select>", html, re.I | re.S):
        attrs = m.group(1)
        body = m.group(2)
        name = re.search(r"name=[\"']([^\"']+)[\"']", attrs, re.I)
        if not name:
            continue
        if "text-center form-control" not in attrs and select_name is not None:
            continue
        select_name = name.group(1)
        drive_options = []
        for opt in re.finditer(r"<option[^>]*value=[\"']([^\"']*)[\"'][^>]*>(.*?)</option>", body, re.I | re.S):
            drive_options.append((opt.group(1), _strip_tags(opt.group(2)).strip()))
        break

    for m in re.finditer(r"<button([^>]*)>(.*?)</button>", html, re.I | re.S):
        attrs = m.group(1)
        inner = _strip_tags(m.group(2)).strip()
        if inner.lower() != "search":
            continue
        signal = re.search(r"Wt\._p_\.update\(o,[\"']([^\"']+)[\"']", attrs, re.I)
        name = re.search(r"name=[\"']([^\"']+)[\"']", attrs, re.I)
        if signal:
            search_signal = signal.group(1)
            break
        if name:
            search_signal = name.group(1)
            break

    if select_name and not drive_options:
        drive_options = [("", "All Files")]

    return text_input, select_name, search_signal, drive_options


def _effective_anytxt_wt_drive_options(drive_options: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """Return the minimal AnyTXT Wt drive filters needed for a complete search.

    The Wt UI commonly exposes an empty-value/default ``All Files`` option
    alongside specific drives or file-type filters. Selecting that default already
    searches the full index, so querying every specific option afterwards is
    redundant and can multiply latency by the number of options.
    """
    for drive_value, drive_label in drive_options:
        normalized_label = " ".join((drive_label or "").split()).lower()
        if drive_value == "" or normalized_label in {"all", "all files", "all file", "everything"}:
            return [(drive_value, drive_label)]
    return drive_options


def _extract_anytxt_wt_results(page_html: str) -> List[Dict[str, Any]]:
    html = _normalise_anytxt_wt_markup(page_html)
    if "No files were found" in html:
        return []
    cards: List[Dict[str, Any]] = []
    card_re = re.compile(
        r'<button[^>]+title="Click to view file text content"[^>]*>.*?'
        r'<a href="#" class="pe-none">(.*?)</a>.*?</button>\s*'
        r'<div[^>]*><div>(.*?)</div></div>\s*'
        r'<div[^>]*><div><font color="green">(.*?)</font>',
        re.I | re.S,
    )
    for m in card_re.finditer(html):
        title = _html_unescape_text(_strip_tags(m.group(1)).strip())
        snippet = _html_unescape_text(_strip_tags(m.group(2)).strip())
        raw_path = _html_unescape_text(_strip_tags(m.group(3)).strip())
        if not raw_path:
            continue
        cards.append({
            "type": "content_hit",
            "path": raw_path,
            "raw_path": raw_path,
            "snippet": snippet,
            "title": title,
            "source": "windows-anytxt",
        })
    return cards


def _load_anytxt_json_response(req: urllib.request.Request, *, timeout: float, max_bytes: int) -> Dict[str, Any]:
    """Read an AnyTXT HTTP response and return JSON, with explicit UI/HTML detection."""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:  # nosec B310 (config-controlled local AnyTXT HTTP service)
            raw = response.read(max_bytes + 1)
            headers = getattr(response, "headers", {})
            content_type = (headers.get("content-type") or "").lower()
            if len(raw) > max_bytes:
                raise AnyTxtEndpointError(
                    f"Response exceeded {max_bytes} bytes; raise anytxt_max_response_bytes if needed.",
                    code=ErrorCodes.RESPONSE_TOO_LARGE,
                )
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise AnyTxtEndpointError(
                "AnyTXT is reachable, but the configured endpoint returned 404. The current AnyTXT build may not be exposing the expected HTTP search API."
            ) from exc
        raise

    stripped = raw.lstrip()
    if "html" in content_type or stripped.startswith((b"<!DOCTYPE html", b"<html", b"<HTML")):
        raise AnyTxtEndpointError(
            "AnyTXT returned HTML instead of JSON. This is the web UI endpoint, not the bridge-compatible HTTP search API."
        )
    try:
        data = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise AnyTxtEndpointError(f"Invalid JSON ({exc})", code=ErrorCodes.INVALID_RESPONSE) from exc
    return cast(Dict[str, Any], data)


def _query_anytxt_search_count(url: str, query: str, *, max_bytes: int) -> int:
    """Use AnyTXT's Search method to probe the endpoint and return a best-effort match count."""
    if _anytxt_uses_legacy_search(url):
        sep = "&" if urllib.parse.urlparse(url).query else "?"
        req = urllib.request.Request(f"{url}{sep}q={urllib.parse.quote(query)}")
        data = _load_anytxt_json_response(req, timeout=_subprocess_timeout(), max_bytes=max_bytes)
        count = _extract_anytxt_count(data)
        if count is None and _has_anytxt_result_container(data):
            count = len(_extract_anytxt_result_items(data))
        if count is None:
            raise AnyTxtEndpointError("AnyTXT JSON response did not contain a recognised result count.", code=ErrorCodes.INVALID_RESPONSE)
        return count

    data = _query_anytxt_rpc(
        url,
        "ATRpcServer.Searcher.V1.Search",
        {
            "pattern": query,
            "filterDir": "*",
            "filterExt": "*",
            "lastModifyBegin": 0,
            "lastModifyEnd": 2147483647,
        },
        max_bytes=max_bytes,
    )
    count = _extract_anytxt_count(data)
    if count is None and _has_anytxt_result_container(data):
        count = len(_extract_anytxt_result_items(data))
    if count is None:
        raise AnyTxtEndpointError("AnyTXT JSON response did not contain a recognised result count.", code=ErrorCodes.INVALID_RESPONSE)
    return count


def _query_anytxt_ocr(url: str, file_path: str, *, max_bytes: int) -> Dict[str, Any]:
    """Use AnyTXT's OCR method and return the raw JSON payload."""
    if _anytxt_uses_legacy_search(url):
        raise AnyTxtEndpointError("AnyTXT OCR requires the JSON-RPC endpoint.")
    data = _query_anytxt_rpc(
        url,
        "ATRpcServer.Searcher.V1.OCR",
        {"file": file_path},
        max_bytes=max_bytes,
    )
    _validate_anytxt_helper_result(data)
    return data


def _query_anytxt_sync_index(url: str, folder: str, *, max_bytes: int) -> Dict[str, Any]:
    """Use AnyTXT's SyncIndex method and return the raw JSON payload."""
    if _anytxt_uses_legacy_search(url):
        raise AnyTxtEndpointError("AnyTXT SyncIndex requires the JSON-RPC endpoint.")
    data = _query_anytxt_rpc(
        url,
        "ATRpcServer.Searcher.V1.SyncIndex",
        {"folder": folder},
        max_bytes=max_bytes,
    )
    _validate_anytxt_helper_result(data)
    return data


def _validate_anytxt_helper_result(data: Dict[str, Any]) -> None:
    if isinstance(data, dict) and data.get("error") is not None:
        raise AnyTxtEndpointError("AnyTXT rejected the JSON-RPC request.", code=ErrorCodes.BACKEND_ERROR)
    if not isinstance(data, dict) or "result" not in data:
        raise AnyTxtEndpointError("AnyTXT returned no JSON-RPC result.", code=ErrorCodes.INVALID_RESPONSE)


def _anytxt_windows_path(raw_path: str, *, folder: bool = False) -> str:
    """Authorise the locally visible target and send its canonical Windows drive path."""
    local_path = resolve_path(raw_path, "wsl")
    if not os.path.isabs(local_path) or looks_like_windows_abs_path(local_path):
        raise AnyTxtEndpointError("Use an absolute path on a Windows drive visible to WSL.", code=ErrorCodes.PATH_TRANSLATION_FAILED)
    try:
        target = os.path.realpath(local_path, strict=True)
    except (OSError, ValueError) as exc:
        raise AnyTxtEndpointError("The requested path could not be inspected.", code=ErrorCodes.PATH_BLOCKED) from exc
    if not is_path_allowed(target, "wsl", recursive=folder):
        raise AnyTxtEndpointError("Access to the resolved path or subtree is blocked.", code=ErrorCodes.PATH_BLOCKED)

    windows_path = resolve_path(target, "windows")
    if not re.fullmatch(r"[A-Za-z]:[\\/][^:]+", windows_path):
        raise AnyTxtEndpointError("The resolved path must be on a local Windows drive.", code=ErrorCodes.PATH_TRANSLATION_FAILED)
    if folder:
        _check_anytxt_sync_tree(target)
    elif not os.path.isfile(target):
        raise AnyTxtEndpointError("OCR requires a regular file.", code=ErrorCodes.PATH_BLOCKED)
    return windows_path


def _check_anytxt_sync_tree(folder: str) -> None:
    limit = lim("max_catalog_lines")
    checked = 0
    pending = [folder]
    try:
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    checked += 1
                    if checked > limit:
                        raise AnyTxtEndpointError("Folder exceeds the scope check limit. Choose a narrower folder.", code=ErrorCodes.PATH_BLOCKED)
                    if entry.is_symlink() or not is_path_allowed(entry.path, "wsl"):
                        raise AnyTxtEndpointError("Folder contains a link or a protected entry.", code=ErrorCodes.PATH_BLOCKED)
                    if entry.is_dir(follow_symlinks=False):
                        if os.path.ismount(entry.path):
                            raise AnyTxtEndpointError("Folder contains a mounted filesystem.", code=ErrorCodes.PATH_BLOCKED)
                        pending.append(entry.path)
                    elif not entry.is_file(follow_symlinks=False):
                        raise AnyTxtEndpointError("Folder contains a non-regular entry.", code=ErrorCodes.PATH_BLOCKED)
    except OSError as exc:
        raise AnyTxtEndpointError("The entire folder could not be inspected.", code=ErrorCodes.PATH_BLOCKED) from exc


def anytxt_ocr(file_path: str) -> Dict[str, Any]:
    """Run AnyTXT OCR for an image file and return a structured bridge response."""
    cap_anytxt = lim("anytxt_max_response_bytes")
    raw_path = (file_path or "").strip()
    meta: Dict[str, Any] = {"anytxt_url": anytxt_search_url(), "file": raw_path}
    if not raw_path:
        return _query_required_response(source="anytxt-ocr", meta=meta)

    if not backend_enabled("anytxt"):
        return error_response(code=ErrorCodes.BACKEND_DISABLED, message="AnyTXT is disabled.", source="windows-anytxt", meta=meta)
    try:
        normalized_path = _anytxt_windows_path(raw_path)
    except AnyTxtEndpointError as exc:
        return error_response(code=exc.code, message=str(exc), source="windows-anytxt", path=raw_path, meta=meta)
    results: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    used_url = ""
    last_err: Optional[BaseException] = None

    for url in get_effective_anytxt_urls():
        try:
            data = _query_anytxt_ocr(url, normalized_path, max_bytes=cap_anytxt)
            text = _extract_anytxt_snippet(data)
            results.append(
                {
                    "type": "ocr_result",
                    "path": normalized_path,
                    "raw_path": raw_path,
                    "text": text,
                    "response": data,
                    "source": "windows-anytxt",
                }
            )
            used_url = url
            _record_anytxt_runtime_url(url, source="anytxt-ocr", probe_query=normalized_path)
            break
        except (OSError, urllib.error.URLError, AnyTxtEndpointError) as exc:
            last_err = exc
            continue

    if used_url:
        meta["anytxt_url_used"] = used_url
        return success_response(results=results, errors=errors, warnings=warnings, meta=meta)

    if isinstance(last_err, AnyTxtEndpointError):
        return error_response(code=last_err.code, message=str(last_err), source="windows-anytxt", meta=meta)
    if last_err is not None and _is_timeout_error(last_err):
        return error_response(code=ErrorCodes.BACKEND_TIMEOUT, message="AnyTXT OCR timed out.", source="windows-anytxt", meta=meta)
    return error_response(code=ErrorCodes.BACKEND_ERROR, message=str(last_err or "AnyTXT OCR failed."), source="windows-anytxt", meta=meta)


def anytxt_sync_index(folder: str, is_confirmed: bool = False) -> Dict[str, Any]:
    """Ask AnyTXT to sync a folder into its index and return a structured bridge response."""
    raw_folder = (folder or "").strip()
    url = anytxt_search_url()
    meta: Dict[str, Any] = {"anytxt_url": url, "folder": raw_folder}
    if not raw_folder:
        return _query_required_response(source="anytxt-sync-index", meta=meta)

    if not backend_enabled("anytxt"):
        return error_response(code=ErrorCodes.BACKEND_DISABLED, message="AnyTXT is disabled.", source="windows-anytxt", meta=meta)
    if is_confirmed is not True:
        return error_response(
            code=ErrorCodes.WRITE_CONFIRMATION_REQUIRED,
            message="Pass is_confirmed=True after reviewing the entire folder to index.",
            source="windows-anytxt",
            path=raw_folder,
            meta=meta,
        )
    try:
        normalized_folder = _anytxt_windows_path(raw_folder, folder=True)
    except AnyTxtEndpointError as exc:
        return error_response(code=exc.code, message=str(exc), source="windows-anytxt", path=raw_folder, meta=meta)
    try:
        data = _query_anytxt_sync_index(url, normalized_folder, max_bytes=lim("anytxt_max_response_bytes"))
    except (AnyTxtEndpointError, OSError, UnicodeError) as exc:
        if isinstance(exc, AnyTxtEndpointError):
            code = exc.code
            if code not in {ErrorCodes.INVALID_RESPONSE, ErrorCodes.RESPONSE_TOO_LARGE}:
                return error_response(code=code, message=str(exc), source="windows-anytxt", meta=meta)
        elif isinstance(exc, UnicodeError):
            code = ErrorCodes.INVALID_RESPONSE
        else:
            code = ErrorCodes.BACKEND_TIMEOUT if _is_timeout_error(exc) else ErrorCodes.BACKEND_ERROR
        return error_response(
            code=code,
            message="AnyTXT did not confirm the index request. Check its status before retrying.",
            source="windows-anytxt",
            details={"outcome": "unknown"},
            meta=meta,
        )
    meta["anytxt_url_used"] = url
    return success_response(results=[{
        "type": "sync_index_result",
        "path": normalized_folder,
        "raw_path": raw_folder,
        "response": data,
        "source": "windows-anytxt",
    }], meta=meta)


def _query_anytxt_hits(url: str, query: str, *, limit: int, offset: int, max_bytes: int, hydrate_fragments: bool = False) -> List[Dict[str, Any]]:
    if _anytxt_uses_legacy_search(url):
        sep = "&" if urllib.parse.urlparse(url).query else "?"
        req = urllib.request.Request(f"{url}{sep}q={urllib.parse.quote(query)}")
        data = _load_anytxt_json_response(req, timeout=_subprocess_timeout(), max_bytes=max_bytes)
        if not _has_anytxt_result_container(data):
            raise AnyTxtEndpointError("AnyTXT JSON response did not contain a recognised result list.", code=ErrorCodes.INVALID_RESPONSE)
        legacy_hits: List[Dict[str, Any]] = []
        for item in _extract_anytxt_result_items(data):
            hit = _extract_anytxt_hit(item)
            if hit is not None:
                legacy_hits.append(hit)
        return legacy_hits

    try:
        data = _query_anytxt_rpc(
            url,
            "ATRpcServer.Searcher.V1.GetResult",
            {
                "pattern": query,
                "filterDir": "*",
                "filterExt": "*",
                "lastModifyBegin": 0,
                "lastModifyEnd": 2147483647,
                "limit": str(limit),
                "offset": offset,
                "order": 0,
            },
            max_bytes=max_bytes,
        )
        if not _has_anytxt_result_container(data):
            raise AnyTxtEndpointError("AnyTXT JSON response did not contain a recognised result list.", code=ErrorCodes.INVALID_RESPONSE)
        rpc_hits: List[Dict[str, Any]] = []
        for item in _extract_anytxt_result_items(data):
            hit = _extract_anytxt_hit(item)
            if hit is not None:
                rpc_hits.append(hit)
        if hydrate_fragments and rpc_hits:
            _hydrate_anytxt_snippets(url, query, rpc_hits, max_bytes=max_bytes)
        if rpc_hits or _has_anytxt_result_container(data):
            return rpc_hits
    except AnyTxtEndpointError as exc:
        if exc.code == ErrorCodes.INVALID_RESPONSE:
            raise

    parsed = urllib.parse.urlparse(url)
    base = urllib.parse.urlunparse(parsed._replace(path="", params="", query="", fragment=""))

    def _open(req: urllib.request.Request) -> str:
        with urllib.request.urlopen(req, timeout=_subprocess_timeout()) as response:  # nosec B310 (config-controlled local AnyTXT HTML UI)
            raw = response.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise AnyTxtEndpointError(
                    f"Response exceeded {max_bytes} bytes; raise anytxt_max_response_bytes if needed.",
                    code=ErrorCodes.RESPONSE_TOO_LARGE,
                )
            return decode_windows_output(raw)

    root_html = _open(urllib.request.Request(base, headers={"Accept": "text/html,application/xhtml+xml"}))
    token = _extract_anytxt_wt_token(root_html)
    if not token:
        raise AnyTxtEndpointError("AnyTXT returned HTML, but the Wt session token could not be determined.")

    sid = _extract_anytxt_wt_sid(root_html)
    if sid:
        session_url = (
            f"{base}?wtd={token}&sid={sid}&scrW=1024&scrH=768&tz=0"
            "&htmlHistory=true&deployPath=/&request=script&rand=123456"
        )
        session_html = _open(urllib.request.Request(session_url, headers={"Accept": "text/javascript,*/*"}))
    else:
        session_html = _open(urllib.request.Request(f"{base}?wtd={token}&js=no", headers={"Accept": "text/html,application/xhtml+xml"}))

    text_input, select_name, search_signal, drive_options = _extract_anytxt_wt_controls(session_html)
    button_id = _extract_anytxt_wt_search_button_id(session_html)
    ack_id = _extract_anytxt_wt_ack(session_html)
    page_id = _extract_anytxt_wt_page_id(session_html)
    if not text_input or not select_name or not search_signal or not drive_options or not ack_id:
        raise AnyTxtEndpointError("AnyTXT Wt UI controls could not be parsed.")

    wt_hits: List[Dict[str, Any]] = []
    seen = set()
    for drive_value, drive_label in _effective_anytxt_wt_drive_options(drive_options):
        fields: List[Tuple[str, str]] = [
            ("request", "jsupdate"),
            ("signal", search_signal),
            (select_name, drive_value),
            (text_input, query),
            ("focus", text_input),
        ]
        if button_id:
            fields.extend([("tid", button_id), ("type", "click"), ("button", "1")])
        fields.extend([("ackId", ack_id), ("pageId", page_id)])
        req = urllib.request.Request(
            f"{base}?wtd={token}",
            data=urllib.parse.urlencode(fields).encode("utf-8"),
            headers={
                "Accept": "text/javascript,text/html,application/xhtml+xml,*/*",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        page_html = _open(req)
        if "Please input at least 2 letters." in _normalise_anytxt_wt_markup(page_html):
            raise AnyTxtEndpointError("AnyTXT Wt UI rejected the query as too short or empty.", code=ErrorCodes.QUERY_REQUIRED)
        for hit in _extract_anytxt_wt_results(page_html):
            hit.setdefault("drive", drive_label or drive_value or "All Files")
            key = (canonical_path(str(hit.get("path") or "")), str(hit.get("snippet") or ""))
            if key in seen:
                continue
            seen.add(key)
            wt_hits.append(hit)
    return wt_hits


def _subprocess_timeout() -> float:
    return command_timeout_seconds()


def _powershell_single_quote(value: str) -> str:
    """Return a PowerShell-safe single-quoted string literal."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    else:
        value = str(value)
    return "'" + value.replace("'", "''") + "'"


def _run_everything_windows_command(args: List[str], *, timeout: float) -> subprocess.CompletedProcess:
    """Run Everything via PowerShell so WSL Python does not talk to es.exe directly.

    Direct `subprocess.run([es.exe, ...])` can hang under WSL interop even when
    the same command works from a shell. Wrapping the call in PowerShell keeps the
    bridge on a more reliable Windows execution path.
    """
    es_exe = resolve_es_exe()
    if not es_exe:
        raise OSError("es.exe not found")
    es_exe_win = resolve_path(es_exe, "windows") if not looks_like_windows_abs_path(es_exe) else es_exe
    if isinstance(es_exe_win, bytes):
        es_exe_win = es_exe_win.decode("utf-8", "replace")
    if not str(es_exe_win).strip():
        es_exe_win = es_exe
    ps_parts = ["&", _powershell_single_quote(es_exe_win)]
    ps_parts.extend(_powershell_single_quote(str(arg)) for arg in args)
    ps_command = " ".join(ps_parts)
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", ps_command],
        capture_output=True,
        timeout=timeout,
    )


def _normalized_query(query: str) -> str:
    return (query or "").strip()


def _query_required_response(*, source: str, meta: Dict[str, Any]) -> Dict[str, Any]:
    return error_response(
        code=ErrorCodes.QUERY_REQUIRED,
        message="Query must not be blank.",
        source=source,
        meta=meta,
    )


def _wsl_grep_command(query: str, root: str) -> List[str]:
    # -m 2: limit to 2 matches per file to keep results concise and fast
    cmd = ["grep", "-rni", "-m", "2"]
    # grep matches --exclude-dir against basenames, so use `mnt` when searching from `/`.
    if canonical_path(root) == "/":
        cmd.append("--exclude-dir=mnt")
    cmd.extend(["-F", "-e", query, "--", root])
    return cmd


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError):
            return True
        return "timed out" in str(reason).lower()
    return "timed out" in str(exc).lower()


def grep_line_file_path(grep_line: str) -> Optional[str]:
    """Extract the file path from a standard grep result line."""
    m = _GREP_LINE_RE.match(grep_line)
    return m.group(1) if m else None


def decode_windows_output(raw: bytes) -> str:
    """Decode Windows CLI output with pragmatic fallback encodings."""
    for encoding in ("utf-8", "cp1252", "utf-16le"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


_ES_EXE_CACHE: Optional[str] = None


def resolve_es_exe() -> Optional[str]:
    """Locate Everything's `es.exe` from standard paths or Windows PATH.

    The entire resolution runs under ``_CACHE_LOCK`` to prevent redundant
    subprocess spawns from concurrent threads.
    """
    global _ES_EXE_CACHE
    with _CACHE_LOCK:
        if _ES_EXE_CACHE is not None and os.path.exists(_ES_EXE_CACHE):
            return _ES_EXE_CACHE
        _ES_EXE_CACHE = None
        candidates = [
            "/mnt/c/Program Files/Everything/es.exe",
            "/mnt/c/Program Files (x86)/Everything/es.exe",
        ]
        for candidate in candidates:
            if os.path.exists(candidate):
                _ES_EXE_CACHE = candidate
                return candidate
        cmd_exe = "/mnt/c/Windows/System32/cmd.exe"
        if os.path.exists(cmd_exe):
            try:
                result = subprocess.run([cmd_exe, "/c", "where", "es.exe"], capture_output=True, timeout=_subprocess_timeout())
                output = decode_windows_output(result.stdout)
                for line in output.splitlines():
                    if line.strip().lower().endswith("es.exe"):
                        wsl = resolve_path(line.strip(), "wsl")
                        if wsl and os.path.exists(wsl):
                            _ES_EXE_CACHE = wsl
                            return wsl
            except (OSError, subprocess.TimeoutExpired):
                pass
        return None


def everything_help_text(force_reload: bool = False) -> str:
    global _EVERYTHING_HELP_CACHE
    with _CACHE_LOCK:
        if _EVERYTHING_HELP_CACHE is not None and not force_reload:
            return _EVERYTHING_HELP_CACHE
        es_exe = resolve_es_exe()
        if not es_exe:
            _EVERYTHING_HELP_CACHE = ""
            return ""
        try:
            result = _run_everything_windows_command(["-help"], timeout=_subprocess_timeout())
        except (OSError, subprocess.TimeoutExpired):
            _EVERYTHING_HELP_CACHE = ""
            return ""
        payload = result.stdout or result.stderr or b""
        text = decode_windows_output(payload)
        _EVERYTHING_HELP_CACHE = text
        return text


def everything_supports_native_paging() -> bool:
    help_text = everything_help_text()
    return "-viewport-offset" in help_text and "-viewport-count" in help_text


def _everything_command(
    es_exe: str,
    query: str,
    exact_match: bool,
    limit: int,
    offset: int,
    *,
    allow_native_paging: bool,
) -> Tuple[List[str], bool]:
    supports_paging = allow_native_paging and everything_supports_native_paging()
    cmd = [es_exe]
    if supports_paging:
        cmd.extend(["-json", "-full-path-and-name", "-viewport-offset", str(offset), "-viewport-count", str(limit + 1)])
    cmd.append(_everything_search_arg(query, exact_match))
    return cmd, supports_paging


def _parse_everything_results(raw: bytes, *, native_paging: bool) -> List[str]:
    if not raw:
        return []
    output = decode_windows_output(raw)
    if not native_paging:
        return [line.strip() for line in output.strip().splitlines() if line.strip()]
    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        return []
    rows: List[str] = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            filename = str(item.get("filename", "")).strip()
            if filename:
                rows.append(filename)
    return rows


def _everything_search_arg(query: str, exact_match: bool) -> str:
    if exact_match:
        return query
    q = query.strip()
    if not q:
        return q
    if any(c in q for c in ("*", "?", '"')):
        return q
    return f"*{q}*"


def _escape_find_glob(query: str) -> str:
    """Escape characters that ``find -iname`` interprets as glob metacharacters."""
    for ch in ("\\", "[", "]"):
        query = query.replace(ch, f"\\{ch}")
    return query


def _wsl_locator_full_root_allowed() -> bool:
    sec = get_bridge_config().get("security", {})
    if bool(sec.get("allow_wsl_locator_from_filesystem_root", False)):
        return True
    return os.environ.get("BRIDGE_SEARCH_ALLOW_ROOT_LOCATOR", "").strip() == "1"


def _wsl_filename_find_root() -> str:
    return "/" if _wsl_locator_full_root_allowed() else os.path.expanduser("~")


def _wsl_locate_db_path() -> str:
    override = os.environ.get("BRIDGE_SEARCH_LOCATE_DB_PATH", "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(os.path.expanduser("~"), ".cache", "bridge-search", "wsl-locate.db")


def _parse_locate_db_header(header_line: str) -> Tuple[float, str]:
    ts = 0.0
    root = ""
    # Use partition to handle spaces in root path correctly
    if "generated_at=" in header_line:
        ts_part = header_line.partition("generated_at=")[2].split(None, 1)[0]
        try:
            ts = float(ts_part)
        except ValueError:
            ts = 0.0
    if "root=" in header_line:
        root = header_line.partition("root=")[2].strip()
    return ts, root


def _wsl_locate_db_is_stale(db_path: str, search_root: str, max_age_seconds: float = 86400.0) -> bool:
    if not os.path.isfile(db_path):
        return True
    try:
        with open(db_path, "r", encoding="utf-8") as handle:
            header = handle.readline()
    except OSError:
        return True
    if not header.startswith("# "):
        return True
    generated_at, indexed_root = _parse_locate_db_header(header[2:])
    if generated_at <= 0:
        return True
    if canonical_path(indexed_root or "") != canonical_path(search_root):
        return True
    return (time.time() - generated_at) >= max_age_seconds


def _build_wsl_locate_db(db_path: str, search_root: str) -> None:
    db_dir = os.path.dirname(db_path)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    tmp_path = f"{db_path}.tmp"
    root_is_fs = canonical_path(search_root) == "/"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        handle.write(f"# generated_at={time.time()} root={search_root}\n")
        for current_root, dirs, files in os.walk(search_root, onerror=lambda _err: None):
            if root_is_fs:
                dirs[:] = [d for d in dirs if d not in ("mnt", "proc", "sys", "dev", "run")]
            if path_allowed_for_search_result(current_root):
                handle.write(f"{current_root}\n")
            for name in files:
                full_path = os.path.join(current_root, name)
                if path_allowed_for_search_result(full_path):
                    handle.write(f"{full_path}\n")
    os.replace(tmp_path, db_path)


def _schedule_wsl_locate_refresh(db_path: str, search_root: str) -> bool:
    """Schedule a non-blocking locate DB refresh; returns True when a new job starts."""
    with _WSL_LOCATE_REFRESH_LOCK:
        if db_path in _WSL_LOCATE_REFRESH_IN_FLIGHT:
            return False
        _WSL_LOCATE_REFRESH_IN_FLIGHT.add(db_path)

    def _worker() -> None:
        try:
            _build_wsl_locate_db(db_path, search_root)
        except OSError:
            # Best-effort async refresh; query path should continue with stale data.
            pass
        finally:
            with _WSL_LOCATE_REFRESH_LOCK:
                _WSL_LOCATE_REFRESH_IN_FLIGHT.discard(db_path)

    t = threading.Thread(
        target=_worker,
        name="bridge-search-wsl-locate-refresh",
        daemon=True,
    )
    t.start()
    return True


def _wsl_locate_search(
    query: str,
    search_root: str,
    exact_match: bool,
    page_cap: int,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], bool, bool]:
    l_results: List[Dict[str, Any]] = []
    l_errors: List[Dict[str, Any]] = []
    l_warnings: List[Dict[str, Any]] = []
    truncated = False
    refresh_scheduled = False
    db_path = _wsl_locate_db_path()
    stale = _wsl_locate_db_is_stale(db_path, search_root)
    if stale:
        started = _schedule_wsl_locate_refresh(db_path, search_root)
        with _WSL_LOCATE_REFRESH_LOCK:
            refresh_scheduled = db_path in _WSL_LOCATE_REFRESH_IN_FLIGHT
        if started:
            l_warnings.append(
                make_issue(
                    code=ErrorCodes.BACKEND_UNAVAILABLE,
                    message="WSL locate database is stale or missing; background refresh scheduled. Serving cached results when available.",
                    source="wsl-locate",
                )
            )

    needle = query.lower()
    if not os.path.isfile(db_path):
        return l_results, l_errors, l_warnings, truncated, refresh_scheduled

    try:
        with open(db_path, "r", encoding="utf-8") as handle:
            # Skip metadata header line.
            handle.readline()
            for raw in handle:
                path = raw.strip()
                if not path:
                    continue
                name = os.path.basename(path)
                matched = name.lower() == needle if exact_match else needle in name.lower()
                if matched and path_allowed_for_search_result(path):
                    if len(l_results) >= page_cap:
                        truncated = True
                        break
                    l_results.append(
                        {
                            "type": "search_hit",
                            "path": path,
                            "raw_path": path,
                            "source": "wsl-locate",
                        }
                    )
    except OSError as exc:
        issue = make_issue(
            code=ErrorCodes.BACKEND_UNAVAILABLE if stale else ErrorCodes.BACKEND_ERROR,
            message=f"WSL locate database read failed: {exc}",
            source="wsl-locate",
        )
        if stale:
            l_warnings.append(issue)
        else:
            l_errors.append(issue)
            return l_results, l_errors, l_warnings, truncated, refresh_scheduled

    return l_results, l_errors, l_warnings, truncated, refresh_scheduled


def _wsl_grep_root_allowed(wsl_search_path: str) -> Tuple[bool, str]:
    canon = canonical_path(resolve_path(wsl_search_path, "wsl"))
    cfg_allow = bool(get_bridge_config().get("security", {}).get("allow_grep_from_filesystem_root", False))
    env_allow = os.environ.get("BRIDGE_SEARCH_ALLOW_ROOT_GREP", "").strip() == "1"
    if canon.rstrip(os.sep) == "/" and not cfg_allow and not env_allow:
        return False, "Refusing grep from '/'. Set allow_grep_from_filesystem_root in config/bridge-search.config.json, or BRIDGE_SEARCH_ALLOW_ROOT_GREP=1, or use a narrower wsl_search_path."
    if not is_path_allowed(wsl_search_path, "wsl"):
        return False, "Search root path not allowed."
    if not os.path.isdir(canon):
        return False, "wsl_search_path must be an existing directory."
    return True, canon


def system_locator(query: str, target_env: str = "windows", exact_match: bool = False, limit: int = 100, offset: int = 0) -> Dict[str, Any]:
    """Search for files and folders via Everything and optional WSL find backends."""
    cap_limit = lim("max_limit")
    cap_offset = lim("max_offset")
    cap_loc = lim("max_locator_results")
    limit = clamp_int(limit, 1, cap_limit)
    offset = clamp_int(offset, 0, cap_offset)
    page_cap = min(cap_loc, offset + limit + 1)
    wants_win = target_env in ("windows", "everywhere")
    wants_wsl = target_env in ("wsl", "everywhere")
    run_everything = wants_win and backend_enabled("everything")
    run_wsl_locate = wants_wsl and backend_enabled("wsl_locate")
    run_wsl_find = wants_wsl and backend_enabled("wsl_find")
    meta: Dict[str, Any] = {
        "filename_backends": {
            "everything": run_everything,
            "wsl_locate": run_wsl_locate,
            "wsl_find": run_wsl_find,
        },
        "offset": offset,
        "limit": limit,
    }
    if run_wsl_locate:
        meta["wsl_locate_refresh_scheduled"] = False
    query = _normalized_query(query)
    if not query:
        return _query_required_response(source="locator", meta=meta)
    if not run_everything and not run_wsl_locate and not run_wsl_find:
        return error_response(code=ErrorCodes.BACKEND_DISABLED, message="No filename search backend enabled for this target_env.", source="locator", meta=meta)
    results: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    truncated = False

    def append_result(item: Dict[str, Any]) -> None:
        nonlocal truncated
        if len(results) >= page_cap:
            truncated = True
            return
        results.append(item)

    def everything_worker() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], bool, bool]:
        e_results: List[Dict[str, Any]] = []
        e_errors: List[Dict[str, Any]] = []
        e_warnings: List[Dict[str, Any]] = []
        e_truncated = False
        native_paging = False
        try:
            es_exe = resolve_es_exe()
            if not es_exe:
                e_errors.append(make_issue(code=ErrorCodes.BACKEND_UNAVAILABLE, message="es.exe not found. Check Everything installation or Windows PATH.", source="windows-everything"))
            else:
                cmd, native_paging = _everything_command(
                    es_exe,
                    query,
                    exact_match,
                    limit,
                    offset,
                    allow_native_paging=not run_wsl_find,
                )
                process = _run_everything_windows_command(cmd[1:], timeout=_subprocess_timeout())
                if process.returncode == 0 and process.stdout:
                    lines = _parse_everything_results(process.stdout, native_paging=native_paging)
                    for line in lines:
                        if len(e_results) >= page_cap:
                            e_truncated = True
                            break
                        raw_path = line.strip()
                        if not raw_path:
                            continue
                        mapped = resolve_path(raw_path, "wsl") if looks_like_windows_abs_path(raw_path) else raw_path
                        if not path_allowed_for_search_result(mapped):
                            continue
                        if mapped == raw_path and looks_like_windows_abs_path(raw_path):
                            e_warnings.append(make_issue(code=ErrorCodes.PATH_TRANSLATION_FAILED, message=f"Could not translate Windows path to WSL form: {raw_path}", source="windows-everything", path=raw_path))
                        e_results.append({"type": "search_hit", "path": mapped, "raw_path": raw_path, "source": "windows-everything"})
                        if native_paging and len(e_results) >= limit + 1:
                            break
                elif process.stderr:
                    e_errors.append(make_issue(code=ErrorCodes.BACKEND_ERROR, message=decode_windows_output(process.stderr).strip(), source="windows-everything"))
        except subprocess.TimeoutExpired:
            e_errors.append(make_issue(code=ErrorCodes.BACKEND_TIMEOUT, message="Everything query timed out.", source="windows-everything"))
        except OSError as exc:
            e_errors.append(make_issue(code=ErrorCodes.BACKEND_ERROR, message=str(exc), source="windows-everything"))
        return e_results, e_errors, e_warnings, e_truncated, native_paging

    def wsl_find_worker() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], bool]:
        f_results: List[Dict[str, Any]] = []
        f_errors: List[Dict[str, Any]] = []
        f_warnings: List[Dict[str, Any]] = []
        f_truncated = False
        try:
            escaped = _escape_find_glob(query)
            pattern = escaped if exact_match else f"*{escaped}*"
            search_root = _wsl_filename_find_root()
            cmd = ["find", "/", "-path", "/mnt", "-prune", "-o", "-iname", pattern, "-print"] if search_root == "/" else ["find", search_root, "-iname", pattern, "-print"]
            process = subprocess.run(cmd, capture_output=True, text=True, timeout=_subprocess_timeout())
            if process.stdout:
                for line in process.stdout.strip().split("\n"):
                    if len(f_results) >= page_cap:
                        f_truncated = True
                        break
                    path = line.strip()
                    if not path or not path_allowed_for_search_result(path):
                        continue
                    f_results.append({"type": "search_hit", "path": path, "raw_path": path, "source": "wsl-find"})
            if process.returncode not in (0, 1) and process.stderr:
                f_errors.append(make_issue(code=ErrorCodes.BACKEND_ERROR, message=process.stderr.strip(), source="wsl-find"))
        except subprocess.TimeoutExpired:
            f_errors.append(make_issue(code=ErrorCodes.BACKEND_TIMEOUT, message="WSL find query timed out.", source="wsl-find"))
        except OSError as exc:
            f_errors.append(make_issue(code=ErrorCodes.BACKEND_ERROR, message=str(exc), source="wsl-find"))
        return f_results, f_errors, f_warnings, f_truncated

    with ThreadPoolExecutor(max_workers=3) as executor:
        e_future = executor.submit(everything_worker) if run_everything else None
        l_future = None
        if run_wsl_locate:
            search_root = _wsl_filename_find_root()
            l_future = executor.submit(_wsl_locate_search, query, search_root, exact_match, page_cap)
        f_future = executor.submit(wsl_find_worker) if run_wsl_find else None

        if e_future:
            e_results, e_errors, e_warnings, e_truncated, native_paging = e_future.result()
            meta["everything_native_paging"] = native_paging
            errors.extend(e_errors)
            warnings.extend(e_warnings)
            for r in e_results:
                append_result(r)
            if e_truncated:
                truncated = True

        if l_future and not truncated and len(results) < page_cap:
            l_results, l_errors, l_warnings, l_truncated, l_refresh_scheduled = l_future.result()
            errors.extend(l_errors)
            warnings.extend(l_warnings)
            if l_refresh_scheduled:
                meta["wsl_locate_refresh_scheduled"] = True
            for r in l_results:
                append_result(r)
            if l_truncated:
                truncated = True

        if f_future and not truncated and len(results) < page_cap:
            f_results, f_errors, f_warnings, f_truncated = f_future.result()
            # If we already have results but wsl_find timed out, demote the error to a warning
            if results and any(e["code"] == ErrorCodes.BACKEND_TIMEOUT for e in f_errors):
                for e in f_errors:
                    if e["code"] == ErrorCodes.BACKEND_TIMEOUT:
                        warnings.append(make_issue(code=ErrorCodes.BACKEND_TIMEOUT_PARTIAL, message=f"WSL find timed out, results may be incomplete. {e['message']}", source="wsl-find"))
                    else:
                        errors.append(e)
            else:
                errors.extend(f_errors)
            
            warnings.extend(f_warnings)
            for r in f_results:
                append_result(r)
            if f_truncated:
                truncated = True

    # Deduplicate results (Everything + WSL find can return the same path)
    deduped_results: List[Dict[str, Any]] = []
    seen_paths: Dict[str, str] = {}
    duplicates_skipped = 0
    for row in results:
        norm = canonical_path(row["path"])
        seen_source = seen_paths.get(norm)
        if seen_source is not None and seen_source != row.get("source"):
            duplicates_skipped += 1
            continue
        seen_paths.setdefault(norm, row.get("source", ""))
        deduped_results.append(row)
    results = deduped_results
    if duplicates_skipped:
        meta["duplicate_hits_ignored"] = duplicates_skipped

    meta["has_more"] = len(results) > limit if meta.get("everything_native_paging") else len(results) > offset + limit
    if truncated or meta.get("everything_native_paging"):
        meta["total_found_is_lower_bound"] = True
    if truncated or len(results) >= cap_loc:
        meta["truncated"] = True
        meta["note"] = f"Combined results capped at {cap_loc} paths."
    if allowlist_filters_search_results():
        meta["allowlist_filtered_search_results"] = True
    page_results = results[:limit] if meta.get("everything_native_paging") else results[offset : offset + limit]
    if meta.get("everything_native_paging"):
        meta["total_found"] = offset + len(page_results)
        meta["returned_count"] = len(page_results)
        meta["total_found_exact"] = False
        meta["note"] = (
            meta.get("note", "") + (" " if meta.get("note") else "") +
            "Everything native paging reports a lower-bound total_found, not an exact total."
        )
    else:
        meta["total_found"] = len(results)
        meta["returned_count"] = len(page_results)
        meta["total_found_exact"] = not meta.get("total_found_is_lower_bound", False)
    return success_response(results=page_results, errors=errors, warnings=warnings, meta=meta)


def content_locator(query: str, target_env: str = "everywhere", wsl_search_path: str = "", limit: int = 50, offset: int = 0) -> Dict[str, Any]:
    """Search file contents via AnyTXT and optional WSL grep backends."""
    cap_limit = lim("max_limit")
    cap_offset = lim("max_offset")
    cap_loc = lim("max_locator_results")
    cap_anytxt = lim("anytxt_max_response_bytes")
    limit = clamp_int(limit, 1, cap_limit)
    offset = clamp_int(offset, 0, cap_offset)
    page_cap = min(cap_loc, offset + limit + 1)
    eff_root = wsl_search_path.strip() or os.path.expanduser("~")
    wants_wsl = target_env in ("wsl", "everywhere")
    wants_anytxt = target_env in ("windows", "everywhere")
    run_wsl = wants_wsl and backend_enabled("wsl_grep")
    run_anytxt = wants_anytxt and backend_enabled("anytxt")
    meta: Dict[str, Any] = {"content_backends": {"wsl_grep": run_wsl, "anytxt": run_anytxt}, "offset": offset, "limit": limit, "anytxt_url": anytxt_search_url() if run_anytxt else None}
    query = _normalized_query(query)
    if not query:
        return _query_required_response(source="content-locator", meta=meta)
    if not run_wsl and not run_anytxt:
        return error_response(code=ErrorCodes.BACKEND_DISABLED, message="No content-search backend enabled for this target_env.", source="content-locator", meta=meta)
    results: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []

    def anytxt_worker() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], str]:
        a_results: List[Dict[str, Any]] = []
        a_errors: List[Dict[str, Any]] = []
        a_warnings: List[Dict[str, Any]] = []
        used_url = ""
        last_err = None
        anytxt_ok = False
        effective_urls = get_effective_anytxt_urls()
        for url in effective_urls:
            try:
                hits = _query_anytxt_hits(url, query, limit=page_cap, offset=offset, max_bytes=cap_anytxt, hydrate_fragments=True)
                for item in hits:
                    if len(a_results) >= cap_loc:
                        break
                    raw_path = str(item.get("raw_path") or item.get("path") or "").strip()
                    if not raw_path:
                        continue
                    mapped = resolve_path(raw_path, "wsl") if looks_like_windows_abs_path(raw_path) else raw_path
                    if not path_allowed_for_search_result(mapped):
                        continue
                    if mapped == raw_path and looks_like_windows_abs_path(raw_path):
                        a_warnings.append(make_issue(code=ErrorCodes.PATH_TRANSLATION_FAILED, message=f"Could not translate Windows path to WSL form: {raw_path}", source="windows-anytxt", path=raw_path))
                    hit = dict(item)
                    hit["path"] = mapped
                    hit["raw_path"] = raw_path
                    hit.setdefault("source", "windows-anytxt")
                    a_results.append(hit)
                used_url = url
                anytxt_ok = True
                _record_anytxt_runtime_url(url, source="content-locator", probe_query=query)
                break
            except (OSError, urllib.error.URLError, AnyTxtEndpointError) as exc:
                last_err = exc
                continue
        
        if not anytxt_ok and last_err:
            if isinstance(last_err, AnyTxtEndpointError):
                a_errors.append(make_issue(code=last_err.code, message=str(last_err), source="windows-anytxt"))
            elif _is_timeout_error(last_err):
                a_errors.append(make_issue(code=ErrorCodes.BACKEND_TIMEOUT, message="AnyTXT query timed out.", source="windows-anytxt"))
            else:
                a_errors.append(make_issue(code=ErrorCodes.BACKEND_ERROR, message=str(last_err), source="windows-anytxt"))
        return a_results, a_errors, a_warnings, used_url

    def wsl_grep_worker() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        g_results: List[Dict[str, Any]] = []
        g_errors: List[Dict[str, Any]] = []
        g_warnings: List[Dict[str, Any]] = []
        try:
            ok, root = _wsl_grep_root_allowed(eff_root)
            if not ok:
                g_errors.append(make_issue(code=ErrorCodes.SEARCH_ROOT_BLOCKED, message=root, source="wsl-grep", path=eff_root))
            else:
                cmd = _wsl_grep_command(query, root)
                process = subprocess.run(cmd, capture_output=True, text=True, timeout=_subprocess_timeout())
                if process.stdout:
                    for line in process.stdout.strip().split("\n"):
                        if len(g_results) >= cap_loc:
                            break
                        path_g = grep_line_file_path(line)
                        match = _GREP_LINE_RE.match(line)
                        if path_g is None or match is None or not path_allowed_for_search_result(path_g):
                            continue
                        g_results.append({"type": "content_hit", "path": path_g, "raw_path": path_g, "line_number": int(match.group(2)), "snippet": match.group(3), "source": "wsl-grep"})
                if process.returncode not in (0, 1) and process.stderr:
                    g_errors.append(make_issue(code=ErrorCodes.BACKEND_ERROR, message=process.stderr.strip(), source="wsl-grep"))
        except subprocess.TimeoutExpired:
            g_errors.append(make_issue(code=ErrorCodes.BACKEND_TIMEOUT, message="WSL grep query timed out.", source="wsl-grep"))
        except OSError as exc:
            g_errors.append(make_issue(code=ErrorCodes.BACKEND_ERROR, message=str(exc), source="wsl-grep"))
        return g_results, g_errors, g_warnings

    with ThreadPoolExecutor(max_workers=2) as executor:
        a_future = executor.submit(anytxt_worker) if run_anytxt else None
        g_future = executor.submit(wsl_grep_worker) if run_wsl else None

        if a_future:
            a_results, a_errors, a_warnings, used_url = a_future.result()
            results.extend(a_results)
            if results and any(e["code"] == ErrorCodes.BACKEND_TIMEOUT for e in a_errors):
                for e in a_errors:
                    if e["code"] == ErrorCodes.BACKEND_TIMEOUT:
                        warnings.append(make_issue(code=ErrorCodes.BACKEND_TIMEOUT_PARTIAL, message=f"AnyTXT timed out, results may be incomplete. {e['message']}", source="windows-anytxt"))
                    else:
                        errors.append(e)
            else:
                errors.extend(a_errors)
            
            warnings.extend(a_warnings)
            if used_url:
                meta["anytxt_url_used"] = used_url

        if g_future and len(results) < page_cap:
            g_results, g_errors, g_warnings = g_future.result()
            if results and any(e["code"] == ErrorCodes.BACKEND_TIMEOUT for e in g_errors):
                for e in g_errors:
                    if e["code"] == ErrorCodes.BACKEND_TIMEOUT:
                        warnings.append(make_issue(code=ErrorCodes.BACKEND_TIMEOUT_PARTIAL, message=f"WSL grep timed out, results may be incomplete. {e['message']}", source="wsl-grep"))
                    else:
                        errors.append(e)
            else:
                errors.extend(g_errors)

            warnings.extend(g_warnings)
            results.extend(g_results)

    # Deduplicate across backends keyed on (canonical_path, line_number)
    deduped: List[Dict[str, Any]] = []
    seen_keys: set = set()
    duplicates_skipped = 0
    for row in results:
        line_num = row.get("line_number")
        key = (canonical_path(row["path"]), line_num)
        if line_num is not None and key in seen_keys:
            duplicates_skipped += 1
            continue
        if line_num is not None:
            seen_keys.add(key)
        deduped.append(row)
    results = deduped
    if duplicates_skipped:
        meta["duplicate_content_hits_ignored"] = duplicates_skipped

    meta["total_found"] = len(results)
    meta["has_more"] = len(results) > offset + limit
    if len(results) >= page_cap:
        meta["total_found_is_lower_bound"] = True
    meta["returned_count"] = len(results[offset : offset + limit])
    meta["total_found_exact"] = not meta.get("total_found_is_lower_bound", False)
    if len(results) >= cap_loc:
        meta["truncated"] = True
        meta["note"] = f"Results capped at {cap_loc} lines."
    if allowlist_filters_search_results():
        meta["allowlist_filtered_search_results"] = True
    return success_response(results=results[offset : offset + limit], errors=errors, warnings=warnings, meta=meta)
