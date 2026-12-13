"""识别：三阶识别（规则阶 → TMDB 阶 → AI 阶）。

规则阶负责「把文件名洗干净」，专门针对现网引擎的已知失败模式（见 notes/识别样本集.md）：
1. `[...]` / `【...】` 字幕组前缀剥离；
2. `第N期` / `第YYYYMMDD期` 综艺期数解析（不再被当成电影）；
3. `Sxx` 后面没有 `Exx` → 整季合集（不再被当成 S01E01）；
4. `8月31日` / `更新` 这类追更噪声剥离；
5. 标题为空时从目录名 / 任务名继承；
6. 中英混排标题优先取单一语言片段，另一段作为 alt_title 供 TMDB 兜底。

TMDB 阶做「精确 → original_title → 中/英片段」的降级搜索；AI 阶只兜最后一把，
且未配置/不可用时静默降级（不抛异常、不影响已有结果）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date as _date
from difflib import SequenceMatcher
import logging
import os
import re
import threading
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.services.media_discovery import tmdb_search
from app.services.media_parser import (
    STOP_ROOT_DIRS,
    VIDEO_EXTS as _VIDEO_EXTS,
    convert_absolute_episode as convert_absolute_episode_via_seasons,
    extract_embedded_meta_tag,
    extract_homophone_dir_hint,
    is_residue_title as _is_residue_title,
    is_structural_or_library_dir,
    media_type_from_path,
    normalize_title_key as _normalize_for_compare,
    parse_dir_title,
    parse_media_path,
    trad_to_simp,
    work_title_from_parent,
)
from app.services.monitor_organize import ai_provider, episode_seq, identify_cache, naming
from app.services.monitor_organize.identify_normalizers import read_tmdbid_from_local_nfo
from app.services.tmdb_cache import (
    classify_tmdb_detail_result,
    fetch_tmdb_detail_lightweight,
    get_tmdb_detail_cached,
)

_DEFAULT_GET_TMDB_DETAIL_CACHED = get_tmdb_detail_cached

logger = logging.getLogger(__name__)

_RE_SEASON_EPISODE = re.compile(r"[Ss](\d{1,2})[\s._\-]*[Ee](\d{1,6})")
_RE_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_LIBRARY_DIR_NAMES = STOP_ROOT_DIRS

_TECH_TOKENS = frozenset(
    {
        "4k", "8k", "uhd", "hdr", "hdr10", "hdr10+", "dv", "dovi", "dolby", "vision", "atmos", "sdr", "hlg", "pq",
        "bluray", "blu-ray", "blu", "ray", "bd", "bdrip", "brrip", "webrip", "web", "web-dl", "webdl", "dl",
        "hdtv", "dvdrip", "hdrip", "remux", "hdtc", "tc", "ts", "cam", "rip", "imax", "hybrid",
        "hevc", "avc", "x264", "x265", "h264", "h265", "xvid", "divx", "av1", "hi10p", "10bit", "8bit",
        "aac", "ac3", "eac3", "dts", "dts-hd", "hd", "ma", "hq", "truehd", "flac", "mp3", "opus", "ddp", "ddpa", "dd", "dd+",
        "proper", "repack", "extended", "uncut", "remastered", "internal", "limited", "multi", "dual",
        "amzn", "nf", "dsnp", "hmax", "atvp", "pcok", "hulu", "itunes", "max", "pcs",
        "chs", "cht", "gb", "big5", "sub", "subs", "ass", "srt", "ssa", "vostfr",
        "complete", "season", "full", "vol", "volume", "fps",
    }
)
_TECH_TOKEN_RE = re.compile(
    r"^(?:\d{3,4}[pi]|\d{1,2}bit|\d{2,3}fps|(?:480|576|720|1080|2160|4320)|dd[p+a]?\d(?:\.\d)?|aac\d(?:\.\d)?|h\.?26[45])$",
    re.I,
)
_CJK_NOISE_TOKENS = frozenset(
    {
        "中字", "中文字幕", "中英字幕", "简繁", "简繁日", "简繁中", "字幕", "内封", "内嵌", "外挂", "内封字幕",
        "国语", "粤语", "日语", "英语", "双语", "国粤双语", "完整版", "导演剪辑版", "未删减", "修复版",
        "高清", "超清", "蓝光", "合集", "全集", "更新", "高清版", "无水印", "官方", "字幕组", "珍藏版",
        "重制版", "国语配音", "中英双字", "双字", "生肉", "熟肉", "mp4", "mkv",
    }
)


@dataclass(slots=True)
class ParseResult:
    """规则阶的解析结果（不依赖数据库与网络，底层全量委托 media_parser）。"""

    cleaned_name: str = ""
    title: str = ""
    alt_title: str = ""
    media_type: str | None = None
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    episode_range: str | None = None
    screen_size: str | None = None
    is_pack: bool = False
    is_variety: bool = False
    is_special: bool = False
    special_tag: str = ""
    episode_fraction: str = ""
    edit_version: str = ""
    edition: str = ""
    is_split: bool = False
    is_extra: bool = False
    title_from: str = "name"
    reason: str = ""
    version_tag: str = ""
    part: str = ""
    date_period: int | None = None
    period_no: int | None = None
    has_explicit_episode: bool = False
    has_explicit_season: bool = False
    season_from_dir: bool = False
    content_variant: str = ""
    episode_group_id: str | None = None

    @property
    def type_label(self) -> str:
        if self.media_type == "tv":
            return "episode"
        if self.media_type == "movie":
            return "movie"
        return ""


@dataclass(slots=True)
class IdentifyResult:
    """三阶识别的最终结果。"""

    media_type: str | None = None
    title: str | None = None
    alt_title: str | None = None
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    episode_range: str | None = None
    tmdb_id: str | None = None
    stage: str = "none"
    confidence: float = 0.0
    needs_confirm: bool = False
    reason: str = ""
    is_pack: bool = False
    is_variety: bool = False
    is_special: bool = False
    special_tag: str = ""
    episode_fraction: str = ""
    edit_version: str = ""
    edition: str = ""
    is_extra: bool = False
    version_tag: str = ""
    content_variant: str = ""
    part: str = ""
    period_no: int | None = None
    date_period: int | None = None
    has_explicit_episode: bool = False
    screen_size: str | None = None
    cleaned_name: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    parse: ParseResult | None = None
    cache_hit: bool = False
    cache_source: str | None = None
    tmdb_score: float = 1.0
    ai_verified_tmdb_score: float = 0.0
    learned_alias_hit: bool = False
    episode_group_id: str | None = None

    @property
    def type_label(self) -> str:
        if self.media_type == "tv":
            return "episode"
        if self.media_type == "movie":
            return "movie"
        return ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "cleaned_name": self.cleaned_name, "title": self.title, "type": self.type_label, "year": self.year,
            "season": self.season, "episode": self.episode, "episode_range": self.episode_range,
            "screen_size": self.screen_size, "media_type": self.media_type, "alt_title": self.alt_title,
            "tmdb_id": self.tmdb_id, "stage": self.stage, "confidence": round(self.confidence, 3),
            "needs_confirm": self.needs_confirm, "is_pack": self.is_pack, "is_variety": self.is_variety,
            "is_special": self.is_special, "special_tag": self.special_tag, "episode_fraction": self.episode_fraction,
            "edit_version": self.edit_version, "edition": self.edition, "is_extra": self.is_extra,
            "version_tag": self.version_tag, "content_variant": self.content_variant, "part": self.part,
            "period_no": self.period_no, "date_period": self.date_period, "has_explicit_episode": self.has_explicit_episode,
            "episode_group_id": self.episode_group_id, "reason": self.reason, "candidates": self.candidates,
            "learned_alias_hit": bool(self.learned_alias_hit),
            "cache": {"hit": bool(self.cache_hit), "source": self.cache_source},
        }


def tokenize(text: str) -> list[str]:
    return [token for token in re.split(r"[\s._\-+]+", text) if token]


def clean_tokens(tokens: list[str]) -> list[str]:
    result: list[str] = []
    for token in tokens:
        piece = token.strip(" -_·．,，、[]【】()（）!！?？'\"")
        low = piece.lower()
        if not piece or low in _TECH_TOKENS or low in _CJK_NOISE_TOKENS or _TECH_TOKEN_RE.match(low):
            continue
        if piece.isascii() and piece.isalpha() and piece.upper() == piece and 2 <= len(piece) <= 6 and not re.search(r"[AEIOU]", piece):
            continue
        result.append(piece)
    return result


_tokenize = tokenize
_clean_tokens = clean_tokens


def clean_title(raw: str) -> str:
    """统一标题清洗入口（委托 media_parser）。"""
    return parse_media_path(str(raw or "")).clean_title


def parse_media_name(
    file_name: str,
    *,
    parent_dir: str = "",
    fallback_title: str = "",
    directory_title: str = "",
) -> ParseResult:
    """规则阶：全量委托 `app.services.media_parser.parse_media_path` 转为向后兼容 ParseResult。"""
    ir = parse_media_path(
        file_name,
        parent_dir=parent_dir,
        fallback_title=fallback_title,
        directory_title=directory_title,
    )
    return ParseResult(
        cleaned_name=ir.cleaned_name or ir.clean_title, title=ir.clean_title, alt_title=ir.alt_title,
        media_type=ir.media_type_hint, year=ir.year, season=ir.season, episode=ir.ep_start,
        episode_range=ir.episode_range, screen_size=ir.quality_tier or None, is_pack=ir.is_pack,
        is_variety=ir.is_variety, is_special=ir.is_special, special_tag=ir.special_tag,
        episode_fraction=ir.episode_fraction, edit_version=ir.edit_version, edition=ir.edition,
        is_split=ir.is_split, is_extra=ir.is_extra, title_from=ir.title_from, reason=ir.reason,
        version_tag=ir.variety_tag, part=ir.part, date_period=ir.variety_date, period_no=ir.period_no,
        has_explicit_episode=ir.has_explicit_episode, has_explicit_season=ir.has_explicit_season,
        season_from_dir=ir.season_from_dir, content_variant=ir.content_variant, episode_group_id=ir.episode_group_id,
    )


def _extract_candidate_titles(candidate: dict[str, Any]) -> list[str]:
    titles: list[str] = []
    for key in ("title", "name", "original_title", "original_name"):
        val = candidate.get(key)
        if val:
            titles.append(str(val))
    alt_raw = candidate.get("alternative_titles")
    if isinstance(alt_raw, list):
        for item in alt_raw:
            if isinstance(item, dict) and item.get("title"):
                titles.append(str(item["title"]))
            elif isinstance(item, str) and item.strip():
                titles.append(item.strip())
    elif isinstance(alt_raw, dict):
        for sub_key in ("titles", "results"):
            sub = alt_raw.get(sub_key)
            if isinstance(sub, list):
                for item in sub:
                    if isinstance(item, dict) and item.get("title"):
                        titles.append(str(item["title"]))
    trans_raw = candidate.get("translations")
    if isinstance(trans_raw, dict):
        for tr in trans_raw.get("translations") or []:
            if not isinstance(tr, dict):
                continue
            tr_data = tr.get("data")
            if isinstance(tr_data, dict):
                for tk in ("title", "name"):
                    tv = str(tr_data.get(tk) or "").strip()
                    if tv:
                        titles.append(tv)
    return titles


def _strip_arc_for_compare(title: str) -> str:
    raw = str(title or "").strip()
    if not raw:
        return ""
    from app.services.media_parser._tech_tags import extract_arc_key

    arc_hit = extract_arc_key(raw)
    if arc_hit and arc_hit in raw:
        base = re.sub(r"[\s._\-:：]+$", "", raw.replace(arc_hit, " ")).strip()
        if len(base) >= 2 and base != raw:
            return base
    return ""


def _score_candidate(candidate: dict[str, Any], *, title: str, alt_title: str, year: int | None, media_type: str | None) -> float:
    """给 TMDB 候选打分：精确标题为主（支持繁简归一与 TMDB alternative_titles），年份与类型做加权。"""
    titles = _extract_candidate_titles(candidate)
    arc_base = _strip_arc_for_compare(title)
    wanted = [t for t in (_normalize_for_compare(title), _normalize_for_compare(alt_title), _normalize_for_compare(arc_base)) if t]
    best = 0.0
    exact_title_hit = False
    for raw in titles:
        if not raw:
            continue
        normalized = _normalize_for_compare(raw)
        if not normalized:
            continue
        for target in wanted:
            if normalized == target:
                best = max(best, 1.0)
                exact_title_hit = True
            elif target and (target in normalized or normalized in target):
                shorter = min(len(normalized), len(target))
                longer = max(len(normalized), len(target))
                ratio = shorter / longer if longer else 0.0
                # 包含关系按长度占比缩放，防止短词/带序号后缀的作品（如 "影片A" 误命中 "影片"）被盲给高分
                extra = (target[len(normalized):] if target.startswith(normalized) else normalized[len(target):] if normalized.startswith(target) else "")
                if extra and len(extra) <= 3 and re.fullmatch(r"[a-z0-9]+", extra):
                    score = min(0.42, 0.30 + 0.20 * ratio)
                elif shorter <= 2 and ratio < 0.85:
                    score = min(0.48, 0.35 + 0.25 * ratio)
                else:
                    score = 0.45 + 0.38 * ratio
                best = max(best, score)
            else:
                best = max(best, SequenceMatcher(None, normalized, target).ratio())

    if media_type and candidate.get("media_type") and candidate["media_type"] != media_type:
        best -= 0.25

    candidate_year = _candidate_year(candidate)
    if year and candidate_year:
        if year == candidate_year:
            best += 0.12
        elif abs(year - candidate_year) <= 1:
            # 标题精确一致时允许 ±1 年发行偏差；标题本身不是精确命中且年份不一致则扣分防误匹配
            best += 0.03 if exact_title_hit else -0.10
        else:
            best -= 0.12 if exact_title_hit else 0.20
    return best


def _candidate_year(candidate: dict[str, Any]) -> int | None:
    raw = candidate.get("year") or candidate.get("release_date") or candidate.get("first_air_date")
    if not raw:
        return None
    match = _RE_YEAR.search(str(raw))
    return int(match.group(1)) if match else None


def _to_candidate_brief(candidate: dict[str, Any]) -> dict[str, Any]:
    """对齐现网 `/media-organize/tmdb/search` 的候选结构（tmdb_id 统一字符串）。"""
    return {
        "media_type": candidate.get("media_type"),
        "tmdb_id": str(candidate.get("id") or candidate.get("tmdb_id") or ""),
        "title": candidate.get("title") or candidate.get("name"),
        "original_title": candidate.get("original_title") or candidate.get("original_name"),
        "year": _candidate_year(candidate),
    }


def _is_exact_title_match(candidate: dict[str, Any], title: str, alt_title: str) -> bool:
    arc_base = _strip_arc_for_compare(title)
    wanted = {t for t in (_normalize_for_compare(title), _normalize_for_compare(alt_title), _normalize_for_compare(arc_base)) if t}
    if not wanted:
        return False
    for raw in _extract_candidate_titles(candidate):
        norm = _normalize_for_compare(raw or "")
        if norm and norm in wanted:
            return True
    return False


def _expand_bilingual_queries(title: str, alt_title: str) -> list[str]:
    """R2-29 + v2.39.11: 拆分双语标题并补入繁转简查询词（如 `進擊的巨人` → `进击的巨人`）供二次检索。"""
    queries: list[str] = []

    def _add(val: str) -> None:
        v = str(val or "").strip()
        if not v or _is_residue_title(v) or is_structural_or_library_dir(v):
            return
        if v not in queries:
            queries.append(v)

    for raw in (title, alt_title):
        text = str(raw or "").strip()
        if not text:
            continue
        _add(text)
        simp = trad_to_simp(text)
        if simp and simp != text:
            _add(simp)
        # 提取括号内别名与括号外主名
        for inner in re.findall(r"[\(（]([^()（）]+)[\)）]", text):
            _add(inner)
        outer = re.sub(r"[\(（][^()（）]*[\)）]", " ", text).strip()
        if outer and outer != text:
            _add(outer)
        # 若中英混排且未分隔，拆出纯中文与纯英文片段
        cjk_part = "".join(re.findall(r"[\u4e00-\u9fff0-9\s]+", outer)).strip()
        latin_part = " ".join(re.findall(r"[A-Za-z][A-Za-z0-9'\-]*", outer)).strip()
        if cjk_part and latin_part:
            _add(cjk_part)
            _add(latin_part)
        # 冒号副标题降级：如 `侏罗纪世界3：统治霸权` → 补查 `侏罗纪世界3` / `统治霸权`；`暗夜博士：莫比亚斯` → `莫比亚斯`
        if ":" in outer or "：" in outer:
            colon_parts = [p.strip() for p in re.split(r"[:：]", outer, maxsplit=1)]
            if len(colon_parts) == 2:
                head_p, tail_p = colon_parts
                if len(head_p) >= 2:
                    _add(head_p)
                    head_simp = trad_to_simp(head_p)
                    if head_simp and head_simp != head_p:
                        _add(head_simp)
                if len(tail_p) >= 2:
                    _add(tail_p)
                    tail_simp = trad_to_simp(tail_p)
                    if tail_simp and tail_simp != tail_p:
                        _add(tail_simp)
        # M-3: 含独立篇章副标题（如 `鬼灭之刃 游郭篇` / `死神 千年血战篇-相克谭`）时补入去篇章主剧名检索词
        from app.services.media_parser._tech_tags import extract_arc_key

        arc_hit = extract_arc_key(outer)
        if arc_hit and arc_hit in outer:
            base_no_arc = re.sub(r"[\s._\-:：]+$", "", outer.replace(arc_hit, " ")).strip()
            if len(base_no_arc) >= 2 and base_no_arc != outer:
                _add(base_no_arc)
                base_simp = trad_to_simp(base_no_arc)
                if base_simp and base_simp != base_no_arc:
                    _add(base_simp)
    return queries


def _search_candidates(
    db: Session,
    *,
    parse: ParseResult,
    media_type_hint: str = "auto",
) -> tuple[str, list[dict[str, Any]]]:
    """TMDB 候选搜索：精确标题 → alt/双语拆分 → 年份±1/去年代 + multi 双通道二次检索（R2-29）。

    返回 `(status, candidates)`，其中 status 为：
    - `"skipped_invalid"`：标题无效/残渣，无可用检索词（R2-59，不与「TMDB 未配置」混用）
    - `"unconfigured"`：TMDB API Key 未配置
    - `"ok"`：已完成 TMDB 检索（candidates 可能为空）
    """
    configured = False
    queries = _expand_bilingual_queries(parse.title, parse.alt_title)
    if not queries:
        return "skipped_invalid", []

    search_type = "auto"
    if media_type_hint in ("movie", "tv"):
        search_type = media_type_hint
    elif parse.media_type in ("movie", "tv"):
        search_type = parse.media_type

    best_pool: dict[str, dict[str, Any]] = {}

    def _run_round(search_queries: list[str], search_types: list[str], year_val: str | None, limit_pool: int = 8) -> bool:
        nonlocal configured
        for query in search_queries:
            for st in search_types:
                try:
                    ok, results, _page, _total_pages, _total = tmdb_search(
                        db, q=query, search_type=st, year=year_val
                    )
                except Exception as exc:
                    logger.warning("TMDB 搜索失败 q=%s type=%s year=%s: %s", query, st, year_val, exc)
                    continue
                if not ok:
                    return False
                configured = True
                for item in results:
                    key = f"{item.get('media_type')}:{item.get('id')}"
                    best_pool.setdefault(key, item)
                if len(best_pool) >= limit_pool:
                    return True
        return True

    primary_types = [search_type] if search_type != "auto" else ["multi", "movie", "tv"]
    if not _run_round(queries, primary_types, str(parse.year) if parse.year else None, limit_pool=6):
        return "unconfigured", []

    # R2-29 二次检索：当首轮无结果或最高分不足 0.75 时，放宽年份（±1 / 无年份）并补查 multi 双通道
    top_score = max(
        (
            _score_candidate(item, title=parse.title, alt_title=parse.alt_title, year=parse.year, media_type=parse.media_type)
            for item in best_pool.values()
        ),
        default=0.0,
    )
    if not best_pool or top_score < 0.75:
        fallback_types = list(dict.fromkeys([*primary_types, "multi"]))
        year_candidates: list[str | None] = [None]
        if parse.year:
            year_candidates = [str(parse.year - 1), str(parse.year + 1), None]
        for y_val in year_candidates:
            if not _run_round(queries, fallback_types, y_val, limit_pool=12):
                break
            cur_top = max(
                (
                    _score_candidate(item, title=parse.title, alt_title=parse.alt_title, year=parse.year, media_type=parse.media_type)
                    for item in best_pool.values()
                ),
                default=0.0,
            )
            if cur_top >= 0.85:
                break

    return ("ok" if configured else "unconfigured"), list(best_pool.values())


def _fetch_details_with_status(
    db: Session, *, media_type: str, tmdb_id: int
) -> tuple[bool, dict[str, Any] | None, bool]:
    """返回 `(configured, details, had_error)`，区分 TMDB 未配置、上游异常/刷新忙与明确 404 不存在。"""
    try:
        configured, details, _uw, _ew, row = get_tmdb_detail_cached(
            db, media_type=media_type, tmdb_id=tmdb_id  # type: ignore[arg-type]
        )
    except Exception as exc:
        logger.warning("TMDB 详情失败 %s:%s -> %s", media_type, tmdb_id, exc)
        return True, None, True
    status, err_msg, _exc = classify_tmdb_detail_result(bool(configured), details, row)
    if status == "unconfigured":
        return False, None, False
    if status == "ok":
        return True, (details if isinstance(details, dict) and details else None), False
    if status in ("upstream_error", "busy"):
        logger.warning("TMDB 详情异常/忙 %s:%s status=%s err=%s", media_type, tmdb_id, status, err_msg)
        return True, None, True
    return True, None, False


def _fetch_details(db: Session, *, media_type: str, tmdb_id: int) -> dict[str, Any] | None:
    _configured, details, _had_error = _fetch_details_with_status(db, media_type=media_type, tmdb_id=tmdb_id)
    return details


def _parse_positive_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw in (None, "", "null", "None"):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    text = str(raw).strip()
    if not text or not (text.isascii() and text.isdigit()):
        return None
    val = int(text)
    return val if val > 0 else None


def _fetch_details_with_aliases(db: Session, *, media_type: str, tmdb_id: int) -> dict[str, Any] | None:
    """获取含 alternative_titles / translations 的轻量 TMDB 详情（首次 404/空直接返回，绝不发二次 force_refresh 或放大全季请求）。"""
    if get_tmdb_detail_cached is _DEFAULT_GET_TMDB_DETAIL_CACHED:
        try:
            return fetch_tmdb_detail_lightweight(db, media_type=media_type, tmdb_id=int(tmdb_id))  # type: ignore[arg-type]
        except Exception as exc:
            logger.debug("TMDB 轻量别名详情获取跳过 %s:%s -> %s", media_type, tmdb_id, exc)
            return None
    details = _fetch_details(db, media_type=media_type, tmdb_id=tmdb_id)
    if details is None:
        return None
    return details if isinstance(details, dict) else None


def _details_to_classify(details: dict[str, Any] | None) -> dict[str, Any]:
    if not details:
        return {}
    return {
        "genre_ids": [g.get("id") for g in details.get("genres") or [] if isinstance(g, dict)],
        "original_language": details.get("original_language"),
        "origin_country": details.get("origin_country"),
    }


def _clean_special_subtitle_for_match(file_name: str, show_title: str = "") -> str:
    """剥离片名、扩展名、画质/编码噪声与日期，仅保留特别篇子标题用于与 TMDB Season 0 比对。"""
    stem = os.path.splitext(str(file_name or "").strip())[0]
    if not stem:
        return ""
    s = stem
    if show_title:
        st_clean = str(show_title).strip()
        if st_clean and len(st_clean) >= 2:
            s = re.sub(re.escape(st_clean), " ", s, flags=re.I)
    # 剥离常见日期、SxxExx、分辨率、编码、帧率、音轨、压制组标签
    s = re.sub(r"(?:19|20)\d{2}[.\-_年]?\d{1,2}[.\-_月]?\d{1,2}日?", " ", s)
    s = re.sub(r"\bS\d{1,2}E\d{1,4}\b", " ", s, flags=re.I)
    s = re.sub(
        r"\b(?:2160p|1080p|720p|480p|4K|8K|HDR\d*|DV|DoVi|HLG|60fps|120fps|WEB-?DL|WEBRip|BluRay|BDRip|REMUX|H\.?26[45]|x26[45]|HEVC|AVC|AAC|AC3|DTS|FLAC|Atmos|10bit|8bit|HQ|EDR)\b",
        " ",
        s,
        flags=re.I,
    )
    # 剥离仅表达「特别篇/OVA/SP」本身的通用词，保留真实副标题（若剥空则退回保留关键词）
    s_norm = re.sub(r"[\s._\-\[\]()（）【】「」『』:：/\\]+", "", s).strip().lower()
    return s_norm


def match_tmdb_special_episode(
    seasons_full: list[dict[str, Any]] | None,
    *,
    file_name: str,
    show_title: str = "",
    air_date: Any = None,
    short_mmdd: tuple[int, int] | None = None,
    explicit_sp_ep: int | None = None,
) -> dict[str, Any] | None:
    """v2.41.4 Item 2: 三级反查 TMDB Season 0（特别篇官方剧集表）。

    1) 首播日期精确匹配（air_date 或唯一 short_mmdd）；
    2) 子标题高相似度匹配（SequenceMatcher >= 0.72，防短词误配成 S00E131）；
    3) 未收录时返回安全避冲突集号（避开 TMDB Season 0 已有集号，防撞号）。
    """
    if not isinstance(seasons_full, list) or not seasons_full:
        return None
    s0 = None
    for sec in seasons_full:
        if isinstance(sec, dict):
            raw_sn = sec.get("season_number")
            if raw_sn is not None and not isinstance(raw_sn, bool) and str(raw_sn).strip().lstrip("-").isdigit():
                if int(raw_sn) == 0:
                    s0 = sec
                    break
    if not isinstance(s0, dict):
        return None
    episodes = [ep for ep in (s0.get("episodes") or []) if isinstance(ep, dict)]
    if not episodes:
        return None

    existing_ep_nums: set[int] = set()
    for ep in episodes:
        raw_en = ep.get("episode_number")
        if raw_en is not None and not isinstance(raw_en, bool) and str(raw_en).strip().isdigit():
            en = int(raw_en)
            if en > 0:
                existing_ep_nums.add(en)

    # 1) 首播日期精确匹配
    if air_date is not None:
        air_str = air_date.strftime("%Y-%m-%d") if hasattr(air_date, "strftime") else str(air_date).strip()
        date_hits = [ep for ep in episodes if str(ep.get("air_date") or "").strip() == air_str]
        if len(date_hits) == 1:
            return {
                "season": 0,
                "episode": int(date_hits[0]["episode_number"]),
                "name": str(date_hits[0].get("name") or ""),
                "match_source": "tmdb_s00_air_date",
            }
        if len(date_hits) > 1:
            # 同日多集（如先导片上/下）：先在同日候选中做标题优选
            episodes_for_title = date_hits
        else:
            episodes_for_title = episodes
    elif short_mmdd is not None:
        mm, dd = short_mmdd
        suffix = f"-{mm:02d}-{dd:02d}"
        mmdd_hits = [ep for ep in episodes if str(ep.get("air_date") or "").strip().endswith(suffix)]
        if len(mmdd_hits) == 1:
            return {
                "season": 0,
                "episode": int(mmdd_hits[0]["episode_number"]),
                "name": str(mmdd_hits[0].get("name") or ""),
                "match_source": "tmdb_s00_air_date",
            }
        episodes_for_title = mmdd_hits if len(mmdd_hits) > 1 else episodes
    else:
        episodes_for_title = episodes

    # 2) 子标题高相似度匹配（>= 0.72）
    cand_sub = _clean_special_subtitle_for_match(file_name, show_title=show_title)
    if cand_sub and len(cand_sub) >= 2:
        from difflib import SequenceMatcher

        scored: list[tuple[float, dict[str, Any]]] = []
        for ep in episodes_for_title:
            ep_name_raw = str(ep.get("name") or "").strip()
            ep_norm = re.sub(r"[\s._\-\[\]()（）【】「」『』:：/\\]+", "", ep_name_raw).strip().lower()
            if not ep_norm:
                continue
            ratio = SequenceMatcher(None, cand_sub, ep_norm).ratio()
            # 包含加权：仅当较短串 >= 4 字符且占较长串 >= 60% 时给高分，避免短词误配
            shorter, longer = (cand_sub, ep_norm) if len(cand_sub) <= len(ep_norm) else (ep_norm, cand_sub)
            if len(shorter) >= 4 and shorter in longer and (len(shorter) / max(len(longer), 1)) >= 0.60:
                ratio = max(ratio, 0.85)
            scored.append((ratio, ep))
        scored.sort(key=lambda x: x[0], reverse=True)
        if scored and scored[0][0] >= 0.72:
            best_score, best_ep = scored[0]
            second_score = scored[1][0] if len(scored) > 1 else 0.0
            if best_score >= 0.85 or (best_score - second_score) >= 0.08:
                return {
                    "season": 0,
                    "episode": int(best_ep["episode_number"]),
                    "name": str(best_ep.get("name") or ""),
                    "match_source": f"tmdb_s00_title({best_score:.2f})",
                }

    # 3) TMDB Season 0 未收录该特别篇：若文件名没有显式指定 SPxx 集号，返回安全顺延集号（避开 TMDB 已有集号防撞号）
    if explicit_sp_ep is None and existing_ep_nums:
        safe_next = max(existing_ep_nums) + 1
        return {
            "season": 0,
            "episode": safe_next,
            "name": "",
            "match_source": "tmdb_s00_safe_fallback",
        }
    return None


_TMDB_SF_UNSET = object()


class _TmdbLookupInFlight:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = _TMDB_SF_UNSET
        self.error: BaseException | None = None


class _TmdbLookupSingleFlight:
    """进程内同作品 TMDB 检索 SingleFlight，避免多工作线程对同一作品并发重复发 TMDB HTTP 请求。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[tuple[Any, ...], _TmdbLookupInFlight] = {}

    def do(self, key: tuple[Any, ...], fn: Callable[[], dict[str, Any]], *, wait_timeout: float = 30.0) -> dict[str, Any]:
        with self._lock:
            existing = self._inflight.get(key)
            if existing is None:
                call = _TmdbLookupInFlight()
                self._inflight[key] = call
                is_leader = True
            else:
                call = existing
                is_leader = False

        if not is_leader:
            if call.event.wait(timeout=max(0.1, float(wait_timeout))):
                if call.error is not None:
                    raise call.error
                if call.result is not _TMDB_SF_UNSET:
                    return dict(call.result)
            return fn()

        try:
            res = fn()
            call.result = res
            return dict(res)
        except BaseException as exc:
            call.error = exc
            raise
        finally:
            with self._lock:
                if self._inflight.get(key) is call:
                    self._inflight.pop(key, None)
            call.event.set()


