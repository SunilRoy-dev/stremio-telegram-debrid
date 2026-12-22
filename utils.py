import re
import logging
import unicodedata

logger = logging.getLogger("utils")

VIDEO_EXTENSIONS = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".ts", ".m2ts", ".m4v")
SUBTITLE_EXTENSIONS = (".srt", ".vtt", ".ass", ".ssa", ".sub")

_MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
    ".wmv": "video/x-ms-wmv",
    ".flv": "video/x-flv",
    ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
}


def format_size(bytes_size: int) -> str:
    if not bytes_size:
        return "0 B"
    try:
        size = float(bytes_size)
    except (TypeError, ValueError):
        return "0 B"
    if size <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} TB"


def is_video_file(filename: str) -> bool:
    return bool(filename) and filename.strip().lower().endswith(VIDEO_EXTENSIONS)


def is_subtitle_file(filename: str) -> bool:
    return bool(filename) and filename.strip().lower().endswith(SUBTITLE_EXTENSIONS)


def infer_video_mime(filename: str, telegram_mime: str = None) -> str:
    """Prefer container extension over generic Telegram mime types like application/octet-stream."""
    if filename:
        lower = filename.strip().lower()
        for ext, mime in _MIME_BY_EXT.items():
            if lower.endswith(ext):
                return mime
    if telegram_mime and telegram_mime not in ("application/octet-stream", "application/x-binary"):
        return telegram_mime
    return "video/mp4"


_CONTAINER_BADGE_BY_EXT = {
    ".mkv": "MKV",
    ".mp4": "MP4",
    ".m4v": "MP4",
    ".webm": "WEBM",
    ".avi": "AVI",
    ".mov": "MOV",
    ".wmv": "WMV",
    ".flv": "FLV",
    ".ts": "TS",
    ".m2ts": "TS",
    ".zip": "ZIP",
}

_CONTAINER_BADGE_BY_MIME = {
    "video/x-matroska": "MKV",
    "video/mkv": "MKV",
    "video/mp4": "MP4",
    "video/webm": "WEBM",
    "video/x-msvideo": "AVI",
    "video/quicktime": "MOV",
    "video/mp2t": "TS",
    "application/zip": "ZIP",
}


def get_container_badge(filename: str, telegram_mime: str = "") -> str:
    """Return a short uppercase container label (e.g. MKV, MP4) from filename or MIME type."""
    if filename:
        lower = re.sub(r"\.0\d{2,3}$", "", filename.strip().lower())
        for ext, badge in _CONTAINER_BADGE_BY_EXT.items():
            if lower.endswith(ext):
                return badge
    mime = (telegram_mime or "").strip().lower().split(";", 1)[0]
    if mime in _CONTAINER_BADGE_BY_MIME:
        return _CONTAINER_BADGE_BY_MIME[mime]
    if "matroska" in mime:
        return "MKV"
    if "webm" in mime:
        return "WEBM"
    if "mp4" in mime:
        return "MP4"
    return ""


def get_message_filename(msg) -> str:
    """Extract the most informative filename for a Telegram media message."""
    media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
    if not media:
        return ""
    raw_name = (getattr(media, "file_name", None) or "").strip()
    caption = (getattr(msg, "caption", None) or "").strip()
    first_cap_line = caption.splitlines()[0].strip() if caption else ""

    # Telegram often names forwarded/re-encoded videos "video.mp4" or omits file_name
    if not raw_name or raw_name.lower() in ("video.mp4", "video.mkv", "document", "file"):
        if first_cap_line:
            return first_cap_line
    return raw_name or first_cap_line or f"Telegram File {getattr(msg, 'id', 'unknown')}"


_NORM_MAP = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
    "uno": "1", "dos": "2", "tres": "3", "cuatro": "4", "cinco": "5",
    "seis": "6", "siete": "7", "ocho": "8", "nueve": "9", "diez": "10",
    "temporada": "season", "temp": "season", "capitulo": "episode",
    "capítulo": "episode", "cap": "episode", "ep": "episode",
}


def _normalize_filename(text: str) -> str:
    if not text:
        return ""
    t = re.sub(r"[._\-]", " ", re.sub(r"\.[a-z0-9]{2,5}$", "", text.lower()))
    return " ".join(_NORM_MAP.get(w, w) for w in t.split())


