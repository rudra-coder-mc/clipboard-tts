#!/usr/bin/env python3
"""
Local speech-friendly text sanitizer and bounded debug log manager for Clipboard TTS.

Converts Markdown, HTML, file paths, URLs, code blocks, and noisy symbols into
natural spoken prose while recording raw/cleaned pairs in a size-capped log buffer
(default 75 MB ceiling) for easy troubleshooting.
"""

import html
import json
import os
import posixpath
import re
import time
import uuid
from urllib.parse import urlparse


LOG_DIR = os.path.expanduser("~/.local/share/clipboard-tts/sanitize_logs")
LAST_READING_FILE = "last_reading.json"
DEFAULT_LOG_MAX_MB = 75
MAX_FILE_BYTES = 5 * 1024 * 1024       # rotate JSONL files at 5 MB
MAX_ENTRY_TEXT_CHARS = 256 * 1024      # cap individual stored raw/clean strings
PRUNE_TARGET_RATIO = 0.85              # prune down to 85% of ceiling to avoid thrashing

TEXT_BLOCK_LANGS = {
    "text", "txt", "plain", "plaintext", "markdown", "md",
    "prose", "quote", "email", "letter", "notes", "note",
}

_FENCE_RE = re.compile(
    r"(^|\n)[ \t]*(`{3,}|~{3,})[ \t]*([^\n`~]*)\n(.*?)(?:\n[ \t]*\2[ \t]*(?=\n|$)|\Z)",
    re.DOTALL,
)

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript|svg|head)\b[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_PRE_RE = re.compile(r"<pre\b[^>]*>(.*?)</pre>", re.IGNORECASE | re.DOTALL)
_HTML_BLOCK_BREAK_RE = re.compile(
    r"</?(?:p|div|br|li|ul|ol|h[1-6]|tr|blockquote|section|article|header|footer|hr)\b[^>]*>",
    re.IGNORECASE,
)
_HTML_CELL_SEP_RE = re.compile(r"</(?:td|th)\s*>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9:-]*(?:\s[^<>]*?)?/?>")

_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((?:[^()\s]+|\([^()]*\))*\)")
_MD_REF_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\[[^\]]*\]")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^()\s]*(?:\([^()]*\)[^()\s]*)*)\)")
_MD_REF_LINK_RE = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_MD_REF_DEF_RE = re.compile(r"^\s*\[[^\]]+\]:\s+\S+.*$", re.MULTILINE)

_INLINE_CODE_RE = re.compile(r"(`+)(.+?)\1")
_MD_HR_RE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_MD_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_MD_BLOCKQUOTE_RE = re.compile(r"^\s*(?:>\s*)+")
_MD_ALERT_RE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*", re.IGNORECASE)
_MD_CHECKBOX_RE = re.compile(r"^\s*[-*+]\s+\[[ xX]\]\s+")
_MD_BULLET_RE = re.compile(r"^\s*(?:[-*+•‣◦▪▫])\s+")

_FILE_URI_RE = re.compile(r"file://[^\s<>()\"'\]]+", re.IGNORECASE)
_URL_RE = re.compile(r"\b(?:https?://|www\.)[^\s<>()\"'\]]+", re.IGNORECASE)

# Absolute Unix paths (starting with /), home paths (~/), Windows paths (C:\...), or relative paths (./ or ../)
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\(?:[^\s<>()\"'\]]+\\)*[^\s<>()\"'\]]+")
_UNIX_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:])(?:~|\.{1,2})?/(?:[A-Za-z0-9._@+-]+/)+[A-Za-z0-9._@+-]+(?:#L\d+(?:[-–]L?\d+)?|:\d+(?::\d+)?)?"
)
_ROOT_SINGLE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:])/(?:home|usr|etc|var|tmp|opt|root|bin|sbin|lib|proc|sys|dev|run|mnt|media)/[A-Za-z0-9._@+-]+(?:#L\d+(?:[-–]L?\d+)?|:\d+(?::\d+)?)?"
)
_LINE_SUFFIX_RE = re.compile(r"(?:#L\d+(?:[-–]L?\d+)?|:\d+(?::\d+)?)$", re.IGNORECASE)

