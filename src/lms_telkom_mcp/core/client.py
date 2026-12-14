import html
import os
import re
import urllib.parse
from pathlib import Path, PurePosixPath

from . import cache
from .config import CACHE_DIR, LMS_CHECK_URL, LMS_DOMAIN, USER_AGENT
from .responses import SessionExpired, assert_authenticated_lms_response, check_response
from .transport import RestrictedSession

# Moodle keeps one sesskey per session. A rejected key is dropped at once.
SESSKEY_TTL = cache.DAY


def normalize_lms_url(url, base_url=None):
    """Normalize a relative or absolute LMS URL and enforce LMS_DOMAIN hostname."""
    if url is None:
        raise ValueError("LMS URL cannot be None.")
    cleaned = html.unescape(str(url)).strip()
    if not cleaned:
        raise ValueError("LMS URL cannot be empty.")

    effective_base = base_url or f"https://{LMS_DOMAIN}/"
    joined = urllib.parse.urljoin(effective_base, cleaned)
    parsed = urllib.parse.urlparse(joined)

    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme for LMS URL: {joined}")
    if parsed.netloc.lower() not in (LMS_DOMAIN, f"{LMS_DOMAIN}:80", f"{LMS_DOMAIN}:443"):
        raise ValueError(f"Refusing off-domain URL '{joined}' (expected host '{LMS_DOMAIN}').")
    if parsed.scheme != "https" or parsed.port not in (None, 443):
        # Never send MoodleSession over cleartext: upgrade http links to https.
        parsed = parsed._replace(scheme="https", netloc=LMS_DOMAIN)
        joined = urllib.parse.urlunparse(parsed)
    return joined


def parse_content_disposition_filename(content_disposition):
    """Extract filename from RFC 5987 filename*= or standard filename= Content-Disposition header."""
    if not content_disposition:
        return None
    header = str(content_disposition)

    # 1. RFC 5987: filename*=UTF-8''encoded%20name.pdf
    m_star = re.search(r"filename\*\s*=\s*([^;]+)", header, flags=re.IGNORECASE)
    if m_star:
        raw_val = m_star.group(1).strip().strip('"').strip("'")
        parts = raw_val.split("'", 2)
        if len(parts) == 3:
            charset, _lang, encoded = parts
            charset = charset.strip() or "utf-8"
            try:
                decoded = urllib.parse.unquote(encoded, encoding=charset, errors="replace").strip()
            except LookupError:
                decoded = urllib.parse.unquote(encoded, encoding="utf-8", errors="replace").strip()
            if decoded:
                return decoded
        else:
            decoded = urllib.parse.unquote(raw_val).strip()
            if decoded:
                return decoded

    # 2. Quoted filename="..."
    m_quoted = re.search(r'filename\s*=\s*"((?:\\.|[^"\\])*)"', header, flags=re.IGNORECASE)
    if m_quoted:
        val = re.sub(r"\\(.)", r"\1", m_quoted.group(1)).strip()
        if val:
            return val

    # 3. Unquoted filename=token
    m_token = re.search(r"filename\s*=\s*([^;\s]+)", header, flags=re.IGNORECASE)
    if m_token:
        val = m_token.group(1).strip().strip("'").strip('"')
        if val:
            return val

    return None


def extract_filename_from_url(url):
    """Extract URL-decoded basename from a URL path."""
    if not url:
        return None
    parsed = urllib.parse.urlparse(html.unescape(str(url)).strip())
    raw_name = PurePosixPath(parsed.path).name
    decoded = urllib.parse.unquote(raw_name).strip()
    return decoded or None


def _sanitize_filename_component(raw_value, fallback="download.bin"):
    """Sanitize a filename to a single safe path basename without separators or control characters."""
    if raw_value is None:
        return fallback
    text = str(raw_value)
    # Strip control characters first
    text = re.sub(r"[\x00-\x1f\x7f]+", "", text).strip()
    if not text:
        return fallback

    # Normalize Windows backslashes so PurePosixPath/Path splits traversal segments uniformly
    normalized = text.replace("\\", "/")
    # If trailing slashes exist (e.g. "../" or "dir/"), PurePosixPath handles segments cleanly
    base = PurePosixPath(normalized).name
    base = Path(base).name
    base = re.sub(r"[/\\\x00-\x1f\x7f]+", "", base).strip()

    if not base or base in (".", ".."):
        return fallback
    return base


