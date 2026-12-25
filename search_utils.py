import re
import unicodedata
from typing import List, Optional, Tuple

from utils import parse_absolute_episode, strip_anime_noise

# Quality constants
RES_4K = "4K"
RES_1080P = "1080p"
RES_720P = "720p"
RES_480P = "480p"
RES_360P = "360p"
RES_UNKNOWN = "Unknown"

_ASPECT_RATIOS = {(4, 3), (16, 9), (16, 10), (21, 9), (3, 2), (5, 4)}

# Regexes for matching (avoid \b failing around underscores in filenames)
RE_YEAR = re.compile(r'(?<![A-Za-z0-9])(19\d{2}|20\d{2})(?![A-Za-z0-9])')
RE_EPISODE_EXPLICIT = re.compile(
    r'(?<![A-Za-z0-9])[sS]\s*(\d{1,2})\s*[eE]\s*(\d{1,3})(?![0-9pPiI])'
    r'|(?<![A-Za-z0-9])[tT]emp(?:orada)?\s*(\d{1,2})\s*[cC]ap(?:itulo)?\s*(\d{1,3})(?![0-9])'
    r'|(?<!\d)(\d{1,2})[xX](\d{1,3})(?![a-zA-Z0-9])',
    re.IGNORECASE
)
RE_EPISODE_MULTI_CONT = re.compile(
    r'^(?:[.\-_ &]+(?:[eE]\s*)?|[eE])(\d{1,3})(?![a-zA-Z0-9])'
)
RE_EPISODE_ONLY = re.compile(
    r'(?<![A-Za-z0-9])[eE]p(?:isode)?\s*(\d{1,3})(?![a-zA-Z0-9])'
    r'|(?<![A-Za-z0-9])[cC]ap(?:itulo)?\s*(\d{1,3})(?![a-zA-Z0-9])',
    re.IGNORECASE
)
RE_CLEANUP = re.compile(r'[._\-\[\]()\'’‘ʼ"“”–—,!?:;/\\+*~]')
RE_APOSTROPHE = re.compile(r"['’‘ʼ]")
RE_QUERY_PUNCT = re.compile(r'["“”?!,:;\-\(\)\[\]—–/\\+*~]')
RE_SPACES = re.compile(r'\s+')
RE_EXTENSION = re.compile(
    r'\.(?:mkv|mp4|avi|mov|wmv|m4v|webm|flv|ts|m2ts|zip|rar|7z)(?:\.0\d{2,3})?$',
    re.IGNORECASE,
)
RE_SPLIT_SUFFIX = re.compile(r'\.0\d{2,3}$')

_RES_PATTERNS = (
    (re.compile(r'(?<![a-z0-9])(?:(?:2160|216o)[pi]|3840x2160|4k|uhd|ultrahd)(?![a-z0-9])', re.IGNORECASE), RES_4K),
    (re.compile(r'(?<![a-z0-9])(?:(?:1080|1o8o|108o|1o80)[pi]|1920x1080|fhd|fullhd)(?![a-z0-9])', re.IGNORECASE), RES_1080P),
    (re.compile(r'(?<![a-z0-9])(?:(?:720|72o)[pi]|1280x720)(?![a-z0-9])', re.IGNORECASE), RES_720P),
    (re.compile(r'(?<![a-z0-9])(?:480|48o)[pi](?![a-z0-9])', re.IGNORECASE), RES_480P),
    (re.compile(r'(?<![a-z0-9])(?:360|36o)[pi](?![a-z0-9])', re.IGNORECASE), RES_360P),
)

_RES_SCORES = {
    RES_4K: 60,
    RES_1080P: 50,
    RES_720P: 40,
    RES_480P: 30,
    RES_360P: 20,
}


def normalize_text(text: str) -> str:
    if not text:
        return ""
    text = RE_EXTENSION.sub("", text)
    text = RE_SPLIT_SUFFIX.sub("", text)
    text = RE_CLEANUP.sub(" ", text)
    decomposed = unicodedata.normalize('NFKD', text)
    cleaned = "".join(c for c in decomposed if unicodedata.category(c) != 'Mn')
    return RE_SPACES.sub(" ", cleaned).strip().lower()


def _normalize_compact_apostrophes(text: str) -> str:
    if not text:
        return ""
    return normalize_text(RE_APOSTROPHE.sub("", text))


