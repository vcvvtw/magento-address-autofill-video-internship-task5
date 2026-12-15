import json
import logging
import os
import re
import time
from enum import IntEnum
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

MAX_TEXT_CHARS = 8000
HEAD_MARGIN = 100
TAIL_MARGIN = 400
DEEPSEEK_ENDPOINT = "https://api.deepseek.com/chat/completions"

COMPANIES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS companies (
    id SERIAL PRIMARY KEY,
    company_name TEXT NOT NULL UNIQUE,
    language TEXT,
    country TEXT,
    postcode TEXT,
    city TEXT,
    street TEXT,
    house_no TEXT,
    web TEXT,
    status INTEGER,
    impressum_url TEXT,
    legal_name TEXT,
    postal_address TEXT,
    handelsregister TEXT,
    vat_number TEXT,
    phone TEXT,
    email TEXT,
    responsible_person TEXT,
    raw_json JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
}

SYSTEM_PROMPT = """\
You extract legally required company information ("Impressum" / "Imprint") from
German-language website text.

Return ONLY a valid JSON object (no markdown fences, no commentary) that parses
with json.loads. The JSON must have exactly these keys:

{
  "company_name": "<string or null>",
  "postal_address": {
    "street": "<string or null>",
    "house_no": "<string or null>",
    "postcode": "<string or null>",
    "city": "<string or null>",
    "country": "<string or null>"
  },
  "handelsregister": "<string or null>",
  "vat_number": "<string or null>",
  "phone": "<string or null>",
  "email": "<string or null>",
  "responsible_person": "<string or null>"
}

Rules:
- Extract ONLY information actually present in the text; use null when absent.
- Do not invent or guess values.
- phone: keep the international format when possible (e.g. +49 ...).
- vat_number: German VAT ids look like DE followed by 9 digits.
- email: lowercase.
- responsible_person: the named person or role legally responsible for the
  content (e.g. Geschaeftsfuehrer, Vorstand, "inhaltlich verantwortlich").
- Output valid JSON only.
"""

_HEAD_ANCHOR_RE = re.compile(
    r"\b(?:impressum|imprint|angaben\s+gem[äa]ß\s+§\s*5(?:\s*(?:tmg|ddg))?|"
    r"anbieter|diensteanbieter|rechtliche\s+hinweise|pflichtangaben)\b",
    re.IGNORECASE,
)

_TAIL_PATTERNS = [
    re.compile(r"(?<!\d)(?:\+49|0049)[\s\-\./()]*\d[\d\s\-\./()]{4,}", re.IGNORECASE),
    re.compile(r"\bDE\s?\d{9}\b", re.IGNORECASE),
    re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"),
    re.compile(r"\b(?:HRB|HRA)\s?\d+\b|\b(?:Registergericht|Amtsgericht)\b", re.IGNORECASE),
    re.compile(
        r"(?:^|\n)\s*verantwortlich(?:e[rn]?)?\b|"
        r"\b(?:inhaltlich\s+verantwortlich(?:e[rn]?)?|redaktionell\s+verantwortlich(?:e[rn]?)?|"
        r"verantwortlich\s+(?:f[üu]r\s+den\s+inhalt|gem[äa]ß|nach|i\.?\s*s\.?\s*d\.?)|"
        r"verantwortlich(?:e[rn]?)?\s*:|v\.?\s*i\.?\s*s\.?\s*d\.?\s*p\.?|"
        r"vertreten\s+durch|gesch[äa]ftsf[üu]hrer(?:in)?|vorstand|gesellschafter|inhaber(?:in)?)\b",
        re.IGNORECASE,
    ),
]