def safe_resolve_target_path(
    out_dir,
    raw_name,
    prefix_on_collision=None,
    used_paths=None,
    content_disposition=None,
    url=None,
    overwrite_existing=False,
):
    """
    Safely resolve a target file path inside out_dir, preventing path traversal and
    disambiguating filename collisions via prefix_on_collision and numeric suffixes.
    """
    base_dir = Path(out_dir).resolve()

    candidate_raw = None
    if content_disposition:
        candidate_raw = parse_content_disposition_filename(content_disposition)
    if not candidate_raw and raw_name is not None and str(raw_name).strip() != "":
        str_raw = str(raw_name).strip()
        if re.match(r"^(?:attachment|inline)\s*;", str_raw, flags=re.IGNORECASE):
            candidate_raw = parse_content_disposition_filename(str_raw)
        elif re.match(r"^https?://", str_raw, flags=re.IGNORECASE):
            candidate_raw = extract_filename_from_url(str_raw)
        else:
            candidate_raw = str_raw
    if not candidate_raw and url:
        candidate_raw = extract_filename_from_url(url)

    safe_name = _sanitize_filename_component(candidate_raw, fallback="download.bin")

    clean_prefix = None
    if prefix_on_collision:
        p_clean = _sanitize_filename_component(prefix_on_collision, fallback="")
        if p_clean:
            clean_prefix = p_clean if p_clean.endswith("_") else f"{p_clean}_"

    tracked_resolved = set()
    if used_paths is not None:
        for existing in used_paths:
            tracked_resolved.add(Path(existing).resolve())

    def _check_candidate(fname):
        cand = base_dir / fname
        if cand.is_symlink():
            resolved_sym = cand.resolve()
            if not resolved_sym.is_relative_to(base_dir):
                raise ValueError(f"Target symlink escapes output directory: {cand}")
        resolved = cand.resolve()
        if not resolved.is_relative_to(base_dir):
            raise ValueError(f"Resolved path escapes output directory: {resolved}")
        disk_conflict = (
            (cand.is_dir() or cand.is_symlink())
            if overwrite_existing
            else (cand.exists() or cand.is_symlink())
        )
        collides = (resolved in tracked_resolved) or disk_conflict
        return cand, resolved, collides

    chosen_path, chosen_resolved, collides = _check_candidate(safe_name)

    if collides:
        stem_source = safe_name
        if clean_prefix:
            prefixed_name = f"{clean_prefix}{safe_name}"
            chosen_path, chosen_resolved, collides = _check_candidate(prefixed_name)
            stem_source = prefixed_name

        if collides:
            p_obj = Path(stem_source)
            stem = p_obj.stem or "download"
            suffix = p_obj.suffix
            idx = 2
            while True:
                numbered_name = f"{stem}_{idx}{suffix}"
                chosen_path, chosen_resolved, collides = _check_candidate(numbered_name)
                if not collides:
                    break
                idx += 1

    if used_paths is not None and hasattr(used_paths, "add"):
        used_paths.add(chosen_resolved)

    return chosen_path


def _redact_sesskey_input_tag(match):
    tag = match.group(0)
    tag = re.sub(
        r'(\bvalue\s*=\s*["\'])[^"\']*(["\'])',
        r"\1REDACTED\2",
        tag,
        flags=re.IGNORECASE,
    )
    tag = re.sub(
        r"(\bvalue\s*=\s*)(?![\"'])[^\s/>]+",
        r'\1"REDACTED"',
        tag,
        flags=re.IGNORECASE,
    )
    return tag


def redact_html_secrets(html_str):
    """Scrub Moodle sesskey values from JSON configs, URLs/query params, and hidden inputs."""
    if not html_str:
        return ""
    text = str(html_str)

    # Moodle embeds a permanent per-user file token in these URLs.
    text = re.sub(r"(tokenpluginfile\.php\\?/)[^/\\\"'\s]+", r"\1REDACTED", text)

    # 1. JSON "sesskey":"..." or 'sesskey':'...' (including backslash-escaped quotes)
    text = re.sub(
        r'(["\']sesskey["\']\s*:\s*["\'])[^"\']+(["\'])',
        r"\1REDACTED\2",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r'(\\"sesskey\\"\s*:\s*\\")[^"\\]+(\\")',
        r"\1REDACTED\2",
        text,
        flags=re.IGNORECASE,
    )
    # Unquoted JS object key: sesskey: "..." or sesskey: '...'
    text = re.sub(
        r'(\bsesskey\s*:\s*["\'])[^"\']+(["\'])',
        r"\1REDACTED\2",
        text,
        flags=re.IGNORECASE,
    )

    # 2. Query string / form data sesskey=... or sesskey%3D...
    text = re.sub(r"(sesskey=)[A-Za-z0-9_-]+", r"\1REDACTED", text, flags=re.IGNORECASE)
    text = re.sub(r"(sesskey%3D)[A-Za-z0-9_-]+", r"\1REDACTED", text, flags=re.IGNORECASE)

    # 3. <input ... name="sesskey" ... value="..."> regardless of attribute order
    text = re.sub(
        r'<input\b[^>]*\bname\s*=\s*(?:(["\'])sesskey\1|sesskey\b)[^>]*>',
        _redact_sesskey_input_tag,
        text,
        flags=re.IGNORECASE,
    )

    return text