# Code-block detection heuristics for unlabeled fenced blocks
_CODE_LINE_START_RE = re.compile(
    r"^\s*(?:#!|\$\s|def\s+\w+|class\s+\w+|import\s+\w+|from\s+[\w.]+\s+import|"
    r"const\s+\w+|let\s+\w+|var\s+\w+|function\s+\w+|return\b|export\s+|"
    r"public\s+|private\s+|protected\s+|static\s+|func\s+\w+|fn\s+\w+|"
    r"struct\s+\w+|enum\s+\w+|impl\s+|package\s+|SELECT\s+|INSERT\s+|UPDATE\s+|"
    r"DELETE\s+|CREATE\s+TABLE|ALTER\s+TABLE|curl\s+|sudo\s+|git\s+|"
    r"pip\s+|npm\s+|pnpm\s+|python3?\s+|systemctl\s+|chmod\s+|mkdir\s+|"
    r"if\s*\(|for\s*\(|while\s*\(|switch\s*\(|try\s*\{|catch\s*\()",
    re.MULTILINE,
)

# Decorative / emoji / box-drawing unicode ranges to remove for clean speech
_DECORATIVE_UNICODE_RE = re.compile(
    "["
    "\u200b-\u200f"      # zero-width / bidi marks
    "\u202a-\u202e"      # bidi overrides
    "\u2060-\u206f"      # invisible formatting
    "\ufeff"             # BOM
    "\u2500-\u257f"      # box drawing
    "\u2580-\u259f"      # block elements
    "\u25a0-\u25ff"      # geometric shapes
    "\u2600-\u27bf"      # misc symbols & dingbats
    "\u2b00-\u2bff"      # misc symbols/arrows block
    "\ufe00-\ufe0f"      # variation selectors
    "\U0001f000-\U0001ffff"  # emojis, pictographs, flags, etc.
    "]+"
)

# Artifact patterns to flag in the cleaned output for easy debugging
_ARTIFACT_CHECKS = [
    ("code_fence", re.compile(r"```|~~~")),
    ("url", re.compile(r"https?://|file://", re.IGNORECASE)),
    ("abs_path", re.compile(r"(?:^|\s)(?:/home/|/usr/|/etc/|/tmp/|~/|[A-Za-z]:\\)")),
    ("html_tag", re.compile(r"</?[a-zA-Z][a-zA-Z0-9:-]*(?:\s[^<>]*?)?/?>")),
    ("md_heading", re.compile(r"^\s*#{1,6}\s+", re.MULTILINE)),
    ("bold_marker", re.compile(r"\*\*|__")),
    ("backtick", re.compile(r"`")),
    ("table_pipe", re.compile(r"\|")),
]


def _simplify_path(raw_path):
    """Return just the final filename/segment of a path, stripping file:// and line numbers."""
    p = raw_path.strip()
    if p.lower().startswith("file://"):
        parsed = urlparse(p)
        p = parsed.path or p[7:]
    p = _LINE_SUFFIX_RE.sub("", p)
    p = p.rstrip("/\\")
    if "\\" in p and "/" not in p:
        base = p.rsplit("\\", 1)[-1]
    else:
        base = posixpath.basename(p)
    return base.strip() or p.strip()


def _simplify_url(raw_url):
    """Reduce a full HTTP(S) or www URL down to its readable domain."""
    trailing = ""
    u = raw_url
    while u and u[-1] in ".,;:!?)":
        trailing = u[-1] + trailing
        u = u[:-1]
    candidate = u if "://" in u else "https://" + u
    try:
        parsed = urlparse(candidate)
        host = (parsed.netloc or "").split("@")[-1].split(":")[0]
        if host.lower().startswith("www."):
            host = host[4:]
        if host:
            return host + trailing
    except Exception:
        pass
    return trailing