_TMDB_SINGLE_FLIGHT = _TmdbLookupSingleFlight()


def _is_hard_year_mismatch_for_cache(
    parse: ParseResult,
    *,
    media_type: str | None,
    result_year: int | None,
    details: dict[str, Any] | None,
) -> bool:
    """GAP-03: 校验文件名硬年份与 TMDB 结果年份是否严重失配（>1 年）；允许剧集多季续作命中对应季首播年。"""
    if parse.year is None or result_year is None:
        return False
    if abs(int(parse.year) - int(result_year)) <= 1:
        return False
    if str(media_type or "").lower() == "tv" and isinstance(details, dict):
        seasons = details.get("seasons_full") or details.get("seasons") or []
        if isinstance(seasons, list):
            for s_row in seasons:
                if not isinstance(s_row, dict):
                    continue
                if parse.season is not None:
                    raw_sn = s_row.get("season_number")
                    if raw_sn is None:
                        continue
                    try:
                        if int(raw_sn) != int(parse.season):
                            continue
                    except (TypeError, ValueError) as exc:
                        logger.debug("identify_cache season_number parse skipped raw=%r err=%s", raw_sn, exc)
                        continue
                air_raw = str(s_row.get("air_date") or "").strip()
                m_y = _RE_YEAR.search(air_raw)
                if m_y and abs(int(parse.year) - int(m_y.group(1))) <= 1:
                    return False
    return True