def ensure_quiz_cache_dir(cmid, attempt_id, cache_root=None):
    """
    Create and return private 0o700 cache directory:
    ~/.cache/lms-telkom-mcp/quiz/quiz-{cmid}/attempt-{attempt_id}
    """
    safe_cmid = int(cmid)
    safe_attempt = (
        int(attempt_id)
        if str(attempt_id).lstrip("-").isdigit()
        else _sanitize_filename_component(attempt_id, "0")
    )
    root = Path(cache_root) if cache_root is not None else CACHE_DIR

    quiz_root = root / "quiz"
    cmid_dir = quiz_root / f"quiz-{safe_cmid}"
    attempt_dir = cmid_dir / f"attempt-{safe_attempt}"

    attempt_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for d in (root, quiz_root, cmid_dir, attempt_dir):
        if d.exists():
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass
    return attempt_dir


class LMSClient:
    """Authenticated HTTP client for Telkom University LMS."""

    def __init__(self, session_token: str):
        if not session_token:
            raise SessionExpired("Missing session")
        self.session = RestrictedSession(LMS_DOMAIN)
        self.session.headers["User-Agent"] = USER_AGENT
        self.session.cookies.set("MoodleSession", session_token, domain=LMS_DOMAIN, secure=True)
        self.session.hooks["response"].append(check_response)
        self._sesskey = None

    def get(self, url, **kwargs):
        url = normalize_lms_url(url)
        kwargs.setdefault("timeout", 15)
        return self.session.get(url, **kwargs)

    def post(self, url, **kwargs):
        url = normalize_lms_url(url)
        kwargs.setdefault("timeout", 15)
        return self.session.post(url, **kwargs)

    def get_sesskey(self):
        if self._sesskey:
            return self._sesskey
        res = self.get(LMS_CHECK_URL)
        assert_authenticated_lms_response(res)
        matches = re.findall(r'"sesskey":"([^"]+)"', res.text)
        if not matches:
            raise SessionExpired("No authenticated dashboard.")
        self._sesskey = matches[0]
        # Every new session passes here, so another account never sees this one's cached pages.
        if user := re.search(r'"userId":"?(\d+)', res.text):
            cache.set_owner(user[1])
        cache.put(self._sesskey_cache_key(), self._sesskey, SESSKEY_TTL)
        return self._sesskey

    def _sesskey_cache_key(self):
        return ("sesskey", self.session.cookies.get("MoodleSession", domain=LMS_DOMAIN))

    def call_ajax_batch(self, calls):
        """Run several (methodname, args) calls in one request, which Moodle answers far faster.
        Moodle stops at the first error, so put optional calls last. Failed calls return an exception.
        """
        # Writes always read a fresh key with get_sesskey. Only these reads reuse a cached one.
        sesskey = self._sesskey or cache.get(self._sesskey_cache_key()) or self.get_sesskey()
        payload = [
            {"index": i, "methodname": name, "args": args or {}}
            for i, (name, args) in enumerate(calls)
        ]
        try:
            res = self.post(f"/lib/ajax/service.php?sesskey={sesskey}", json=payload)
            assert_authenticated_lms_response(res)
        except SessionExpired:
            cache.forget("sesskey")
            raise
        data = res.json()
        if not isinstance(data, list):
            raise RuntimeError(f"Moodle AJAX call failed ({calls[0][0]}): {res.text}")  # noqa: TRY004
        results = []
        for i, (name, _) in enumerate(calls):
            entry = data[i] if i < len(data) else {"error": True}
            if entry.get("error"):
                message = (entry.get("exception") or {}).get("message") or "not run"
                results.append(RuntimeError(f"Moodle AJAX call failed ({name}): {message}"))
            else:
                results.append(entry.get("data"))
        return results

    def call_ajax(self, methodname, args=None):
        result = self.call_ajax_batch([(methodname, args)])[0]
        if isinstance(result, RuntimeError):
            raise result
        return result