def _simplify_label_if_path_or_url(label):
    """If a Markdown link label itself is a raw path or URL, simplify it too."""
    s = label.strip()
    if s.lower().startswith("file://"):
        return _simplify_path(s)
    if re.match(r"^(?:https?://|www\.)\S+$", s, re.IGNORECASE):
        return _simplify_url(s)
    # Full path as label, e.g. [/home/user/project/file.py](/home/user/project/file.py)
    if (
        ("/" in s and (s.startswith(("/", "~/", "./", "../")) or s.count("/") >= 2))
        or re.match(r"^[A-Za-z]:\\", s)
    ):
        return _simplify_path(s)
    # Filename with line number suffix, e.g. [tts_app.py:42](/abs/path/tts_app.py:42)
    if re.match(r"^[A-Za-z0-9._-]+(?:#L\d+(?:[-–]L?\d+)?|:\d+(?::\d+)?)$", s):
        return _LINE_SUFFIX_RE.sub("", s)
    return s


def _looks_like_code(body):
    """Heuristic for unlabeled fenced blocks: True if code-like, False if plain prose."""
    text = body.strip()
    if not text:
        return False
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False

    # Explicit code-like line starts
    code_starts = len(_CODE_LINE_START_RE.findall(text))
    if code_starts >= 1:
        return True

    # JSON / dict / array payload
    if (text.startswith("{") and text.endswith("}")) or (text.startswith("[") and text.endswith("]")):
        if ":" in text or "," in text:
            return True

    # Heavy code punctuation density
    code_chars = sum(text.count(ch) for ch in "{}();=<>$\\|&")
    if len(text) > 0 and (code_chars / len(text)) >= 0.06:
        return True

    # Multiple lines ending with semicolons or braces
    ending_code = sum(1 for ln in lines if ln.rstrip().endswith((";", "{", "}")))
    if ending_code >= 2 or (len(lines) == 1 and ending_code == 1):
        return True

    return False


def _ensure_pause(line):
    """Ensure headings/bullets end with gentle punctuation so TTS pauses naturally."""
    s = line.strip()
    if not s:
        return s
    if s[-1] in ".!?:;,":
        return s
    return s + "."


def _replace_markdown_link(match, rules):
    label = match.group(1)
    rules["links_simplified"] += 1
    return _simplify_label_if_path_or_url(label)


def _strip_emphasis(text, rules):
    prev = text
    # Bold+italic, bold, strikethrough, italic asterisks
    text = re.sub(r"\*{3}(.+?)\*{3}", r"\1", text, flags=re.DOTALL)
    text = re.sub(r"\*{2}(.+?)\*{2}", r"\1", text, flags=re.DOTALL)
    text = re.sub(r"~~(.+?)~~", r"\1", text, flags=re.DOTALL)
    text = re.sub(r"(?<!\w)\*([^\s*][^*]*?[^\s*]|[^\s*])\*(?!\w)", r"\1", text)
    # Underscore emphasis only at word boundaries so snake_case names stay intact
    text = re.sub(r"(?<!\w)__(.+?)__(?!\w)", r"\1", text, flags=re.DOTALL)
    text = re.sub(r"(?<!\w)_([^\s_][^_]*?[^\s_]|[^\s_])_(?!\w)", r"\1", text)
    if text != prev:
        rules["markdown_stripped"] += 1
    return text


def detect_leftover_artifacts(clean_text, limit=20):
    """Scan cleaned text for leftover formatting/path artifacts to aid debugging."""
    found = []
    seen = set()
    for kind, pattern in _ARTIFACT_CHECKS:
        for m in pattern.finditer(clean_text):
            start = max(0, m.start() - 12)
            end = min(len(clean_text), m.end() + 18)
            sample = clean_text[start:end].replace("\n", " ").strip()
            key = (kind, sample)
            if key in seen:
                continue
            seen.add(key)
            found.append({"kind": kind, "sample": sample})
            if len(found) >= limit:
                return found
    return found