def _enrich_low_score_aliases(
    db: Session,
    scored: list[tuple[float, dict[str, Any]]],
    *,
    parse: ParseResult,
    media_type_hint: str,
) -> tuple[list[tuple[float, dict[str, Any]]], dict[tuple[str, int], dict[str, Any]]]:
    prefetched_details: dict[tuple[str, int], dict[str, Any]] = {}
    if not scored or scored[0][0] >= 0.75:
        return scored, prefetched_details
    alias_targets: list[int] = []
    if parse.year is not None:
        for idx_s, (_sc, cand_item) in enumerate(scored):
            cy = _candidate_year(cand_item)
            if cy is not None and abs(cy - parse.year) <= 1:
                alias_targets.append(idx_s)
                if len(alias_targets) >= 2:
                    break
    if not alias_targets and len(scored) <= 3:
        alias_targets = list(range(min(2, len(scored))))
    if not alias_targets:
        return scored, prefetched_details

    updated_scored = list(scored)
    any_enriched = False
    for idx_s in alias_targets:
        _sc, cand_item = updated_scored[idx_s]
        cid_raw = cand_item.get("id")
        cmt = str(
            cand_item.get("media_type")
            or parse.media_type
            or (media_type_hint if media_type_hint in ("movie", "tv") else "")
        )
        if not cid_raw or cmt not in ("movie", "tv"):
            continue
        try:
            cid_int = int(cid_raw)
        except (TypeError, ValueError) as exc:
            logger.debug("TMDB 别名核验跳过非法候选 ID cid=%r err=%s", cid_raw, exc)
            continue
        det = _fetch_details_with_aliases(db, media_type=cmt, tmdb_id=cid_int)
        if not isinstance(det, dict):
            continue
        prefetched_details[(cmt, cid_int)] = det
        enriched = dict(cand_item)
        if det.get("alternative_titles") is not None:
            enriched["alternative_titles"] = det.get("alternative_titles")
        if det.get("translations") is not None:
            enriched["translations"] = det.get("translations")
        new_sc = _score_candidate(
            enriched,
            title=parse.title,
            alt_title=parse.alt_title,
            year=parse.year,
            media_type=parse.media_type,
        )
        if new_sc > _sc:
            updated_scored[idx_s] = (new_sc, enriched)
            any_enriched = True
    if any_enriched:
        updated_scored.sort(key=lambda pair: pair[0], reverse=True)
        return updated_scored, prefetched_details
    return scored, prefetched_details