def _sanitize_query_title(title: str) -> str:
    if not title:
        return ""
    clean = RE_APOSTROPHE.sub("", title)
    clean = RE_QUERY_PUNCT.sub(" ", clean)
    return RE_SPACES.sub(" ", clean).strip()


def extract_season_episode_pairs(text: str) -> List[Tuple[int, int]]:
    """Return all (season, episode) pairs matched in text, including multi-episode ranges like S01E01.E02."""
    if not text:
        return []

    raw = RE_EXTENSION.sub("", text)
    raw = RE_SPLIT_SUFFIX.sub("", raw)
    match = RE_EPISODE_EXPLICIT.search(raw)
    if not match:
        # Try normalized form only for S/E and Temp/Cap (never collapse '.' before 'x' tokens)
        norm = normalize_text(raw)
        se_only = re.search(
            r'(?<![a-z0-9])[sS]\s*(\d{1,2})\s*[eE]\s*(\d{1,3})(?![a-z0-9])'
            r'|(?<![a-z0-9])[tT]emp(?:orada)?\s*(\d{1,2})\s*[cC]ap(?:itulo)?\s*(\d{1,3})(?![a-z0-9])',
            norm,
            re.IGNORECASE,
        )
        if not se_only:
            return []
        g = se_only.groups()
        s_str, e_str = g[0] or g[2], g[1] or g[3]
        tail = norm[se_only.end():]
        is_x = False
    else:
        g = match.groups()
        is_x = g[4] is not None
        s_str = g[0] or g[2] or g[4]
        e_str = g[1] or g[3] or g[5]
        tail = raw[match.end():]

    if s_str is None or e_str is None:
        return []
    try:
        season = int(s_str)
        first_ep = int(e_str)
    except ValueError:
        return []

    if is_x:
        if (season, first_ep) in _ASPECT_RATIOS and len(e_str) == 1:
            return []
        if season == first_ep and RE_YEAR.search(raw) and not (len(e_str) >= 2 and e_str.startswith("0")):
            return []

    pairs = [(season, first_ep)]
    cur_ep = first_ep
    pos = 0
    # Consume chained double/multi-episode markers such as S01E01.E02, S01E01-E02, S01E01E02, S01E01-02
    while len(pairs) < 6 and pos < len(tail):
        cm = RE_EPISODE_MULTI_CONT.match(tail[pos:])
        if not cm:
            break
        raw_token = cm.group(0)
        has_e = bool(re.search(r'[eE]\s*\d', raw_token))
        try:
            next_ep = int(cm.group(1))
        except ValueError:
            break
        if next_ep <= cur_ep or next_ep > 999:
            break
        if not has_e and next_ep != cur_ep + 1:
            break
        if has_e and (next_ep - cur_ep) > 4:
            break
        pairs.append((season, next_ep))
        cur_ep = next_ep
        pos += cm.end()

    return pairs


def extract_season_episode_pair(text: str) -> Optional[Tuple[int, int]]:
    pairs = extract_season_episode_pairs(text)
    return pairs[0] if pairs else None


def extract_standalone_episode(text: str) -> Optional[int]:
    if not text:
        return None
    if RE_YEAR.search(text):
        return None
    match = RE_EPISODE_ONLY.search(text) or RE_EPISODE_ONLY.search(normalize_text(text))

    if match:
        g = match.groups()
        e = g[0] or g[1]
        if e is not None:
            try:
                return int(e)
            except ValueError:
                pass
    return None


def parse_video_resolution(raw_name: str) -> str:
    if not raw_name:
        return RES_UNKNOWN
    tag = raw_name.lower()
    for pat, label in _RES_PATTERNS:
        if pat.search(tag):
            return label
    return RES_UNKNOWN


def get_resolution_score(res: str) -> int:
    return _RES_SCORES.get(res, 0)


def _has_title_match(norm_title: str, norm_combined: str) -> bool:
    if not norm_title or not norm_combined:
        return False
    if f" {norm_title} " in f" {norm_combined} ":
        return True
    keywords = norm_title.split()
    words_in_combined = set(norm_combined.split())
    return bool(keywords) and all(kw in words_in_combined for kw in keywords)


