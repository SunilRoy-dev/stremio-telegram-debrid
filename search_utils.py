import re
import unicodedata
from typing import List, Optional, Tuple

from utils import (
    parse_absolute_episode,
    parse_season_episode_pairs,
    strip_anime_noise,
)

# Quality constants
RES_4K = "4K"
RES_1080P = "1080p"
RES_720P = "720p"
RES_480P = "480p"
RES_360P = "360p"
RES_UNKNOWN = "Unknown"

_ASPECT_RATIOS = {(4, 3), (16, 9), (16, 10), (21, 9), (3, 2), (5, 4)}

# Regexes for matching (avoid \b failing around underscores in filenames)
RE_YEAR = re.compile(r'(?<![A-Za-z0-9])(19\d{2}|20[0-3]\d)(?![A-Za-z0-9])')
RE_EPISODE_EXPLICIT = re.compile(
    r'(?<![A-Za-z0-9])[sS]\s*(\d{1,2})\s*[eE]\s*(\d{1,3})(?![0-9])'
    r'|(?<![A-Za-z0-9])[tT]emp(?:orada)?\s*(\d{1,2})\s*[cC]ap(?:itulo)?\s*(\d{1,3})(?![0-9])'
    r'|(?<!\d)(\d{1,2})[xX](\d{1,3})(?![a-zA-Z0-9])',
    re.IGNORECASE
)
RE_EPISODE_MULTI_CONT = re.compile(
    r'^(?:(?P<dash>\s*[-–—]\s*)(?:[eE]\s*)?|[.\-_ &]+(?:[sS]\d{1,2}\s*)?[eE]\s*|[eE])(?P<ep>\d{1,3})(?![0-9]|\.\d)'
)
RE_EPISODE_ONLY = re.compile(
    r'(?<![A-Za-z0-9])[eE]p(?:isode)?\s*(\d{1,4})(?![a-zA-Z0-9])'
    r'|(?<![A-Za-z0-9])[cC]ap(?:itulo)?\s*(\d{1,4})(?![a-zA-Z0-9])',
    re.IGNORECASE
)
RE_CLEANUP = re.compile(r'[._\-\[\]()\'’‘ʼ"“”–—,!?:;/\\+*~]')
RE_APOSTROPHE = re.compile(r"['’‘ʼ]")
RE_QUERY_PUNCT = re.compile(r'["“”?!,:;\-\(\)\[\]—–/\\+*~._&]')
RE_SPACES = re.compile(r'\s+')
RE_EXTENSION = re.compile(
    r'\.(?:mkv|mp4|avi|mov|wmv|m4v|webm|flv|ts|m2ts|mpg|mpeg|ogv|3gp|srt|vtt|ass|ssa|zip|rar|7z)(?:\.0\d{2,3})?$',
    re.IGNORECASE,
)
RE_SPLIT_SUFFIX = re.compile(r'\.0\d{2,3}$')

_RES_PATTERNS = (
    (re.compile(r'(?<![a-z0-9])(?:(?:4320)[pi]|7680\s*x\s*4320|8k)(?![a-z0-9])', re.IGNORECASE), "8K"),
    (re.compile(r'(?<![a-z0-9])(?:(?:2160|216o)[pi]|3840\s*x\s*2160|4k|uhd|ultrahd)(?![a-z0-9])', re.IGNORECASE), RES_4K),
    (re.compile(r'(?<![a-z0-9])(?:(?:1440)[pi]|2560\s*x\s*1440|2k|qhd)(?![a-z0-9])', re.IGNORECASE), "1440p"),
    (re.compile(r'(?<![a-z0-9])(?:(?:1080|1o8o|108o|1o80)[pi]|1920\s*x\s*1080|fhd|fullhd)(?![a-z0-9])', re.IGNORECASE), RES_1080P),
    (re.compile(r'(?<![a-z0-9])(?:(?:720|72o)[pi]|1280\s*x\s*720)(?![a-z0-9])', re.IGNORECASE), RES_720P),
    (re.compile(r'(?<![a-z0-9])(?:576)[pi](?![a-z0-9])', re.IGNORECASE), "576p"),
    (re.compile(r'(?<![a-z0-9])(?:480|48o)[pi](?![a-z0-9])', re.IGNORECASE), RES_480P),
    (re.compile(r'(?<![a-z0-9])(?:360|36o)[pi](?![a-z0-9])', re.IGNORECASE), RES_360P),
)

_RES_SCORES = {
    "8K": 70,
    RES_4K: 60,
    "1440p": 55,
    RES_1080P: 50,
    RES_720P: 40,
    "576p": 35,
    RES_480P: 30,
    RES_360P: 20,
}