def _execute_tmdb_lookup_core(
    db: Session,
    *,
    parse: ParseResult,
    media_type_hint: str,
    cache_key: str,
    cache_season: int | None,
    fallback_title: str | None,
    fallback_year: int | None,
    base_confidence: float,
    caller_needs_confirm: bool,
    dir_episode_count: int | None = None,
) -> dict[str, Any]:
    status, candidates = _search_candidates(db, parse=parse, media_type_hint=media_type_hint)
    if status == "skipped_invalid":
        raw_hint = (parse.title or parse.alt_title or "").strip()
        msg = f"标题无效（残留 `{raw_hint}`），已跳过 TMDB 检索" if raw_hint else "标题无效，已跳过 TMDB 检索"
        return {"matched": False, "needs_confirm": True, "candidates": None, "reason_note": msg}
    if status == "unconfigured" or not candidates:
        msg = "TMDB 未配置" if status == "unconfigured" else "TMDB 无候选"
        return {"matched": False, "needs_confirm": False, "candidates": None, "reason_note": msg}

    scored = [
        (_score_candidate(item, title=parse.title, alt_title=parse.alt_title, year=parse.year, media_type=parse.media_type), item)
        for item in candidates
    ]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    scored, prefetched_details = _enrich_low_score_aliases(db, scored, parse=parse, media_type_hint=media_type_hint)
    from app.services.monitor_organize.dir_consensus import apply_episode_structure_tiebreak
    scored = apply_episode_structure_tiebreak(scored, dir_episode_count=dir_episode_count)
    brief_candidates = [_to_candidate_brief(item) for _score, item in scored[:8]]
    best_score, best = scored[0]
    best_year = _candidate_year(best)
    exact_hit = _is_exact_title_match(best, parse.title, parse.alt_title)

    if best_score < 0.55:
        return {"matched": False, "needs_confirm": True, "candidates": brief_candidates, "reason_note": f"TMDB 候选置信度不足({best_score:.2f})"}
    if best_score < 0.75:
        year_exact = parse.year is not None and best_year is not None and parse.year == best_year
        if not year_exact:
            return {
                "matched": False,
                "needs_confirm": True,
                "candidates": brief_candidates,
                "reason_note": f"TMDB 候选分值偏低({best_score:.2f})且年份未精确匹配，需人工确认",
            }

    no_year_ambiguous = False
    if parse.year is None:
        if not exact_hit:
            no_year_ambiguous = True
        elif len(scored) >= 2 and scored[1][0] >= 0.75 and (best_score - scored[1][0]) < 0.15:
            no_year_ambiguous = True
    if no_year_ambiguous and not exact_hit:
        return {
            "matched": False,
            "needs_confirm": True,
            "candidates": brief_candidates,
            "reason_note": f"无年份且 TMDB 非精确命中({best.get('title') or best.get('name')} {best_score:.2f})，需人工确认",
        }

    media_type = str(best.get("media_type") or parse.media_type or "movie")
    tmdb_id = str(best.get("id") or "")
    if not tmdb_id:
        return {"matched": False, "needs_confirm": False, "candidates": brief_candidates, "reason_note": ""}

    details = prefetched_details.get((media_type, int(tmdb_id))) or _fetch_details(
        db, media_type=media_type, tmdb_id=int(tmdb_id)
    )
    title = None
    year = best_year
    if details:
        title = details.get("title") or details.get("name")
        raw_date = details.get("release_date") or details.get("first_air_date") or ""
        match = _RE_YEAR.search(str(raw_date))
        if match:
            year = int(match.group(1))

    eff_title = title or fallback_title or parse.title
    eff_year = year or fallback_year
    eff_conf = max(base_confidence, min(0.98, 0.6 + best_score * 0.35))
    eff_details = _details_to_classify(details)
    eff_needs_confirm = True if no_year_ambiguous else (False if parse.media_type is None else caller_needs_confirm)
    reason_note = (
        f"无年份存在多个 TMDB 候选，默认匹配 {best.get('title') or best.get('name')} ({tmdb_id})，需人工确认"
        if no_year_ambiguous
        else f"TMDB 命中 {best.get('title') or best.get('name')} ({tmdb_id}) 分数{best_score:.2f}"
    )

    # F-046 + GAP-03: 仅在 stage=='tmdb'、无需确认、非无年份歧义且无硬年份严重失配时才写入 90 天持久缓存
    hard_year_mismatch = _is_hard_year_mismatch_for_cache(
        parse,
        media_type=media_type,
        result_year=eff_year,
        details=details,
    )
    if (
        cache_key
        and tmdb_id
        and not eff_needs_confirm
        and not no_year_ambiguous
        and not hard_year_mismatch
    ):
        identify_cache.save_identify_cache(
            db,
            cache_key=cache_key,
            media_type=media_type,
            title=str(eff_title or ""),
            year=eff_year,
            tmdb_id=tmdb_id,
            season=cache_season,
            stage="tmdb",
            confidence=eff_conf,
            payload={
                "details": eff_details,
                "candidates": brief_candidates,
                "no_year_ambiguous": no_year_ambiguous,
            },
        )

    return {
        "matched": True, "media_type": media_type, "tmdb_id": tmdb_id, "title": eff_title,
        "year": eff_year, "confidence": eff_conf, "tmdb_score": float(best_score),
        "details": eff_details, "candidates": brief_candidates,
        "no_year_ambiguous": no_year_ambiguous, "reason_note": reason_note,
    }