def clean_for_speech(text):
    """
    Convert raw text (often AI responses with Markdown, HTML, code blocks, paths, URLs)
    into clean, human-readable spoken text.

    Returns (cleaned_text, rules_applied_dict, flagged_artifacts_list).
    """
    rules = {
        "code_blocks_skipped": 0,
        "text_blocks_kept": 0,
        "inline_code_unwrapped": 0,
        "html_tags_removed": 0,
        "links_simplified": 0,
        "images_simplified": 0,
        "urls_simplified": 0,
        "paths_simplified": 0,
        "tables_simplified": 0,
        "markdown_stripped": 0,
        "symbols_removed": 0,
    }

    if not text:
        return "", rules, []

    s = re.sub(r"\r\n?", "\n", text)

    # 1. Fenced code blocks vs text blocks
    def _fence_sub(match):
        prefix = match.group(1)
        lang_raw = (match.group(3) or "").strip().split()[0].lower() if (match.group(3) or "").strip() else ""
        body = match.group(4) or ""
        if lang_raw in TEXT_BLOCK_LANGS:
            rules["text_blocks_kept"] += 1
            return f"{prefix}\n{body.strip()}\n"
        if lang_raw:
            rules["code_blocks_skipped"] += 1
            return f"{prefix}\nCode block skipped.\n"
        if _looks_like_code(body):
            rules["code_blocks_skipped"] += 1
            return f"{prefix}\nCode block skipped.\n"
        rules["text_blocks_kept"] += 1
        return f"{prefix}\n{body.strip()}\n"

    s = _FENCE_RE.sub(_fence_sub, s)

    # 2. HTML comments, script/style blocks, <pre> code blocks, tags, and entities
    s, n = _HTML_COMMENT_RE.subn("", s)
    rules["html_tags_removed"] += n

    s, n = _HTML_SCRIPT_STYLE_RE.subn("", s)
    rules["html_tags_removed"] += n

    def _pre_sub(match):
        inner = html.unescape(_HTML_TAG_RE.sub("", match.group(1)))
        if _looks_like_code(inner):
            rules["code_blocks_skipped"] += 1
            return "\nCode block skipped.\n"
        rules["text_blocks_kept"] += 1
        return f"\n{inner.strip()}\n"

    s = _HTML_PRE_RE.sub(_pre_sub, s)

    s, n = _HTML_CELL_SEP_RE.subn(", ", s)
    rules["html_tags_removed"] += n

    s, n = _HTML_BLOCK_BREAK_RE.subn("\n", s)
    rules["html_tags_removed"] += n

    s, n = _HTML_TAG_RE.subn("", s)
    rules["html_tags_removed"] += n

    s = html.unescape(s)

    # 3. Markdown reference definitions, images, and links
    s, n = _MD_REF_DEF_RE.subn("", s)
    rules["links_simplified"] += n

    def _img_sub(match):
        alt = match.group(1).strip()
        rules["images_simplified"] += 1
        return alt if alt else ""

    s = _MD_IMAGE_RE.sub(_img_sub, s)
    s = _MD_REF_IMAGE_RE.sub(_img_sub, s)
    s = _MD_LINK_RE.sub(lambda m: _replace_markdown_link(m, rules), s)
    s = _MD_REF_LINK_RE.sub(lambda m: _replace_markdown_link(m, rules), s)

    # 4. Inline code backticks (unwrap and simplify paths/URLs inside)
    def _inline_code_sub(match):
        inner = match.group(2).strip()
        rules["inline_code_unwrapped"] += 1
        if inner.lower().startswith("file://"):
            rules["paths_simplified"] += 1
            return _simplify_path(inner)
        if re.match(r"^(?:https?://|www\.)\S+$", inner, re.IGNORECASE):
            rules["urls_simplified"] += 1
            return _simplify_url(inner)
        if (
            (inner.startswith(("/", "~/", "./", "../")) and len(inner) > 2)
            or re.match(r"^[A-Za-z]:\\", inner)
            or (inner.count("/") >= 2 and not re.search(r"\s", inner))
        ):
            rules["paths_simplified"] += 1
            return _simplify_path(inner)
        # Drop line-number suffix on bare filenames inside inline code
        if re.match(r"^[A-Za-z0-9._-]+(?:#L\d+(?:[-–]L?\d+)?|:\d+(?::\d+)?)$", inner):
            rules["paths_simplified"] += 1
            return _LINE_SUFFIX_RE.sub("", inner)
        return inner

    s = _INLINE_CODE_RE.sub(_inline_code_sub, s)

    # 5. Line-by-line Markdown structural cleanup (headings, quotes, alerts, bullets, tables, rules)
    out_lines = []
    for raw_line in s.split("\n"):
        line = raw_line.strip()
        if not line:
            out_lines.append("")
            continue

        if _MD_HR_RE.match(line):
            rules["markdown_stripped"] += 1
            continue

        if _MD_TABLE_SEP_RE.match(line):
            rules["tables_simplified"] += 1
            continue

        # Blockquote markers
        new_line, n = _MD_BLOCKQUOTE_RE.subn("", line)
        if n:
            rules["markdown_stripped"] += 1
            line = new_line.strip()
            if not line:
                continue

        # GitHub callout tags like [!NOTE], [!WARNING]
        m_alert = _MD_ALERT_RE.match(line)
        if m_alert:
            rules["markdown_stripped"] += 1
            label = m_alert.group(1).capitalize()
            rest = line[m_alert.end():].strip()
            line = f"{label}. {rest}" if rest else f"{label}."

        # Markdown table rows (lines with pipes)
        if line.count("|") >= 2 or (line.startswith("|") and "|" in line[1:]):
            cells = [c.strip() for c in line.strip("|").split("|")]
            cells = [c for c in cells if c]
            rules["tables_simplified"] += 1
            if cells:
                out_lines.append(_ensure_pause(", ".join(cells)))
            continue

        # Headings
        m_head = _MD_HEADING_RE.match(line)
        if m_head:
            rules["markdown_stripped"] += 1
            heading_text = m_head.group(2).strip()
            if heading_text:
                out_lines.append(_ensure_pause(heading_text))
            continue

        # Task checkboxes and bullets
        m_chk = _MD_CHECKBOX_RE.match(line)
        if m_chk:
            rules["markdown_stripped"] += 1
            body = line[m_chk.end():].strip()
            if body:
                out_lines.append(_ensure_pause(body))
            continue

        m_bul = _MD_BULLET_RE.match(line)
        if m_bul:
            rules["markdown_stripped"] += 1
            body = line[m_bul.end():].strip()
            if body:
                out_lines.append(_ensure_pause(body))
            continue

        out_lines.append(line)

    s = "\n".join(out_lines)

    # 6. Bare file:// URIs, HTTP/WWW URLs, and file paths
    def _file_uri_sub(match):
        rules["paths_simplified"] += 1
        return _simplify_path(match.group(0))

    s = _FILE_URI_RE.sub(_file_uri_sub, s)

    def _url_sub(match):
        rules["urls_simplified"] += 1
        return _simplify_url(match.group(0))

    s = _URL_RE.sub(_url_sub, s)

    def _path_sub(match):
        rules["paths_simplified"] += 1
        return _simplify_path(match.group(0))

    s = _WIN_PATH_RE.sub(_path_sub, s)
    s = _UNIX_PATH_RE.sub(_path_sub, s)
    s = _ROOT_SINGLE_PATH_RE.sub(_path_sub, s)

    # 7. Inline emphasis markers
    s = _strip_emphasis(s, rules)

    # 8. Arrows, dashes, emojis, box-drawing, and stray formatting characters
    before_sym = s
    s = re.sub(r"\s*(?:→|➜|➔|⟶|⇒|=>|->)\s*", ", ", s)
    s = re.sub(r"\s*(?:←|↔|⇄|⇐|<=)\s*", " ", s)
    s = s.replace("—", ", ").replace("–", ", ")
    s = _DECORATIVE_UNICODE_RE.sub("", s)
    # Remove stray markdown/structural characters that read awkwardly aloud
    s = re.sub(r"[`~|{}\\]+", " ", s)
    s = re.sub(r"\[\s*\]|\(\s*\)", "", s)
    s = re.sub(r"(?<!\w)[#^*_]+|[#^*_]+(?!\w)", " ", s)
    if s != before_sym:
        rules["symbols_removed"] += 1

    # 9. Clean up punctuation, orphan lines, and whitespace
    cleaned_lines = []
    for line in s.split("\n"):
        line = re.sub(r"[ \t]+", " ", line).strip()
        line = re.sub(r"\s+([.,!?;:])", r"\1", line)
        line = re.sub(r"([,;:])(?:\s*[,;:])+", r"\1", line)
        line = re.sub(r"\.{4,}", "...", line)
        line = re.sub(r"([!?])\1+", r"\1", line)
        line = re.sub(r",\s*\.", ".", line)
        line = re.sub(r"^\s*[,;:\-–—]+\s*", "", line)
        # Drop lines that have no letters or digits left (orphan punctuation)
        if line and not re.search(r"[A-Za-z0-9]", line):
            continue
        cleaned_lines.append(line)

    s = "\n".join(cleaned_lines)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()

    # Collapse repeated adjacent "Code block skipped." notices
    s = re.sub(
        r"(Code block skipped\.\s*){2,}",
        "Code block skipped.\n\n",
        s,
    ).strip()

    flagged = detect_leftover_artifacts(s)
    return s, rules, flagged