_SEASON_EPISODE_PATTERNS = [
    re.compile(r"(?<![a-z0-9])s\s*(?P<s>\d{1,2})\s*[.\-_ ]?\s*e\s*(?P<e>\d{1,3})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])season\s*(?P<s>\d{1,2})\D{0,10}?episode\s*(?P<e>\d{1,3})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])t\s*(?P<s>\d{1,2})\s*[.\-_ ]?\s*c\s*(?P<e>\d{1,3})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<!\d)(?P<s>\d{1,2})\s*[xX]\s*(?P<e>\d{1,3})(?!\d)"),
]

_EPISODE_SEASON_PATTERNS = [
    re.compile(r"(?<![a-z0-9])e\s*(?P<e>\d{1,3})\s*[.\-_ xX]?\s*s\s*(?P<s>\d{1,2})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])episode\s*(?P<e>\d{1,3})\D{0,10}?season\s*(?P<s>\d{1,2})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])c\s*(?P<e>\d{1,3})\s*[.\-_ ]?\s*t\s*(?P<s>\d{1,2})(?![a-z0-9])", re.IGNORECASE),
]

_STANDALONE_EPISODE_PATTERNS = [
    re.compile(r"(?<![a-z0-9])ep(?:isode)?\s*[.\-_ ]?\s*(?P<e>\d{1,3})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])cap(?:itulo|ítulo)?\s*[.\-_ ]?\s*(?P<e>\d{1,3})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"\[(?P<e>\d{2,3})\]"),
    re.compile(r"(?:^|[\s\-_])[-–]\s*(?P<e>\d{2,3})\s*(?:[-–]|$|\.)"),
]


def parse_season_episode(filename: str) -> tuple:
    if not filename:
        return None, None

    fn = _normalize_filename(filename)
    for pat in _SEASON_EPISODE_PATTERNS + _EPISODE_SEASON_PATTERNS:
        m = pat.search(fn)
        if m:
            try:
                return int(m.group("s")), int(m.group("e"))
            except (ValueError, KeyError, IndexError):
                pass

    for pat in _STANDALONE_EPISODE_PATTERNS:
        m = pat.search(fn)
        if m:
            try:
                return 1, int(m.group("e"))
            except (ValueError, KeyError, IndexError):
                pass

    return None, None


def matches_episode(filename: str, season: int, episode: int) -> bool:
    if season is None or episode is None:
        return True

    f_season, f_episode = parse_season_episode(filename)
    if f_season == season and f_episode == episode:
        return True
    if f_season is not None and f_episode is not None:
        return False

    fn = _normalize_filename(filename)
    patterns = [
        rf"\bs\s*{season:02d}\s*[.\-_ ]?\s*e\s*{episode:02d}\b",
        rf"\bs\s*{season}\s*[.\-_ ]?\s*e\s*{episode:02d}\b",
        rf"(?<!\d){season}[xX]{episode:02d}(?!\d)",
        rf"(?<!\d){season}[xX]{episode}(?!\d)",
        rf"\[season\s*0*{season}\].*?\[episode\s*0*{episode}\]",
        rf"season\s*0*{season}\D{{0,20}}?episode\s*0*{episode}(?!\d)",
        rf"\bt\s*{season:02d}\s*c\s*{episode:02d}\b",
        rf"\bt\s*{season}\s*c\s*{episode}\b",
    ]

    # Guard bare numeric form (e.g. 102) against resolutions (720p/1080p/480p) and years
    compact_num = f"{season}{episode:02d}"
    if not (len(compact_num) == 4 and compact_num[:2] in ("19", "20")):
        patterns.append(rf"(?<!\d){season}{episode:02d}(?![0-9pPiI])")

    has_explicit_season = any(
        re.search(p, fn, re.IGNORECASE)
        for p in (r"\bs\d", r"\bseason\s*\d", r"\bt\d", r"\d+[xX]")
    )
    if season == 1 and not has_explicit_season:
        patterns.extend([
            rf"\bepisode\s*0*{episode}\b",
            rf"\bcap\s*0*{episode}\b",
            rf"\[0*{episode}\]",
            rf"[-–]\s*0*{episode:02d}\s*(?:[-–]|$)",
        ])

    return any(re.search(pat, fn, re.IGNORECASE) for pat in patterns)


_SUB_TAG_RE = re.compile(
    r"(?:[._\- ]+(?:eng|en|english|spa|es|spanish|fre|fr|french|hin|hi|hindi|"
    r"tam|tel|mal|kan|por|pt|ger|deu|de|ita|rus|jpn|kor|chi|zho|ara|dut|nld|pol|tur|ind|"
    r"sdh|forced|cc|sub|subtitle|srt|vtt|ass))+$",
    re.IGNORECASE,
)


def matches_subtitle(video_filename: str, sub_filename: str) -> bool:
    if not video_filename or not sub_filename:
        return False

    v_base = video_filename.strip().lower()
    v_base = re.sub(r"\.0\d{2,3}$", "", v_base)
    v_base = v_base.rsplit(".", 1)[0]
    s_base = sub_filename.strip().lower().rsplit(".", 1)[0]
    s_base_clean = _SUB_TAG_RE.sub("", s_base).strip(" ._-")
    if not s_base_clean or not v_base:
        return False
    if s_base_clean == v_base:
        return True
    if len(s_base_clean) < 3:
        return False

    v_norm = re.sub(r"[._\-]+", " ", v_base).strip()
    s_norm = re.sub(r"[._\-]+", " ", s_base_clean).strip()
    if len(s_norm) < 3:
        return False
    return (
        f" {s_norm} " in f" {v_norm} "
        or (len(v_norm) >= 3 and f" {v_norm} " in f" {s_norm} ")
    )


def get_search_query_from_filename(filename: str) -> str:
    if not filename:
        return ""
    name = re.sub(r"[._\-]", " ", filename.lower().rsplit(".", 1)[0])
    terms = r"\b(2160p|1080p|720p|480p|360p|4k|8k|10bit|h264|x264|h265|x265|hevc|bluray|hdrip)\b"
    match = re.search(terms, name)
    if match:
        name = name[:match.start()]
    return re.sub(r"\s+", " ", name).strip()


# Matches ".mkv.001", ".mp4.0001", ".zip.001", etc. (avoids years like ".2024" or ".1080")
_SPLIT_EXT_SUFFIX_RE = re.compile(
    r"(\.(?:mp4|mkv|avi|mov|wmv|flv|webm|ts|m2ts|m4v|zip|rar|7z|bin|tar))\.(\d{3,4})$",
    re.IGNORECASE,
)
# Matches generic ".001" .. ".099" / ".0001" .. ".0999" at end of filename (safe against .1080 / .2024)
_SPLIT_ZERO_SUFFIX_RE = re.compile(r"\.(0\d{2,3})$")
# Matches ".001.mp4" / ".0001.mp4" style zero-padded index directly before extension
_SPLIT_PRE_EXT_ZERO_RE = re.compile(
    r"[._\- ](0\d{2,3})(\.(?:mp4|mkv|avi|mov|wmv|flv|webm|ts|m2ts|m4v|zip|rar))$",
    re.IGNORECASE,
)
# Matches Part / Pt / CD / Disc markers with strict trailing boundary so "Part.1080p" never matches
_SPLIT_MARKER_RE = re.compile(
    r"(?:[\(\[\s._\-]+)(?:part|pt|cd|dis[ck])[._\- ]*(\d{1,3})"
    r"(?:[._\- ]*(?:of|/)[._\- ]*\d{1,3})?[\)\]]*(?=$|[\s._\-\)\]])",
    re.IGNORECASE,
)
# Matches standalone "1of2", "1 of 2", "1_of_2" or bracketed "(1/2)" / "[1/2]"
_SPLIT_OF_RE = re.compile(
    r"(?:[\s._\-]+(\d{1,2})[._\- ]*of[._\- ]*(\d{1,2})|[\(\[]\s*(\d{1,2})\s*(?:of|/)\s*(\d{1,2})\s*[\)\]])"
    r"(?=$|[\s._\-\)\]])",
    re.IGNORECASE,
)


def _strip_match_into_base(clean: str, m) -> str:
    before = clean[:m.start()].rstrip(" ._-([")
    after = clean[m.end():].lstrip(" _-)]")

    if after:
        if after.startswith("."):
            base = before + after
        else:
            sep = "." if "." in before and " " not in before else " "
            base = f"{before}{sep}{after}" if before else after
    else:
        base = before

    base = re.sub(r"\.{2,}", ".", base)
    base = re.sub(r"\s+", " ", base).strip(" ._-")
    # Reject empty or extension-only bases like ".mkv"
    if not base or base.startswith("."):
        return ""
    stem = base.rsplit(".", 1)[0].strip() if "." in base else base
    if not stem:
        return ""
    return base


def parse_split_info(filename: str) -> tuple:
    """
    Detect split/multi-part filenames and return (base_name, part_number),
    or (None, None) for regular single files.
    """
    if not filename:
        return None, None

    # Use only the first line if a multi-line caption was passed
    clean = filename.splitlines()[0].strip()
    if not clean:
        return None, None

    m1 = _SPLIT_EXT_SUFFIX_RE.search(clean)
    if m1:
        base = clean[:m1.start(2) - 1].strip()
        return (base, int(m1.group(2))) if base else (None, None)

    m_zero = _SPLIT_ZERO_SUFFIX_RE.search(clean)
    if m_zero:
        base = clean[:m_zero.start()].strip()
        return (base, int(m_zero.group(1))) if base else (None, None)

    m_pre = _SPLIT_PRE_EXT_ZERO_RE.search(clean)
    if m_pre:
        base = (clean[:m_pre.start()] + m_pre.group(2)).strip()
        if base and not base.startswith("."):
            return base, int(m_pre.group(1))

    # Check part/pt/cd/disc markers (take the last match if there are multiple)
    matches = list(_SPLIT_MARKER_RE.finditer(clean))
    if matches:
        m = matches[-1]
        part = int(m.group(1))
        base = _strip_match_into_base(clean, m)
        if base:
            return base, part

    # Check standalone "1of2" / "1 of 2" / "(1/2)" / "[1/2]"
    of_matches = list(_SPLIT_OF_RE.finditer(clean))
    for m in reversed(of_matches):
        p_str = m.group(1) or m.group(3)
        t_str = m.group(2) or m.group(4)
        part, total = int(p_str), int(t_str)
        if 1 <= part <= total <= 99 and total >= 2:
            base = _strip_match_into_base(clean, m)
            if base:
                return base, part

    return None, None


# Kept for backwards compatibility; primary caching/rate-limiting lives in metadata.py
_metadata_cache = {}
_METADATA_CACHE_MAX = 256


async def get_metadata_from_cinemeta(meta_type: str, imdb_id: str) -> dict:
    """Fetch Cinemeta metadata using the shared, rate-limited, cached HTTP helper."""
    import metadata as meta_enricher

    result = await meta_enricher.get_cinemeta_meta(meta_type, imdb_id)
    if result:
        cache_key = f"{meta_type}:{imdb_id}"
        if len(_metadata_cache) >= _METADATA_CACHE_MAX:
            _metadata_cache.pop(next(iter(_metadata_cache)), None)
        _metadata_cache[cache_key] = result
    return result


_ROMAN_NUMS = [
    (r"\bx\b", "10"), (r"\bix\b", "9"), (r"\bviii\b", "8"), (r"\bvii\b", "7"),
    (r"\bvi\b", "6"), (r"\bv\b", "5"), (r"\biv\b", "4"), (r"\biii\b", "3"), (r"\bii\b", "2"),
]


def normalize_title(title: str) -> str:
    if not title:
        return ""
    t = "".join(c for c in unicodedata.normalize("NFD", title) if unicodedata.category(c) != "Mn").lower()
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    for pat, rep in _ROMAN_NUMS:
        t = re.sub(pat, rep, t)
    return re.sub(r"\s+", " ", t).strip()


_PREFIX_YEAR_RE = re.compile(r"(?<![A-Za-z0-9])(19\d{2}|20[0-3]\d)(?![A-Za-z0-9])")


def clean_title_prefix(filename: str) -> str:
    if not filename:
        return ""
    fn_lower = filename.lower()
    first_match_idx = len(filename)

    for pat in _SEASON_EPISODE_PATTERNS + _EPISODE_SEASON_PATTERNS + _STANDALONE_EPISODE_PATTERNS:
        m = pat.search(fn_lower)
        if m and m.start() > 0:
            first_match_idx = min(first_match_idx, m.start())

    # Skip a leading year token (e.g. "2025 Demo (2026).mkv")
    for ym in _PREFIX_YEAR_RE.finditer(filename):
        if ym.start() > 0:
            first_match_idx = min(first_match_idx, ym.start())
            break

    return filename[:first_match_idx].strip()


# Backwards-compatible alias
_clean_title_prefix = clean_title_prefix


def matches_title(filename: str, title: str) -> bool:
    if not title:
        return True

    norm_title = normalize_title(title)
    if not norm_title:
        return True
    prefix = clean_title_prefix(filename)
    norm_prefix = normalize_title(prefix) or normalize_title(filename)

    if f" {norm_title} " in f" {norm_prefix} ":
        return True

    words = [w for w in norm_title.split() if w not in ("a", "an", "the", "and", "or", "of", "in", "to", "for", "with")]
    if not words:
        words = norm_title.split()

    prefix_words = set(norm_prefix.split())
    return all(word in prefix_words for word in words)