def _apply_tmdb_stage(
    db: Session,
    result: IdentifyResult,
    parse: ParseResult,
    *,
    media_type_hint: str,
    dir_episode_count: int | None = None,
) -> None:
    cache_title = (parse.title or result.title or "").strip()
    cache_media_type = (
        media_type_hint
        if media_type_hint in ("movie", "tv")
        else (result.media_type or parse.media_type or "")
    )
    cache_year = parse.year if parse.year is not None else result.year
    cache_season = result.season if cache_media_type == "tv" else None
    cache_key = ""
    if cache_title and not _is_residue_title(cache_title) and not is_structural_or_library_dir(cache_title):
        cache_key = identify_cache.build_identify_cache_key(
            title=cache_title,
            media_type=cache_media_type,
            year=cache_year,
            season=cache_season,
        )
        cached = identify_cache.lookup_identify_cache(db, cache_key=cache_key)
        if cached is not None:
            payload = cached.payload
            no_year_ambiguous = bool(payload.get("no_year_ambiguous"))
            cached_details = payload.get("details")
            cached_candidates = payload.get("candidates")
            result.media_type = (cached.media_type or result.media_type)  # type: ignore[assignment]
            result.tmdb_id = cached.tmdb_id
            result.title = cached.title or result.title or parse.title
            result.year = cached.year if cached.year is not None else result.year
            result.stage = "tmdb"
            result.confidence = max(result.confidence, float(cached.confidence or 0.0))
            result.cache_hit = True
            result.cache_source = cached.source
            if isinstance(cached_details, dict):
                result.details = cached_details
            if isinstance(cached_candidates, list):
                result.candidates = cached_candidates
            if no_year_ambiguous:
                result.needs_confirm = True
                result.reason = (result.reason + "；" if result.reason else "") + (
                    f"identify_cache 命中({cached.source}) {result.title} ({cached.tmdb_id})，无年份多候选需人工确认"
                )
            else:
                if parse.media_type is None:
                    result.needs_confirm = False
                result.reason = (result.reason + "；" if result.reason else "") + (
                    f"identify_cache 命中({cached.source}) {result.title} ({cached.tmdb_id})"
                )
            return

    engine_id = identify_cache._resolve_engine_id(db)
    sf_work = cache_key or f"raw:{cache_title.lower()}|{cache_media_type}|{cache_year}|{cache_season}|{media_type_hint}"
    sf_key = (engine_id, sf_work)
    outcome = _TMDB_SINGLE_FLIGHT.do(
        sf_key,
        lambda: _execute_tmdb_lookup_core(
            db,
            parse=parse,
            media_type_hint=media_type_hint,
            cache_key=cache_key,
            cache_season=cache_season,
            fallback_title=result.title,
            fallback_year=result.year,
            base_confidence=result.confidence,
            caller_needs_confirm=bool(result.needs_confirm),
            dir_episode_count=dir_episode_count,
        ),
    )

    if outcome.get("candidates") is not None:
        result.candidates = outcome["candidates"]
    reason_note = str(outcome.get("reason_note") or "")
    if not outcome.get("matched"):
        if outcome.get("needs_confirm"):
            result.needs_confirm = True
        if reason_note:
            result.reason = (result.reason + "；" if result.reason else "") + reason_note
        return

    result.media_type = outcome["media_type"]  # type: ignore[assignment]
    result.tmdb_id = outcome["tmdb_id"]
    result.title = outcome.get("title") or result.title or parse.title
    result.year = outcome.get("year") or result.year
    result.stage = "tmdb"
    result.confidence = max(result.confidence, float(outcome.get("confidence") or 0.0))
    result.tmdb_score = float(outcome.get("tmdb_score", 1.0) or 0.0)
    result.details = outcome.get("details") or {}
    if outcome.get("no_year_ambiguous"):
        result.needs_confirm = True
    elif parse.media_type is None:
        result.needs_confirm = False
    if reason_note:
        result.reason = (result.reason + "；" if result.reason else "") + reason_note


def _apply_locked_tmdb_id(
    db: Session | None,
    result: IdentifyResult,
    *,
    tmdb_id: int,
    media_type_hint: str | None = None,
    forced_season: int | None = None,
    reason_label: str = "",
) -> bool:
    """防线 1 / 2：命中显式 `{tmdb-ID}` 或自定义识别词直绑时，直接拉取 TMDB 详情强锁定，跳过模糊搜索与 AI。"""
    if tmdb_id <= 0:
        return False
    prefer_mt = (
        media_type_hint
        if media_type_hint in ("tv", "movie")
        else (result.media_type if result.media_type in ("tv", "movie") else ("tv" if (result.season is not None or result.episode is not None or result.is_variety or forced_season is not None) else "movie"))
    )
    order = [prefer_mt, "movie" if prefer_mt == "tv" else "tv"]
    details: dict[str, Any] | None = None
    chosen_mt = prefer_mt
    any_configured = False
    had_error = False
    if db is not None:
        for mt in order:
            configured, fetched, err = _fetch_details_with_status(db, media_type=mt, tmdb_id=int(tmdb_id))
            if configured:
                any_configured = True
            if err:
                had_error = True
            if isinstance(fetched, dict) and fetched:
                details = fetched
                chosen_mt = mt
                break
        # v2.58.1: 当 TMDB 已配置且 movie/tv 均明确返回 404（非网络异常）时，说明目录/NFO 携带的
        # TMDB ID 已被删除或失效，放弃硬锁并回退到常规片名+年份检索，避免卡死 404 失败。
        if details is None and any_configured and not had_error:
            stale_note = f"{reason_label or f'TMDB:{int(tmdb_id)}'} 在 TMDB 无效或已删除，已回退按片名重搜"
            result.reason = "；".join(filter(None, (result.reason, stale_note)))
            return False

    result.tmdb_id = str(int(tmdb_id))
    result.media_type = chosen_mt
    if details:
        detail_title = str(details.get("name") or details.get("title") or "").strip()
        if detail_title:
            result.title = detail_title
        date_str = str(details.get("first_air_date") or details.get("release_date") or "").strip()
        if len(date_str) >= 4 and date_str[:4].isdigit():
            result.year = int(date_str[:4])
        result.details = _details_to_classify(details)
    if chosen_mt == "tv" and forced_season is not None:
        result.season = int(forced_season)
    elif chosen_mt == "tv" and result.season is None and result.episode is not None:
        result.season = 1
    result.stage = "tmdb"
    result.confidence = 0.99
    if reason_label:
        result.reason = "；".join(filter(None, (result.reason, reason_label)))
    return True