_BOILERPLATE_LINE_RE = re.compile(
    r"^(?:"
    r"cookie[\-\s]?(?:einstellungen|hinweis|richtlinie|policy|consent|banner)?|"
    r"alle\s+(?:cookies\s+)?akzeptieren|nur\s+(?:technisch\s+)?notwendige(?:\s+cookies)?|"
    r"datenschutz(?:erkl[äa]rung|hinweise)?|privacy\s+policy|"
    r"agb|allgemeine\s+gesch[äa]ftsbedingungen|widerrufsbelehrung|"
    r"men[üu](?:\s+schlie[ßs]en)?|navigation|zur[üu]ck\s+nach\s+oben|skip\s+to\s+content|"
    r"zum\s+hauptinhalt\s+springen|zur\s+suche\s+springen|zur\s+hauptnavigation\s+springen|"
    r"©\s*\d{4}.*|©\s*.*alle\s+rechte\s+vorbehalten|copyright\s+\d{4}.*|alle\s+rechte\s+vorbehalten|"
    r"deutsch|english|fran[çc]ais|italiano|espa[ñn]ol"
    r")$",
    re.IGNORECASE,
)

_LEGAL_KEYWORD_RE = re.compile(
    r"(?:straße|strasse|str\.|tel|telefon|phone|fax|e-?mail|mail|ust|vat|"
    r"hrb|hra|vertreten|gesch[äa]ftsf[üu]hrer|register|amtsgericht|vorstand|"
    r"inhaber|gbr|gmbh|ag|kg|de\s?\d{9}|\+49|0049|\b\d{5}\b|impressum|imprint)",
    re.IGNORECASE,
)


class CompanyStatus(IntEnum):
    OK = 0
    NO_IMPRESSUM_LINK_FOUND = 1
    PARSING_FAILED = 2
    ADDRESS_INCOMPLETE = 3
    ERROR = 4
    NO_WEBSITE = 5


class DeepSeekAPIError(RuntimeError):
    """Raised when the DeepSeek API fails or returns unusable output."""