def _truncate_text(text, max_chars=MAX_ENTRY_TEXT_CHARS):
    if text is None:
        return "", False
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


class SanitizeLogger:
    """
    Bounded plain-text audit logger for speech cleaning.

    Stores JSONL entries (raw text, cleaned text, rule counts, flagged leftovers)
    in rotated files under LOG_DIR and automatically prunes the oldest files when
    total size exceeds max_mb (default 75 MB, pruned down to 85%).
    """

    def __init__(self, log_dir=LOG_DIR, max_mb=DEFAULT_LOG_MAX_MB):
        self.log_dir = log_dir
        self.set_max_mb(max_mb)
        os.makedirs(self.log_dir, exist_ok=True)

    def set_max_mb(self, max_mb):
        try:
            val = float(max_mb)
        except (TypeError, ValueError):
            val = float(DEFAULT_LOG_MAX_MB)
        self.max_mb = max(5.0, min(500.0, val))
        self.max_bytes = int(self.max_mb * 1024 * 1024)

    def _list_log_files(self):
        if not os.path.isdir(self.log_dir):
            return []
        files = []
        for name in os.listdir(self.log_dir):
            if name.startswith("sanitize_") and name.endswith(".jsonl"):
                path = os.path.join(self.log_dir, name)
                try:
                    st = os.stat(path)
                    files.append((st.st_mtime, name, path, st.st_size))
                except OSError:
                    continue
        files.sort(key=lambda item: (item[0], item[1]))
        return files

    def _last_path(self):
        return os.path.join(self.log_dir, LAST_READING_FILE)

    def _choose_active_file(self, files):
        if files:
            _, _, latest_path, latest_size = files[-1]
            if latest_size < MAX_FILE_BYTES:
                return latest_path
        stamp = time.strftime("%Y%m%d_%H%M%S")
        return os.path.join(self.log_dir, f"sanitize_{stamp}_{uuid.uuid4().hex[:4]}.jsonl")

    def enforce_ceiling(self):
        """Delete oldest rotated log files (or trim oldest lines) if above ceiling."""
        files = self._list_log_files()
        last_path = self._last_path()
        last_size = os.path.getsize(last_path) if os.path.exists(last_path) else 0
        total = sum(item[3] for item in files) + last_size
        if total <= self.max_bytes:
            return 0

        target = int(self.max_bytes * PRUNE_TARGET_RATIO)
        removed = 0
        # Delete oldest rotated files first while keeping the newest file.
        while len(files) > 1 and total > target:
            _, _, old_path, old_size = files.pop(0)
            try:
                os.remove(old_path)
                total -= old_size
                removed += 1
            except OSError:
                break

        # If a single log file still exceeds the ceiling, drop oldest JSONL lines.
        if files and total > self.max_bytes:
            _, _, single_path, _ = files[-1]
            try:
                with open(single_path, "r", encoding="utf-8", errors="ignore") as f:
                    lines = f.readlines()
                keep = []
                acc = last_size
                line_budget = max(0, target - last_size)
                for ln in reversed(lines):
                    b = len(ln.encode("utf-8"))
                    if acc + b > line_budget and keep:
                        break
                    keep.append(ln)
                    acc += b
                keep.reverse()
                tmp = single_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(keep)
                os.replace(tmp, single_path)
                removed += max(0, len(lines) - len(keep))
            except OSError:
                pass
        return removed

    def record(
        self,
        raw_text,
        clean_text,
        rules,
        flagged,
        source="clipboard",
        sentences_count=0,
        enabled=True,
    ):
        os.makedirs(self.log_dir, exist_ok=True)
        raw_store, raw_trunc = _truncate_text(raw_text)
        clean_store, clean_trunc = _truncate_text(clean_text)
        entry = {
            "id": uuid.uuid4().hex[:10],
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "source": source,
            "cleaner_enabled": bool(enabled),
            "raw_chars": len(raw_text or ""),
            "clean_chars": len(clean_text or ""),
            "sentences_count": int(sentences_count),
            "truncated": raw_trunc or clean_trunc,
            "rules_applied": {k: v for k, v in (rules or {}).items() if v},
            "flagged_artifacts": flagged or [],
            "raw_text": raw_store,
            "clean_text": clean_store,
        }
        try:
            files = self._list_log_files()
            active_path = self._choose_active_file(files)
            with open(active_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

            last_path = self._last_path()
            tmp = last_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(entry, f, indent=2, ensure_ascii=False)
            os.replace(tmp, last_path)

            self.enforce_ceiling()
        except Exception as exc:
            print(f"[TTS Log] Failed to record sanitize entry: {exc}", flush=True)
        return entry

    def get_last(self):
        last_path = self._last_path()
        if os.path.exists(last_path):
            try:
                with open(last_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        files = self._list_log_files()
        if not files:
            return None
        try:
            with open(files[-1][2], "r", encoding="utf-8", errors="ignore") as f:
                lines = [ln.strip() for ln in f if ln.strip()]
            if lines:
                return json.loads(lines[-1])
        except Exception:
            pass
        return None

    def get_stats(self):
        files = self._list_log_files()
        last_path = self._last_path()
        last_size = os.path.getsize(last_path) if os.path.exists(last_path) else 0
        total_bytes = sum(item[3] for item in files) + last_size
        total_mb = total_bytes / (1024 * 1024)
        usage_pct = (total_bytes / self.max_bytes * 100.0) if self.max_bytes > 0 else 0.0
        return {
            "log_dir": self.log_dir,
            "file_count": len(files),
            "total_bytes": total_bytes,
            "total_mb": round(total_mb, 3),
            "max_mb": round(self.max_mb, 1),
            "usage_pct": round(usage_pct, 2),
        }

    def clear(self):
        files = self._list_log_files()
        removed = 0
        for _, _, path, _ in files:
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
        last_path = self._last_path()
        if os.path.exists(last_path):
            try:
                os.remove(last_path)
                removed += 1
            except OSError:
                pass
        return removed