def prepare_ai_stage_inputs(
    result: IdentifyResult,
    *,
    parent_dir: str,
) -> tuple[str, str, list[dict[str, Any]]]:
    """纯内存构造 AI 兜底请求上下文（零 DB 依赖），返回 `(homophone_hint, ai_parent, ai_candidates)`。"""
    homophone_hint = extract_homophone_dir_hint(parent_dir, skip_names=_LIBRARY_DIR_NAMES)
    ai_parent = f"{parent_dir}（去符号合并为完整谐音词：{homophone_hint}）" if homophone_hint else parent_dir
    # 防噪声误导：当目录触发谐音合并提示且 TMDB 阶未命中时，不喂入无关低分候选（如「油期」误搜出「同期酱」），
    # 让 AI 专心按完整中文读音反推真实片名，再由程序拿反推正名去 TMDB 二次精确核验
    ai_candidates = [] if (homophone_hint and result.stage != "tmdb") else result.candidates
    return homophone_hint, ai_parent, ai_candidates


def apply_ai_result_with_tmdb(
    db: Session | None,
    result: IdentifyResult,
    *,
    ai_result: dict[str, Any] | None,
    config: ai_provider.AIConfig,
    homophone_hint: str = "",
    input_candidates: list[dict[str, Any]] | None = None,
) -> None:
    """将 AI 返回结果与 TMDB 二次检索/别名核验合并写入 `IdentifyResult`（供 `_apply_ai_stage` 与 `ai_assist` 共享）。"""
    if not ai_result:
        result.reason = (result.reason + "；" if result.reason else "") + "AI 未给出可信结果"
        return

    media_type = ai_result.get("media_type") or result.media_type
    raw_ai_tid = _parse_positive_int(ai_result.get("tmdb_id"))
    ai_title = str(ai_result.get("title") or "").strip()
    ai_year = _parse_positive_int(ai_result.get("year"))
    details: dict[str, Any] | None = None

    # 防 AI 幻觉护栏：AI 直接输出的 tmdb_id 必须命中输入候选白名单，否则一律丢弃并强制走片名 TMDB 二次核验
    cand_pool = input_candidates if input_candidates is not None else result.candidates
    allowed_cand_ids: set[int] = set()
    for c in cand_pool or ():
        if not isinstance(c, dict):
            continue
        cid_ok = _parse_positive_int(c.get("id") if c.get("id") is not None else c.get("tmdb_id"))
        if cid_ok is not None:
            allowed_cand_ids.add(cid_ok)

    tmdb_id: int | None = None
    ai_verified_score = 0.0
    cand_by_id: dict[int, dict[str, Any]] = {}
    for c in cand_pool or ():
        if isinstance(c, dict):
            cid_ok2 = _parse_positive_int(c.get("id") if c.get("id") is not None else c.get("tmdb_id"))
            if cid_ok2 is not None:
                cand_by_id[cid_ok2] = c
    if raw_ai_tid is not None:
        if raw_ai_tid in allowed_cand_ids:
            tmdb_id = raw_ai_tid
            if raw_ai_tid in cand_by_id:
                ai_verified_score = _score_candidate(cand_by_id[raw_ai_tid], title=ai_title or (result.title or ""), alt_title="", year=ai_year or result.year, media_type=media_type)
        else:
            logger.info("AI 直出 tmdb_id=%s 不在候选白名单内（size=%d），回落片名 TMDB 二次核验", raw_ai_tid, len(allowed_cand_ids))

    # Item 5.2 + Item 7.3 + v2.58.2 防 AI 幻觉护栏：AI 反推出片名或双语检索词但未给合法候选 tmdb_id 时，
    # 由程序拿 title + search_queries 去 TMDB 二次交叉核验（含异语别名核验），严禁 AI 凭空编造 tmdb_id
    ai_queries: list[str] = []
    for q_cand in [ai_title, *(ai_result.get("search_queries") or [])]:
        q_clean = str(q_cand or "").strip()
        if q_clean and q_clean not in ai_queries:
            ai_queries.append(q_clean)

    if not tmdb_id and ai_queries and db is not None:
        try:
            search_mt = media_type if media_type in ("movie", "tv") else "multi"
            all_ai_cands: list[dict[str, Any]] = []
            seen_ai_keys: set[tuple[str, str]] = set()
            for q_text in ai_queries[:3]:
                for q_year in ([str(ai_year), None] if ai_year else [None]):
                    ok_s, cands, _, _, _ = tmdb_search(db, q=q_text, search_type=search_mt, year=q_year)
                    if ok_s and cands:
                        for c in cands:
                            if not isinstance(c, dict):
                                continue
                            ck = (str(c.get("media_type") or search_mt), str(c.get("id") or ""))
                            if ck not in seen_ai_keys:
                                seen_ai_keys.add(ck)
                                all_ai_cands.append(c)
                        break
            if all_ai_cands:
                alt_ai_title = ai_queries[1] if len(ai_queries) >= 2 else ""
                scored_ai = [
                    (_score_candidate(c, title=ai_queries[0], alt_title=alt_ai_title, year=ai_year, media_type=media_type), c)
                    for c in all_ai_cands
                ]
                scored_ai.sort(key=lambda pair: pair[0], reverse=True)
                prefetched_ai_det: dict[tuple[str, int], dict[str, Any]] = {}
                # 异语候选（如 AI 给出中文正名「电锯人」而 TMDB 主标题为日文「チェンソーマン」且排在第 2/3 位）
                # 对前 3 名低分候选补充轻量别名表核验后重排，避免总集篇/同名异片挤占首位导致漏检
                if scored_ai[0][0] < 0.72:
                    updated_ai = list(scored_ai)
                    any_ai_enriched = False
                    for idx_s in range(min(3, len(updated_ai))):
                        cand_sc, cand_c = updated_ai[idx_s]
                        cid_int = _parse_positive_int(cand_c.get("id"))
                        cand_mt = str(cand_c.get("media_type") or media_type or "")
                        if cid_int is None or cand_mt not in ("movie", "tv"):
                            continue
                        det_alias = _fetch_details_with_aliases(db, media_type=cand_mt, tmdb_id=cid_int)
                        if not isinstance(det_alias, dict):
                            continue
                        prefetched_ai_det[(cand_mt, cid_int)] = det_alias
                        enriched = dict(cand_c)
                        if det_alias.get("alternative_titles") is not None:
                            enriched["alternative_titles"] = det_alias.get("alternative_titles")
                        if det_alias.get("translations") is not None:
                            enriched["translations"] = det_alias.get("translations")
                        new_sc = _score_candidate(
                            enriched,
                            title=ai_queries[0],
                            alt_title=alt_ai_title,
                            year=ai_year,
                            media_type=media_type,
                        )
                        if new_sc > cand_sc:
                            updated_ai[idx_s] = (new_sc, enriched)
                            any_ai_enriched = True
                    if any_ai_enriched:
                        updated_ai.sort(key=lambda pair: pair[0], reverse=True)
                        scored_ai = updated_ai
                result.candidates = [_to_candidate_brief(c) for _sc, c in scored_ai[:8]]
                top_score, best_c = scored_ai[0]
                best_y = _candidate_year(best_c)
                year_exact = bool(ai_year and best_y and int(ai_year) == int(best_y))
                # 仅在达阈值采纳候选后才写 tmdb_id 与 details，严禁被拒低分候选污染 result.title / result.details
                if top_score >= 0.72 or (top_score >= 0.65 and year_exact):
                    accepted_tid = _parse_positive_int(best_c.get("id"))
                    if accepted_tid is not None:
                        tmdb_id, ai_verified_score = accepted_tid, float(top_score)
                        media_type = str(best_c.get("media_type") or media_type or "tv")
                        if media_type in ("movie", "tv"):
                            details = prefetched_ai_det.get((media_type, accepted_tid))
        except Exception as exc:
            logger.debug("AI 反推片名 TMDB 二次核验跳过 title=%r err=%s", ai_title, exc)

    if tmdb_id is not None and media_type in ("movie", "tv") and details is None and db is not None:
        details = _fetch_details(db, media_type=media_type, tmdb_id=int(tmdb_id))
    if tmdb_id is not None and details is not None and ai_verified_score < 0.78:
        ai_verified_score = max(ai_verified_score, _score_candidate(details, title=ai_title or (result.title or ""), alt_title="", year=ai_year or result.year, media_type=media_type))
    result.ai_verified_tmdb_score = float(ai_verified_score) if tmdb_id is not None else 0.0

    result.media_type = media_type
    result.tmdb_id = str(tmdb_id) if tmdb_id is not None else result.tmdb_id
    result.title = (details.get("title") or details.get("name") if details else None) or ai_title or result.title
    result.year = ai_year or result.year
    if media_type == "tv":
        result.season = ai_result.get("season") if ai_result.get("season") is not None else result.season
        if ai_result.get("episode") is not None:
            result.episode = ai_result.get("episode")
            result.has_explicit_episode = True
    if ai_result.get("is_pack"):
        # 整季合集：集号必须留空，交给人工确认（现网就是因为硬套 S01E01 出错的）
        result.is_pack = True
        result.episode = None
    if ai_result.get("is_variety"):
        result.is_variety = True
    result.stage = "ai"
    try:
        conf_val = float(ai_result.get("confidence") or result.confidence)
    except (TypeError, ValueError):
        conf_val = float(result.confidence or 0.0)
    if not (conf_val == conf_val and abs(conf_val) != float("inf")):
        conf_val = 0.0
    result.confidence = conf_val
    # 严守防幻觉护栏：若 AI 输出经 TMDB 核验仍无匹配 tmdb_id 且未达高置信，必须停在待确认
    result.needs_confirm = (result.confidence < config.min_confidence) or (not result.tmdb_id and bool(homophone_hint))
    if details:
        result.details = _details_to_classify(details)
    raw_ai_reason = ai_result.get("reason")
    ai_reason_txt = raw_ai_reason.strip() if isinstance(raw_ai_reason, str) else (str(raw_ai_reason).strip() if raw_ai_reason else "")
    result.reason = (result.reason + "；" if result.reason else "") + f"AI 命中 {result.title or ai_title} 置信度{result.confidence:.2f} {ai_reason_txt}".strip()