def load_dotenv(dotenv_path: str = ".env") -> None:
    """Load key=value pairs from a .env file without overriding existing env vars."""
    if not os.path.isfile(dotenv_path):
        return
    with open(dotenv_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def estimate_tokens(text: str) -> int:
    return len(text) // 4


def normalize_url(web: Optional[str]) -> Optional[str]:
    if not web:
        return None
    cleaned = web.strip()
    if not cleaned:
        return None
    if cleaned.startswith("//"):
        return f"https:{cleaned}"
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", cleaned):
        return cleaned
    return f"https://{cleaned.lstrip('/')}"


def find_impressum_url(html: str, base_url: str) -> Optional[str]:
    """Locate the Impressum/Imprint link by visible text first, then by href."""
    soup = BeautifulSoup(html, "lxml")
    candidates = []
    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        visible = " ".join(a.get_text(" ", strip=True).split()).lower()
        candidates.append((href, visible))

    for href, visible in candidates:
        if visible in ("impressum", "imprint"):
            return urljoin(base_url, href)

    for href, _visible in candidates:
        href_lower = href.lower()
        if "impressum" in href_lower or "imprint" in href_lower:
            return urljoin(base_url, href)

    for href, visible in candidates:
        if re.search(r"\b(?:impressum|imprint)\b", visible):
            return urljoin(base_url, href)

    return None


def _decode_cf_email(encoded: str) -> Optional[str]:
    """Decode Cloudflare data-cfemail hex attribute into plain email text."""
    hex_str = (encoded or "").strip()
    if len(hex_str) < 4 or len(hex_str) % 2 != 0:
        return None
    try:
        raw = bytes.fromhex(hex_str)
    except ValueError:
        return None
    key = raw[0]
    decoded = bytes(b ^ key for b in raw[1:]).decode("utf-8", errors="ignore").strip()
    return decoded if "@" in decoded else None


def extract_visible_text(html: str) -> str:
    """Remove non-content tags and extract clean line-delimited text."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["head", "script", "style", "noscript", "svg", "nav", "header", "footer", "form"]):
        tag.decompose()

    for cf_tag in soup.find_all(attrs={"data-cfemail": True}):
        decoded = _decode_cf_email(str(cf_tag.get("data-cfemail", "")))
        if decoded:
            cf_tag.clear()
            cf_tag.append(decoded)

    raw_text = soup.get_text(separator="\n")
    lines = []
    for line in raw_text.splitlines():
        normalized = " ".join(line.split())
        if normalized:
            lines.append(normalized)
    return "\n".join(lines)


def _strip_boilerplate_lines(text: str) -> str:
    kept = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or _BOILERPLATE_LINE_RE.match(stripped):
            continue
        kept.append(stripped)
    return "\n".join(kept)


def _collect_tail_hits(text: str) -> list:
    """Return sorted list of (pattern_idx, start, end) for all tail signal matches."""
    hits = []
    for idx, pattern in enumerate(_TAIL_PATTERNS):
        for m in pattern.finditer(text):
            hits.append((idx, m.start(), m.end()))
    hits.sort(key=lambda item: (item[1], item[2]))
    return hits


def _select_head_match(cleaned: str, tail_hits: list):
    """Pick the head anchor immediately preceding the densest cluster of legal signals."""
    head_matches = list(_HEAD_ANCHOR_RE.finditer(cleaned))
    if not head_matches:
        return None
    if not tail_hits:
        return head_matches[0]

    best_score = -1
    best_match = head_matches[0]
    for m in head_matches:
        window_end = m.start() + 2000
        seen_patterns = {
            pat_idx
            for pat_idx, start, _end in tail_hits
            if m.start() <= start <= window_end
        }
        score = len(seen_patterns)
        if score > best_score or (score == best_score and score > 0):
            best_score = score
            best_match = m

    if best_score == 0:
        first_signal = tail_hits[0][1]
        before_signal = [m for m in head_matches if m.start() <= first_signal]
        return before_signal[-1] if before_signal else head_matches[0]
    return best_match


def _find_cluster_tail_end(
    tail_hits: list, start_pos: int, has_head: bool, max_gap: int = 2500
) -> Optional[int]:
    """Find the end of the richest contiguous legal block, avoiding distant footers."""
    relevant = [hit for hit in tail_hits if hit[2] >= start_pos]
    if not relevant:
        return tail_hits[-1][2] if tail_hits else None

    if has_head:
        cluster_end = relevant[0][2]
        for _pat_idx, start, end in relevant[1:]:
            if start - cluster_end > max_gap:
                break
            if end > cluster_end:
                cluster_end = end
        return cluster_end

    # When no heading was found, pick the cluster with the widest variety of legal signals.
    clusters = []
    cur_pats = {relevant[0][0]}
    cur_end = relevant[0][2]
    for pat_idx, start, end in relevant[1:]:
        if start - cur_end > max_gap:
            clusters.append((len(cur_pats), cur_end))
            cur_pats = {pat_idx}
            cur_end = end
        else:
            cur_pats.add(pat_idx)
            if end > cur_end:
                cur_end = end
    clusters.append((len(cur_pats), cur_end))
    return max(clusters, key=lambda c: c[0])[1]


def _has_strong_signal(text: str) -> bool:
    return any(p.search(text) is not None for p in _TAIL_PATTERNS)


def _keep_keyword_windows(text: str, max_chars: int, context_lines: int = 2) -> str:
    lines = text.splitlines()
    keep_idx = set()
    for i, line in enumerate(lines):
        if _LEGAL_KEYWORD_RE.search(line):
            for j in range(max(0, i - context_lines), min(len(lines), i + context_lines + 1)):
                keep_idx.add(j)

    if not keep_idx:
        half = max(100, (max_chars - 5) // 2)
        return f"{text[:half]}\n...\n{text[-half:]}"

    selected = "\n".join(lines[i] for i in sorted(keep_idx))
    if len(selected) <= max_chars:
        return selected

    half = max(100, (max_chars - 5) // 2)
    return f"{selected[:half]}\n...\n{selected[-half:]}"


def _snap_slice_bounds(text: str, raw_start: int, raw_end: int, min_end: int = 0) -> Tuple[int, int]:
    """Align slice boundaries to nearby line breaks so words are not split."""
    if raw_start > 0:
        prev_nl = text.rfind("\n", 0, raw_start)
        start = prev_nl + 1 if prev_nl != -1 and raw_start - prev_nl <= 120 else raw_start
    else:
        start = 0

    if raw_end < len(text):
        next_nl = text.find("\n", raw_end)
        if next_nl != -1 and next_nl - raw_end <= 120:
            end = next_nl
        else:
            prev_nl = text.rfind("\n", 0, raw_end)
            end = prev_nl if prev_nl > min_end else raw_end
    else:
        end = len(text)
    return start, end


def optimize_impressum_text(text: str, max_chars: int = MAX_TEXT_CHARS) -> Tuple[str, Dict[str, int]]:
    """
    Reduce Impressum page text to the legally relevant block when it exceeds max_chars.
    Returns (optimized_text, stats_dict).
    """
    chars_before = len(text)
    if chars_before <= max_chars:
        return text, {
            "chars_before": chars_before,
            "chars_after": chars_before,
            "tokens_before": estimate_tokens(text),
            "tokens_after": estimate_tokens(text),
        }

    cleaned = _strip_boilerplate_lines(text)
    had_head = _HEAD_ANCHOR_RE.search(cleaned) is not None
    tail_hits = _collect_tail_hits(cleaned)
    had_signal = bool(tail_hits)

    head_match = _select_head_match(cleaned, tail_hits)
    raw_head_start = max(0, head_match.start() - HEAD_MARGIN) if head_match else 0

    anchor_pos = head_match.start() if head_match else 0
    last_tail_end = _find_cluster_tail_end(tail_hits, start_pos=anchor_pos, has_head=head_match is not None)
    raw_tail_end = min(len(cleaned), last_tail_end + TAIL_MARGIN) if last_tail_end is not None else len(cleaned)

    head_start, tail_end = _snap_slice_bounds(
        cleaned,
        raw_head_start,
        raw_tail_end,
        min_end=last_tail_end or 0,
    )

    if tail_end <= head_start:
        sandwich = cleaned
    else:
        sandwich = cleaned[head_start:tail_end]

    # Verification: ensure sandwich retained the anchors that existed in cleaned text
    ok_head = (not had_head) or (_HEAD_ANCHOR_RE.search(sandwich) is not None)
    ok_signal = (not had_signal) or _has_strong_signal(sandwich)

    if not (ok_head and ok_signal):
        sandwich = cleaned

    if len(sandwich) > max_chars:
        sandwich = _keep_keyword_windows(sandwich, max_chars=max_chars)

    if len(sandwich) > max_chars:
        half = max(100, (max_chars - 5) // 2)
        sandwich = f"{sandwich[:half]}\n...\n{sandwich[-half:]}"

    return sandwich, {
        "chars_before": chars_before,
        "chars_after": len(sandwich),
        "tokens_before": estimate_tokens(text),
        "tokens_after": estimate_tokens(sandwich),
    }


def _strip_markdown_fences(content: str) -> str:
    stripped = content.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*\n?", "", stripped, flags=re.IGNORECASE)
        stripped = re.sub(r"\n?```\s*$", "", stripped)
    return stripped.strip()


def extract_impressum_with_deepseek(
    optimized_text: str,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    max_retries: int = 3,
    timeout: int = 60,
) -> Dict[str, Any]:
    """Call DeepSeek chat/completions in JSON mode with retries on blank/invalid JSON or transient HTTP errors."""
    key = api_key or os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise DeepSeekAPIError("DEEPSEEK_API_KEY is not set")

    model_name = model or os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"Extract the Impressum data from the text below and return JSON:\n\n{optimized_text}",
            },
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1024,
        "temperature": 0,
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }

    last_err = None
    for attempt in range(max_retries):
        try:
            resp = requests.post(DEEPSEEK_ENDPOINT, headers=headers, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            raise DeepSeekAPIError(f"DeepSeek request failed: {exc}") from exc

        if resp.status_code in (429, 500, 502, 503, 504):
            last_err = f"DeepSeek HTTP {resp.status_code}: {resp.text[:300]}"
            if attempt + 1 < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise DeepSeekAPIError(last_err)

        if resp.status_code >= 400:
            raise DeepSeekAPIError(f"DeepSeek HTTP {resp.status_code}: {resp.text[:300]}")

        try:
            body = resp.json()
            content = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            last_err = f"Unexpected DeepSeek response structure: {exc}"
            if attempt + 1 < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise DeepSeekAPIError(last_err) from exc

        if not content or not content.strip():
            last_err = "DeepSeek returned blank JSON content"
            if attempt + 1 < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            log.warning("%s after %d attempt(s)", last_err, max_retries)
            return {}

        cleaned_content = _strip_markdown_fences(content)
        try:
            parsed = json.loads(cleaned_content)
            if isinstance(parsed, dict):
                return parsed
            last_err = "DeepSeek returned non-object JSON"
        except ValueError as exc:
            last_err = f"Invalid JSON from DeepSeek: {exc}"

        if attempt + 1 < max_retries:
            time.sleep(1.5 * (attempt + 1))

    log.warning("DeepSeek JSON parsing failed after %d attempt(s): %s", max_retries, last_err)
    return {}


def _clean_field(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, list):
        items = [str(item).strip() for item in val if item is not None and str(item).strip()]
        return ", ".join(items) if items else None
    if isinstance(val, dict):
        return None
    s = str(val).strip()
    return s if s else None


def format_postal_address(addr: Any) -> Optional[str]:
    if not isinstance(addr, dict):
        return _clean_field(addr)
    street = _clean_field(addr.get("street"))
    house_no = _clean_field(addr.get("house_no"))
    postcode = _clean_field(addr.get("postcode"))
    city = _clean_field(addr.get("city"))
    country = _clean_field(addr.get("country"))

    line1 = " ".join(p for p in (street, house_no) if p)
    line2 = " ".join(p for p in (postcode, city) if p)
    parts = [p for p in (line1, line2, country) if p]
    return ", ".join(parts) if parts else None


def classify_extraction_result(
    parsed_json: Dict[str, Any],
    fallback_company_name: Optional[str] = None,
) -> Tuple[CompanyStatus, Dict[str, Any]]:
    """Decide CompanyStatus (0, 2, or 3) and map DeepSeek JSON to DB columns."""
    if not isinstance(parsed_json, dict) or not parsed_json:
        return CompanyStatus.PARSING_FAILED, {
            "legal_name": fallback_company_name,
            "postal_address": None,
            "handelsregister": None,
            "vat_number": None,
            "phone": None,
            "email": None,
            "responsible_person": None,
            "raw_json": parsed_json if isinstance(parsed_json, dict) else {},
        }

    addr = parsed_json.get("postal_address")
    addr_dict = addr if isinstance(addr, dict) else {}

    street = _clean_field(addr_dict.get("street"))
    house_no = _clean_field(addr_dict.get("house_no"))
    postcode = _clean_field(addr_dict.get("postcode"))
    city = _clean_field(addr_dict.get("city"))
    country = _clean_field(addr_dict.get("country"))

    company_name = _clean_field(parsed_json.get("company_name"))
    handelsregister = _clean_field(parsed_json.get("handelsregister"))
    vat_number = _clean_field(parsed_json.get("vat_number"))
    phone = _clean_field(parsed_json.get("phone"))
    email = _clean_field(parsed_json.get("email"))
    if email:
        email = email.lower()
    responsible_person = _clean_field(parsed_json.get("responsible_person"))

    any_detected = any(
        v is not None
        for v in (
            company_name,
            street,
            house_no,
            postcode,
            city,
            country,
            handelsregister,
            vat_number,
            phone,
            email,
            responsible_person,
        )
    )

    if not any_detected:
        status = CompanyStatus.PARSING_FAILED
    elif all(v is not None for v in (postcode, city, street, house_no)):
        status = CompanyStatus.OK
    else:
        status = CompanyStatus.ADDRESS_INCOMPLETE

    return status, {
        "legal_name": company_name or fallback_company_name,
        "postal_address": format_postal_address(addr_dict) if addr_dict else _clean_field(addr),
        "handelsregister": handelsregister,
        "vat_number": vat_number,
        "phone": phone,
        "email": email,
        "responsible_person": responsible_person,
        "raw_json": parsed_json,
    }