def normalize_text(text: str) -> str:
    if not text:
        return ""
    text = RE_EXTENSION.sub("", text)
    text = RE_SPLIT_SUFFIX.sub("", text)
    text = text.replace("&", " and ")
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
    """Return all (season, episode) pairs matched in text, delegating to the unified utils parser."""
    return parse_season_episode_pairs(text)


def extract_season_episode_pair(text: str) -> Optional[Tuple[int, int]]:
    pairs = extract_season_episode_pairs(text)
    return pairs[0] if pairs else None


def extract_standalone_episode(text: str) -> Optional[int]:
    if not text:
        return None
    year_m = RE_YEAR.search(text)
    match = RE_EPISODE_ONLY.search(text) or RE_EPISODE_ONLY.search(normalize_text(text))
    if match:
        if year_m is not None and year_m.start() > match.start():
            return None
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
        norm_fn = normalize_text(clean_fn)
        norm_cap = normalize_text(clean_cap)
        generic_fn = norm_fn in ("", "video", "document", "file", "telegram file")

        candidate_titles = [title] if title else []
        for alt in alt_titles or []:
            if alt and str(alt).strip():
                candidate_titles.append(str(alt).strip())

        def _title_hits(raw_text: str, norm_text: str) -> bool:
            compact_text = None
            for cand in candidate_titles:
                norm_cand = normalize_text(cand)
                if _has_title_match(norm_cand, norm_text):
                    return True
                if compact_text is None:
                    compact_text = _normalize_compact_apostrophes(raw_text)
                if _has_title_match(_normalize_compact_apostrophes(cand), compact_text):
                    return True
            return False

        # Prefer filename for title matching; use caption only when filename is generic/missing title
        title_matched_in_fn = bool(norm_fn) and _title_hits(clean_fn, norm_fn)
        if title_matched_in_fn:
            best_title_score = 60
        elif generic_fn and norm_cap and _title_hits(clean_cap, norm_cap):
            best_title_score = 60
        elif not title_matched_in_fn and norm_cap and _title_hits(clean_cap, norm_cap):
            # Allow caption title match only when filename has no conflicting real title (e.g. short/opaque ID names)
            fn_has_meaningful_words = any(len(w) >= 3 and not w.isdigit() for w in norm_fn.split())
            if fn_has_meaningful_words:
                return 0
            best_title_score = 60
        else:
            return 0

        score = best_title_score

        if year is not None:
            # Exclude years that belong to the title itself (e.g. "Blade Runner 2049", "1917", "2001: A Space Odyssey")
            title_year_tokens = set()
            for cand in candidate_titles:
                for yt in RE_YEAR.findall(cand):
                    title_year_tokens.add(int(yt))
            file_years = [int(y) for y in RE_YEAR.findall(clean_fn) if int(y) not in title_year_tokens]
            cap_years = [int(y) for y in RE_YEAR.findall(clean_cap) if int(y) not in title_year_tokens]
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
        # Never let a caption episode override an explicit episode already found in the filename
        se_list = se_file_list if se_file_list else se_cap_list

        if season is not None and episode is not None:
            target = (season, episode)
            if target in se_list:
                score += 20
            elif abs_episode is not None and (
                (1, abs_episode) in se_list
                or (not se_file_list and parse_absolute_episode(clean_fn) == abs_episode)
                or (se_file_list and parse_absolute_episode(clean_fn) == abs_episode)
            ):
                # Anime/long-running standalone numbers like "- 25v2" parse as (1, 25); accept via abs_episode mapping
                score += 20
            elif se_list:
                return 0
            else:
                matched_ep = False
                if abs_episode is not None:
                    abs_file = parse_absolute_episode(clean_fn)
                    abs_cap = parse_absolute_episode(clean_cap)
                    abs_val = abs_file if abs_file is not None else abs_cap
                    if abs_val == abs_episode:
                        score += 20
                        matched_ep = True
                    elif abs_val is not None:
                        return 0
                if not matched_ep:
                    if season == 1:
                        ep_file = extract_standalone_episode(clean_fn)
                        ep_cap = extract_standalone_episode(clean_cap)
                        ep_val = ep_file if ep_file is not None else ep_cap
                        if ep_val == episode:
                            score += 20
                        elif ep_val is not None:
                            return 0
                        else:
                            # Unnumbered file must not pass as a specific episode
                            return 0
                    else:
                        return 0
        elif abs_episode is not None:
            abs_file = parse_absolute_episode(clean_fn)
            abs_cap = parse_absolute_episode(clean_cap)
            abs_val = abs_file if abs_file is not None else abs_cap
            if abs_val == abs_episode:
                score += 20
            elif abs_val is not None:
                return 0
            elif (1, abs_episode) in se_list:
                score += 20
            elif se_list:
                return 0
            else:
                return 0
        elif season is None:
            if se_list:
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