def _apply_ai_stage(
    db: Session,
    result: IdentifyResult,
    parse: ParseResult,
    *,
    file_name: str,
    parent_dir: str,
    sibling_names: list[str] | None = None,
) -> None:
    config = ai_provider.load_ai_config(db)
    if not config.available:
        tip = "AI 未配置完成（缺少接口地址/模型/API Key）" if config.enabled else "AI 未启用"
        result.reason = (result.reason + "；" if result.reason else "") + tip
        return

    homophone_hint, ai_parent, ai_candidates = prepare_ai_stage_inputs(result, parent_dir=parent_dir)
    ai_result = ai_provider.identify_with_ai(
        file_name=file_name,
        parent_dir=ai_parent,
        candidates=ai_candidates,
        config=config,
        sibling_names=sibling_names,
    )
    apply_ai_result_with_tmdb(
        db,
        result,
        ai_result=ai_result,
        config=config,
        homophone_hint=homophone_hint,
        input_candidates=ai_candidates,
    )


from app.services.monitor_organize.identify_post_match import (
    post_convert_absolute_episode as _post_convert_absolute_episode_impl,
    post_match_special_s00 as _post_match_special_s00_impl,
    post_match_variety_air_date as _post_match_variety_air_date_impl,
    post_resolve_season_5tier as _post_resolve_season_5tier_impl,
)


def identify_file(
    db: Session,
    *,
    file_name: str,
    parent_dir: str = "",
    fallback_title: str = "",
    directory_title: str = "",
    path_hint: str = "",
    media_type_hint: str = "auto",
    use_tmdb: bool = True,
    ai_enabled: bool = True,
    period_tag: bool = True,
    global_words: list[dict[str, Any]] | None = None,
    sibling_names: list[str] | None = None,
    local_nfo_dir: str = "",
    source_id: int | None = None,
    current_fid: str = "",
    persist_learned: bool = False,
) -> IdentifyResult:
    """三阶识别入口（5 层防线）：`{[tmdbid=...]}`/`{tmdb-ID}` → 全局识别词 → 本地学习别名 → media_parser → TMDB → AI。"""
    from app.services.monitor_organize import learned_aliases
    from app.services.monitor_organize.identify_words import apply_global_identify_words, apply_pending_mpv2_offset_words, get_global_identify_words

    emb_tag = extract_embedded_meta_tag(file_name=file_name, parent_dir=parent_dir or directory_title)
    explicit_tmdb_id = emb_tag.tmdb_id if emb_tag else None
    explicit_mtype = emb_tag.media_type if emb_tag else None
    explicit_tag = emb_tag.raw_tag if emb_tag else ""

    eff_words = global_words if global_words is not None else get_global_identify_words(db)
    words_outcome = apply_global_identify_words(file_name=file_name, parent_dir=parent_dir, rules=eff_words)
    eff_file_name = words_outcome.file_name or file_name
    eff_parent_dir = words_outcome.parent_dir if parent_dir else ""
    eff_dir_title = directory_title
    if directory_title and eff_words:
        dir_outcome = apply_global_identify_words(file_name=directory_title, parent_dir="", rules=eff_words)
        eff_dir_title = dir_outcome.file_name or directory_title

    parse = parse_media_name(eff_file_name, parent_dir=eff_parent_dir, fallback_title=fallback_title, directory_title=eff_dir_title)
    if emb_tag and emb_tag.season is not None and not parse.is_extra:
        parse.season = int(emb_tag.season)
        parse.media_type = parse.media_type or "tv"
    if emb_tag and emb_tag.episode is not None and not parse.is_extra:
        parse.episode = int(emb_tag.episode)
        parse.has_explicit_episode = True
        parse.media_type = parse.media_type or "tv"
    if words_outcome.episode_override is None and words_outcome.pending_mpv2_rules and parse.episode is not None and not parse.is_extra:
        apply_pending_mpv2_offset_words(words_outcome, current_ep=parse.episode)
    if words_outcome.episode_override is not None and not parse.is_extra:
        parse.episode = int(words_outcome.episode_override)
        parse.has_explicit_episode = True
    elif words_outcome.episode_offset and parse.episode is not None and not parse.is_extra:
        parse.episode = max(1, int(parse.episode) + int(words_outcome.episode_offset))
    if words_outcome.bound_season is not None and not parse.is_extra:
        parse.season = int(words_outcome.bound_season)
        parse.media_type = parse.media_type or "tv"

    init_reasons = [parse.reason] if parse.reason else []
    if words_outcome.matched_rules:
        init_reasons.append("命中识别词：" + "、".join(words_outcome.matched_rules))

    result = IdentifyResult(
        media_type=parse.media_type, title=parse.title or None, alt_title=parse.alt_title or None,
        year=parse.year, season=parse.season, episode=parse.episode, episode_range=parse.episode_range,
        stage="rule" if parse.media_type else "none", confidence=0.0, needs_confirm=False,
        reason="；".join(init_reasons), is_pack=parse.is_pack, is_variety=parse.is_variety,
        is_special=parse.is_special, special_tag=parse.special_tag, episode_fraction=parse.episode_fraction,
        edit_version=parse.edit_version, edition=parse.edition, is_extra=parse.is_extra, version_tag=parse.version_tag,
        content_variant=parse.content_variant, part=parse.part, episode_group_id=parse.episode_group_id,
        period_no=parse.period_no if period_tag else None,
        date_period=parse.date_period if period_tag else None, has_explicit_episode=parse.has_explicit_episode,
        screen_size=parse.screen_size, cleaned_name=parse.cleaned_name, parse=parse,
    )

    if parse.is_extra:
        result.confidence, result.needs_confirm, result.stage = 0.1, True, "rule"
        result.media_type = result.episode = result.season = None
        result.reason = parse.reason or "检测到预告/花絮/制作特辑，已排除正片入库（需人工确认）"
        return result

    if parse.media_type == "tv" and parse.episode is not None and parse.title:
        result.confidence = 0.9
    elif parse.media_type == "movie" and parse.year and parse.title:
        result.confidence = 0.8
    elif parse.is_pack:
        result.confidence = 0.45
    elif parse.is_variety and parse.episode is None and parse.date_period is not None:
        result.confidence = 0.35
    elif parse.media_type and parse.title:
        result.confidence = 0.6
    else:
        result.confidence = 0.2

    path_type_conflict = False
    path_type = media_type_from_path(path_hint, parent_dir)
    if path_type:
        if result.media_type and result.media_type != path_type:
            path_type_conflict = True
            result.reason = "；".join(filter(None, (result.reason, f"路径先验纠正类型 {result.media_type}→{path_type}")))
        result.media_type = path_type
        if path_type == "movie" and result.episode is not None and not result.is_variety:
            result.episode = None
    if media_type_hint in ("movie", "tv"):
        result.media_type = media_type_hint

    date_only_variety = bool(parse.is_variety and parse.episode is None and parse.date_period is not None)
    must_confirm = bool(parse.is_pack or parse.is_split or parse.episode_range or path_type_conflict or date_only_variety)
    if parse.episode_range:
        result.reason = "；".join(filter(None, (result.reason, f"多集合并文件（第 {parse.episode_range} 集），需人工确认")))
    if parse.is_split:
        result.reason = "；".join(filter(None, (result.reason, f"检测到分片标记（{parse.part}），需人工确认")))
    if must_confirm or parse.media_type is None or not parse.title or bool(parse.title and (parse.title.isdigit() or _is_residue_title(parse.title))):
        result.needs_confirm = True

    nfo_tmdb_id = read_tmdbid_from_local_nfo(local_nfo_dir, stem=os.path.splitext(os.path.basename(str(file_name or "")))[0], root_boundary=path_hint) if (not explicit_tmdb_id and local_nfo_dir) else None
    locked_tmdb_id = explicit_tmdb_id or nfo_tmdb_id or words_outcome.bound_tmdb_id
    locked_mt = explicit_mtype or words_outcome.bound_media_type or (media_type_hint if media_type_hint in ("movie", "tv") else None)
    learned_hit = None if (locked_tmdb_id or db is None) else learned_aliases.lookup_learned_alias(db, file_name=eff_file_name, parent_dir=eff_parent_dir, directory_title=eff_dir_title, parsed_title=parse.title, year=parse.year, media_type_hint=locked_mt, record_hit=persist_learned)
    if learned_hit:
        locked_tmdb_id, locked_mt = int(learned_hit["tmdb_id"]), learned_hit["media_type"]
    locked_applied = False
    if locked_tmdb_id:
        lock_label = f"显式标记强锁 {explicit_tag}" if explicit_tmdb_id else (f"同目录 .nfo 复用 TMDB:{nfo_tmdb_id}" if nfo_tmdb_id else (f"全局识别词强锁 TMDB:{locked_tmdb_id}" if words_outcome.bound_tmdb_id else f"本地学习别名直中 TMDB:{locked_tmdb_id}"))
        locked_applied = _apply_locked_tmdb_id(db if use_tmdb else None, result, tmdb_id=int(locked_tmdb_id), media_type_hint=locked_mt, forced_season=words_outcome.bound_season, reason_label=lock_label)
        if locked_applied:
            result.needs_confirm = bool(must_confirm and not result.episode)
            if learned_hit:
                result.learned_alias_hit = True
    if not locked_applied:
        if use_tmdb and result.title:
            _apply_tmdb_stage(db, result, parse, media_type_hint=media_type_hint, dir_episode_count=(len(sibling_names) if sibling_names else None))
            from app.services.monitor_organize.meta_bridge import bridge_low_confidence_with_external_meta
            bridge_low_confidence_with_external_meta(db, result, parse, media_type_hint=media_type_hint, dir_episode_count=(len(sibling_names) if sibling_names else None), apply_tmdb_fn=_apply_tmdb_stage)
            if result.stage == "tmdb":
                if must_confirm or not result.title:
                    result.needs_confirm = True
                elif "需人工确认" not in (result.reason or ""):
                    result.needs_confirm = False
        from app.services.monitor_organize.identify_enhancements import run_ai_stage_with_copy_guard, should_trigger_ai_fallback
        if should_trigger_ai_fallback(result, ai_enabled=ai_enabled):
            run_ai_stage_with_copy_guard(db, result, parse, file_name=eff_file_name, parent_dir=eff_parent_dir, sibling_names=(sibling_names[:5] if sibling_names else None), use_tmdb=use_tmdb, apply_ai_fn=_apply_ai_stage)

    if result.tmdb_id:
        try:
            result.tmdb_id = str(int(float(result.tmdb_id)))
        except (TypeError, ValueError) as exc:
            logger.debug("规范化 tmdb_id 失败 %r: %s", result.tmdb_id, exc)

    if db is not None:
        _post_match_variety_air_date_impl(db, result, parse, file_name=file_name, date_only_variety=date_only_variety, path_type_conflict=path_type_conflict, get_detail_fn=get_tmdb_detail_cached)
        _post_match_special_s00_impl(db, result, parse, file_name=file_name, get_detail_fn=get_tmdb_detail_cached, match_special_fn=match_tmdb_special_episode)
        manual_ep_adj = bool((emb_tag and emb_tag.episode is not None) or words_outcome.episode_override is not None or words_outcome.episode_offset)
        eff_group_id = (emb_tag.episode_group_id if emb_tag else None) or words_outcome.episode_group_id or result.episode_group_id
        resolved_or_abs = _post_resolve_season_5tier_impl(db, result, file_name=eff_file_name, parent_dir=eff_parent_dir, sibling_names=sibling_names, bound_season=words_outcome.bound_season, get_detail_fn=get_tmdb_detail_cached, manual_ep_adjusted=manual_ep_adj, episode_group_id=eff_group_id, source_id=source_id, current_fid=current_fid)
        if not resolved_or_abs and not manual_ep_adj:
            _post_convert_absolute_episode_impl(db, result, file_name=file_name, get_detail_fn=get_tmdb_detail_cached, convert_abs_fn=convert_absolute_episode_via_seasons)

    if result.media_type == "tv" and result.season is None and not result.is_pack:
        result.season = 1
    if result.title and ("/" in result.title or "\\" in result.title or (parse.title_from != "name" and is_structural_or_library_dir(result.title))):
        result.title, result.needs_confirm = None, True
        result.reason = "；".join(filter(None, (result.reason, "识别标题命中结构/分类目录，已置空待确认")))
    if result.media_type == "tv" and result.episode is None and not result.is_extra:
        result.needs_confirm = True
        if "缺" not in (result.reason or ""):
            result.reason = "；".join(filter(None, (result.reason, "剧集缺少有效集号，需人工确认")))
    if not result.media_type or not result.title or must_confirm:
        result.needs_confirm = True
    if persist_learned and db is not None and result.stage == "ai" and not result.needs_confirm:
        learned_aliases.maybe_learn_alias_from_result(db, result, file_name=eff_file_name, parent_dir=eff_parent_dir, directory_title=eff_dir_title, persist_learned=True)
    return result