class VideoMatcher:
    def __init__(self, score_threshold: int = 55):
        self.score_threshold = score_threshold

    def calculate_match_score(
        self,
        filename: str,
        caption: str,
        title: str,
        year: Optional[int] = None,
        season: Optional[int] = None,
        episode: Optional[int] = None,
        alt_titles: Optional[List[str]] = None,
        abs_episode: Optional[int] = None,
    ) -> int:
        clean_fn = strip_anime_noise(filename or "")
        clean_cap = strip_anime_noise(caption or "")
        combined = f"{clean_fn} {clean_cap}"
        norm_combined = normalize_text(combined)

        candidate_titles = [title] if title else []
        for alt in alt_titles or []:
            if alt and str(alt).strip():
                candidate_titles.append(str(alt).strip())

        best_title_score = 0
        compact_combined = None
        for cand in candidate_titles:
            norm_cand = normalize_text(cand)
            if _has_title_match(norm_cand, norm_combined):
                best_title_score = 60
                break
            if compact_combined is None:
                compact_combined = _normalize_compact_apostrophes(combined)
            if _has_title_match(_normalize_compact_apostrophes(cand), compact_combined):
                best_title_score = 60
                break

        if best_title_score == 0:
            return 0

        score = best_title_score

        if year is not None:
            # Prefer years extracted from the filename over caption notes when both are present
            file_years = [int(y) for y in RE_YEAR.findall(clean_fn)]
            cap_years = [int(y) for y in RE_YEAR.findall(clean_cap)]
            found_years = file_years if file_years else cap_years
            if year in found_years:
                score += 20
            elif any(abs(y - year) == 1 for y in found_years):
                score += 5
            elif not found_years:
                score += 5
            else:
                score -= 10

        se_file_list = extract_season_episode_pairs(clean_fn)
        se_cap_list = extract_season_episode_pairs(clean_cap)

        if season is not None and episode is not None:
            target = (season, episode)
            if target in se_file_list or target in se_cap_list:
                score += 20
            elif se_file_list or se_cap_list:
                return 0
            else:
                matched_ep = False
                if abs_episode is not None:
                    abs_file = parse_absolute_episode(clean_fn)
                    abs_cap = parse_absolute_episode(clean_cap)
                    if abs_file == abs_episode or abs_cap == abs_episode:
                        score += 20
                        matched_ep = True
                    elif abs_file is not None or abs_cap is not None:
                        return 0
                if not matched_ep:
                    if season == 1:
                        ep_file = extract_standalone_episode(clean_fn)
                        ep_cap = extract_standalone_episode(clean_cap)
                        if ep_file == episode or ep_cap == episode:
                            score += 20
                        elif ep_file is not None or ep_cap is not None:
                            return 0
                        else:
                            score -= 10
                    else:
                        score -= 10
        elif abs_episode is not None:
            abs_file = parse_absolute_episode(clean_fn)
            abs_cap = parse_absolute_episode(clean_cap)
            if abs_file == abs_episode or abs_cap == abs_episode:
                score += 20
            elif abs_file is not None or abs_cap is not None:
                return 0
            elif (1, abs_episode) in se_file_list or (1, abs_episode) in se_cap_list:
                score += 20
            elif se_file_list or se_cap_list:
                return 0
            else:
                score -= 10
        elif season is None:
            if se_file_list or se_cap_list:
                score -= 45

        return max(0, min(100, score))

    def make_movie_search_queries(self, title: str, year: Optional[int] = None) -> List[str]:
        clean_name = _sanitize_query_title(title)
        if not clean_name:
            return []
        queries = []
        if year is not None:
            queries.append(f"{clean_name} {year}")
        queries.append(clean_name)

        deduped = []
        for q in queries:
            lowered = q.lower()
            if lowered not in deduped:
                deduped.append(lowered)
        return deduped

    def make_series_search_queries(self, title: str, season: int, episode: int) -> List[str]:
        clean_name = _sanitize_query_title(title)
        if not clean_name:
            return []

        s = str(season)
        e = str(episode)
        s_padded = s.zfill(2)
        e_padded = e.zfill(2)

        variations = [
            clean_name,
            f"{clean_name} s{s_padded}e{e_padded}",
            f"{clean_name} {s}x{e_padded}",
            f"{clean_name} {s_padded}x{e_padded}",
            f"{clean_name} s{s}e{e}",
            f"{clean_name} {s}x{e}",
            f"{clean_name} s{s} e{e}",
            f"{clean_name} s{s_padded} e{e_padded}",
        ]

        deduped = []
        for v in variations:
            lowered = v.lower()
            if lowered not in deduped:
                deduped.append(lowered)
        return deduped