def parse_variety_tags(file_name: str) -> dict[str, Any]:
    """从文件名提取综艺期号 / 日期期号 / 上中下分段 / 版本词（委托 media_parser）。"""
    raw = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    stem, ext = os.path.splitext(raw)
    base = stem if ext.lower() in (_VIDEO_EXTS | {".strm", ".nfo"}) else raw
    ir = parse_media_path(base)
    period_no = ir.period_no
    date_period = ir.variety_date
    part = ir.part
    version_tag = ir.variety_tag
    return {
        "period_no": period_no,
        "date_period": date_period,
        "part": part,
        "version_tag": version_tag,
        "is_variety_tagged": bool(period_no is not None or date_period is not None or bool(part) or bool(version_tag)),
    }


def suffix_tags(result: Any) -> list[str]:
    """综艺多版本 / 上下分段 / 剧集特别篇与同集剪辑版本落在文件名后缀上，防止同集撞名覆盖。"""
    tags: list[str] = []
    if getattr(result, "is_special", False) and getattr(result, "special_tag", ""):
        tags.append(str(getattr(result, "special_tag")))
    edit_ver = str(getattr(result, "edit_version", "") or "")
    if edit_ver and edit_ver not in tags:
        tags.append(edit_ver)
    cut_ed = str(getattr(result, "edition", "") or "").strip()
    if cut_ed:
        ed_tag = f"{{edition-{cut_ed}}}"
        if ed_tag not in tags:
            tags.append(ed_tag)
    ver_tag = str(getattr(result, "version_tag", "") or "")
    if ver_tag and ver_tag not in tags:
        tags.append(ver_tag)
    part_val = str(getattr(result, "part", "") or "")
    if part_val and part_val not in tags:
        tags.append(part_val)
    # M-2: 一等 content_variant（如 Plus / Pure / Preview / Extra / Immersive）落在文件名后缀上，杜绝同集衍生版重名覆盖
    cv_raw = str(getattr(result, "content_variant", "") or "")
    for cv_tok in (cv_raw.split(".") if cv_raw else ()):
        tok = cv_tok.strip()
        if tok and tok not in tags:
            tags.append(tok)
    return tags


def enrich_payload(result: IdentifyResult, *, db: Session | None = None, file_name: str = "") -> dict[str, Any]:
    """在 /identify/test 的返回里补上 folder_name / file_name（对齐现网字段）。"""
    payload = result.to_payload()
    # 扩展名取自真实文件名，这样 file_name 与真正落盘的名字一致
    ext = os.path.splitext(str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1])[1].lower()
    title = result.title or ""
    templates = naming.NamingTemplates()
    magic_regex_map: dict[str, dict[str, str]] | None = None
    if db is not None:
        try:
            from app.services.magic_regex import get_enabled_magic_regex_map

            templates = naming.resolve_templates(db)
            magic_regex_map = get_enabled_magic_regex_map(db)
        except Exception as exc:
            logger.debug("identify_preview load templates/magic_regex failed: %s", exc)
            templates = naming.NamingTemplates()
    if title and result.media_type in ("movie", "tv"):
        preview_ep = result.episode
        preview_slot = False
        if (
            result.media_type == "tv"
            and preview_ep is None
            and getattr(result, "date_period", None) is not None
        ):
            v_mode = episode_seq.VARIETY_EPISODE_MODE_PER_PERIOD
            if db is not None:
                try:
                    from app.services import system_settings as _sys_settings

                    v_mode = _sys_settings.get_variety_episode_mode(db)
                except Exception as exc:
                    logger.debug("identify_preview load variety_episode_mode failed: %s", exc)
            if v_mode == episode_seq.VARIETY_EPISODE_MODE_SLOT:
                slot_ep = episode_seq.compute_variety_slot_episode(
                    getattr(result, "period_no", None),
                    getattr(result, "date_period", None),
                    getattr(result, "part", "") or "",
                    getattr(result, "version_tag", "") or "",
                )
                if slot_ep:
                    preview_ep = slot_ep
                    preview_slot = True
            if preview_ep is None:
                preview_ep = int(getattr(result, "date_period"))
        plan = naming.build_name_plan(
            media_type=result.media_type,
            title=title,
            year=result.year,
            season=result.season,
            episode=preview_ep,
            ext=ext,
            tmdb_id=result.tmdb_id,
            templates=templates,
            suffix_tags=suffix_tags(result),
            period_no=getattr(result, "period_no", None),
            part=getattr(result, "part", "") or "",
            variant=getattr(result, "version_tag", "") or "",
            slot_episode=preview_slot,
            origin_name=str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1],
            magic_regex_map=magic_regex_map,
        )
        payload["folder_name"] = plan.folder_name
        payload["file_name"] = plan.file_name
        if preview_ep is not None and payload.get("episode") is None:
            payload["episode"] = preview_ep
    else:
        payload["folder_name"] = ""
        payload["file_name"] = ""
    return payload


identify_with_cache = identify_file


__all__ = [
    "IdentifyResult",
    "ParseResult",
    "clean_title",
    "enrich_payload",
    "identify_file",
    "identify_with_cache",
    "is_structural_or_library_dir",
    "media_type_from_path",
    "parse_dir_title",
    "parse_media_name",
    "suffix_tags",
    "work_title_from_parent",
]
