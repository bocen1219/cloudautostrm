"""番剧/动漫专用解析通道：is_anime() + 纯 Python anitopy + 国漫多方括号中文主标题防吞。"""

from __future__ import annotations

import logging
import os
import re

import anitopy

from app.services.media_parser._dirty_dict import (
    DIRTY_CJK_NOISE_TOKENS,
    EXTRA_ANIME_SUBGROUP_HINTS,
    has_substantive_outside_title,
)
from app.services.media_parser._edition_and_disc import (
    extract_explicit_edition,
    rescue_short_numeric_anime_title,
    strip_crc32_brackets,
)
from app.services.media_parser._tech_tags import extract_arc_key, extract_tech_profile
from app.services.media_parser.normalizers import (
    has_anti_censor_obfuscation,
    normalize_title_key,
    parse_cn_number,
    strip_anime_release_prefixes,
    unescape_media_name,
)
from app.services.media_parser.types import ParsedMedia, strip_known_media_ext
from app.services.media_parser.words_bridge import extract_embedded_meta_tag, strip_embedded_meta_tags

logger = logging.getLogger(__name__)
_MAX_PARSE_LEN = 512

_RE_BRACKET_BLOCK = re.compile(r"\[([^\]]{1,80})\]|【([^】]{1,80})】")
_RE_CJK = re.compile(r"[\u4e00-\u9fff]")
_RE_LEADING_ANIME_BRACKET = re.compile(r"^\s*(?:[\[【][^\]】]{1,40}[\]】])")
_RE_ANIME_SIGNALS = re.compile(
    r"(?:CHS\s*[&＆/+]\s*CHT|CHT\s*[&＆/+]\s*CHS|\bBIG5\b|\bBaha\b|\bV2\b|"
    r"★\s*\d{1,2}月新番|【\s*\d{1,2}月新番\s*】|第\s*[0-9一二两三四五六七八九十百]{1,5}\s*[话話]|"
    r"\[\s*\d{2,4}(?:v\d)?\s*\]|【\s*\d{2,4}(?:v\d)?\s*】)",
    re.I,
)
_RE_VARIETY_GUARD = re.compile(r"(?:第\s*\d{1,8}\s*期|沉浸版|加更版|抢鲜版|抢先版|纯享版)")
_RE_STANDARD_DOT_TV = re.compile(r"^[A-Za-z0-9][\w.\-']+\.S\d{1,2}E\d{1,4}\.", re.I)
_RE_EXTRA_ANIME_HARD = re.compile(
    r"(?<![A-Za-z0-9])(?:NCOP\d*|NCED\d*)(?![A-Za-z0-9])|"
    r"[\[【(（]\s*(?:PV\d*|CM\d*|OP\d*|ED\d*|Preview|Trailer|Teaser|Menu)\s*[\]】)）]|"
    r"(?:预告片?|花絮|制作特辑|宣传片)",
    re.I,
)
_RE_EXTRA_ANIME_SOFT = re.compile(
    r"(?<![A-Za-z0-9])(?:PV\d*|CM\d*|OP\d*|ED\d*|Preview|Trailer|Teaser|Menu)(?![A-Za-z0-9])",
    re.I,
)
_RE_SPECIAL_ANIME = re.compile(
    r"(?<![A-Za-z0-9])(OVA|OAD|SP|Special)(?:[\s._\-]*(\d{1,3})(?![A-Za-z0-9]))?(?![A-Za-z0-9])|"
    r"(番外篇?|特别篇|总集篇|特典)(?:[\s._\-]*(\d{1,3})(?![A-Za-z0-9]))?",
    re.I,
)
_RE_BRACKET_YEAR = re.compile(r"^(?:19|20)\d{2}$")
_RE_BRACKET_EP = re.compile(
    r"^(?:(?:第\s*)?([0-9]{1,4}|[一二两三四五六七八九十百千零〇]{1,6})\s*[集话話]?|"
    r"[Ee][Pp]?\s*(\d{1,4})|(\d{1,4})\s*[-~～]\s*(\d{1,4})|(\d{1,4})v\d)$",
    re.I,
)
_RE_BRACKET_SE = re.compile(r"^[Ss](\d{1,2})[\s._\-]*[Ee](\d{1,4})(?:[-~][Ee]?(\d{1,4}))?$")
_RE_BRACKET_SEASON = re.compile(r"^(?:[Ss](\d{1,2})|Season\s*(\d{1,2})|第\s*([0-9一二两三四五六七八九十]{1,3})\s*季)$", re.I)
_RE_ANIME_CATEGORY_TAGS = (
    frozenset(
        {
            "国漫", "日漫", "日番", "新番", "动漫", "动画", "番剧", "剧场版", "ova", "oad", "sp",
            "bdrip", "webrip", "web-dl", "baha", "big5", "chs", "cht", "chs&cht", "cht&chs",
            "gb", "jpn", "简日", "繁日", "简繁", "简繁日", "中字", "内封", "内嵌", "双语", "国语", "日语",
            "1080p", "2160p", "720p", "4k", "hevc", "avc", "x265", "x264", "h265", "h264", "10bit", "8bit",
            "aac", "flac", "opus", "ddp", "hdr", "dv", "sdr", "mp4", "mkv", "fin", "end", "complete",
        }
    )
    | DIRTY_CJK_NOISE_TOKENS
)
_RE_SUBGROUP_HINTS = (
    "字幕", "sub", "raws", "team", "studio", "house", "ani", "lolihouse", "vcb", "sakurato",
    "lilith", "mingy", "bean", "kitauji", "sweet", "nc-raws", "gm-team", "轻之国度", "幻樱",
    "喵萌", "极影", "诸神", "澄空", "雪飘", "漫猫", "爱恋", "动漫国", "悠哈", "天月", "北宇治",
    *EXTRA_ANIME_SUBGROUP_HINTS,
)
_RE_TECH_ONLY_SEGMENT = re.compile(
    r"^(?:(?:4k|8k|2160p|1080[pi]|720[pi]|480p|uhd|web[\s._\-]*dl|webrip|bdrip|bluray|remux|"
    r"hevc|avc|av1|x26[45]|h\.?26[45]|10bit|8bit|hi10p|aac|flac|opus|ac3|ddp\d?(?:\.\d)?|mp4|mkv|"
    r"chs|cht|big5|gb|baha|jpn|eng|sub|subs|ass|srt|hdr10\+?|hdr|dv|sdr|60fps|24fps|"
    r"简繁日?|内封|内嵌|外挂|字幕|双语|国语|日语|中字|特效|简日|繁日|v\d)[\s._\-/+&×x]*)+$",
    re.I,
)
_RE_EP_INT = re.compile(r"^0*(\d{1,4})(?:v\d)?$", re.I)
_RE_EP_RANGE = re.compile(r"^0*(\d{1,4})\s*[-~～]\s*0*(\d{1,4})$")
_RE_CN_SEASON_IN_TITLE = re.compile(r"\s*第\s*([0-9一二两三四五六七八九十]{1,3})\s*季\s*$")
_RE_S_SEASON_IN_TITLE = re.compile(r"(?:\s+|[\._\-])S(\d{1,2})\s*$", re.I)
_RE_ORDINAL_SEASON_IN_TITLE = re.compile(r"\s*(\d{1,2})(?:st|nd|rd|th)\s+Season\s*$", re.I)
_RE_SEASON_WORD_IN_TITLE = re.compile(r"\s*Season\s+(\d{1,2})\s*$", re.I)
_RE_NOISE_RESIDUE = re.compile(r"(?:(?<![A-Za-z0-9])(?:webrip|web-dl|bdrip|1080p|2160p|720p|4k|hevc|10bit|aac|flac)(?![A-Za-z0-9]))", re.I)


def is_anime(file_name: str, parent_dir: str = "") -> bool:
    """判定文件名是否应走番剧/字幕组专用解析通道（严格排除综艺与标准美剧点分命名）。"""
    raw = unescape_media_name(file_name).strip()
    if not raw:
        return False
    base = strip_known_media_ext(raw.replace("\\", "/").rsplit("/", 1)[-1])
    if not base or len(base) > _MAX_PARSE_LEN:
        base = base[:_MAX_PARSE_LEN]

    if _RE_VARIETY_GUARD.search(base):
        return False
    if _RE_STANDARD_DOT_TV.match(base):
        return False
    if has_anti_censor_obfuscation(base):
        return False

    brackets = [m.group(1) or m.group(2) or "" for m in _RE_BRACKET_BLOCK.finditer(base)]
    # 单方括号汉字外壳（如 `【后会友期】` / `H【后会友期】`）交给防和谐视频通道
    if len(brackets) == 1:
        outside = _RE_BRACKET_BLOCK.sub("", base).strip(" ._-")
        if len(outside) <= 2 and _RE_CJK.search(brackets[0]):
            return False

    # 3+ 连续方括号（国漫/字幕组多标签块）直接命中
    if len(brackets) >= 3:
        return True

    # 行首字幕组方括号且后有实质片名（[P0-1]: 外部仅剩年份/分辨率/集号时交给视频通道防误拆与 anitopy 崩溃）
    first_m = _RE_LEADING_ANIME_BRACKET.match(base)
    if first_m and brackets:
        first = brackets[0].strip()
        after = _RE_BRACKET_BLOCK.sub("", base, count=1).strip(" ._-")
        if (
            after
            and first
            and not _RE_BRACKET_YEAR.fullmatch(first)
            and not _RE_TECH_ONLY_SEGMENT.fullmatch(first)
            and has_substantive_outside_title(base, first_m.start(), first_m.end())
        ):
            return True

    # 番剧强特征标签（CHS&CHT / BIG5 / Baha / 新番 / 第N话 / 尾部 [01]）
    if _RE_ANIME_SIGNALS.search(base):
        return True

    return False


def _is_group_or_tag_segment(seg: str, idx: int) -> bool:
    low = seg.strip().lower()
    if not low:
        return True
    if low in _RE_ANIME_CATEGORY_TAGS or _RE_TECH_ONLY_SEGMENT.fullmatch(low):
        return True
    if re.fullmatch(r"(?:19|20)?\d{0,2}年?\d{1,2}月新番", low):
        return True
    if idx == 0 and any(h in low for h in _RE_SUBGROUP_HINTS):
        return True
    # 首段纯 ASCII/带短横的发布组名（如 GM-Team / Sakurato / ANi / LoliHouse）
    if idx == 0 and not _RE_CJK.search(seg) and len(seg) <= 24:
        return True
    if idx == 0 and len(seg) <= 12 and seg.endswith(("组", "社", "屋", "盟", "坊", "站")):
        return True
    return False


_RE_KANA = re.compile(r"[\u3040-\u30ff]")
_RE_CJK_LEAD_LATIN_TAIL = re.compile(r"^([\u4e00-\u9fff][^A-Za-z]*?[\u4e00-\u9fff!！?？]?)\s+([A-Za-z][A-Za-z0-9 :'!.\-]*[A-Za-z0-9!.])$")
_RE_ANIME_TITLE_RESIDUE = re.compile(
    r"\s*第\s*[0-9一二两三四五六七八九十百千零〇]{1,6}\s*[集话話]|\s*\d{2,3}\s*帧|\s+(?:MP4|MKV)\b|\s*[-－]\s*(?:OVA|OAD)\s*$",
    re.IGNORECASE,
)


def _polish_anime_title(title: str) -> str:
    """anitopy 标题尾部残留（集号/帧率/容器/OVA 尾缀/新番前缀）二次清洗。"""
    s = strip_anime_release_prefixes(title)
    s = _RE_ANIME_TITLE_RESIDUE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip(" ._-[]【】()")


def _split_bilingual_title(title: str) -> tuple[str, str]:
    """拆分 `葬送的芙莉莲 / Sousou no Frieren` 等双语动漫标题，保留中文为主名。"""
    s = str(title or "").strip(" ._-/\\|")
    if not s:
        return "", ""
    if " / " in s or " | " in s or "／" in s:
        parts = [p.strip(" ._-") for p in re.split(r"\s+[/|]\s+|／", s) if p.strip(" ._-")]
        if len(parts) >= 2:
            cjk = [p for p in parts if _RE_CJK.search(p)]
            non_cjk = [p for p in parts if not _RE_CJK.search(p)]
            kana = [p for p in cjk if _RE_KANA.search(p)]
            if kana and len(kana) < len(cjk):  # 日文原名含假名：优先保留无假名的中文名
                cjk = [p for p in cjk if not _RE_KANA.search(p)]
                non_cjk = kana + non_cjk
            if cjk and non_cjk:
                return cjk[0], non_cjk[0]
            return parts[0], parts[1]
    if m_mix := _RE_CJK_LEAD_LATIN_TAIL.match(s):  # `企鹅人 The Penguin` 中英混排无分隔符
        return m_mix.group(1).strip(), m_mix.group(2).strip()
    return s, ""


def _parse_multi_bracket_chinese_anime(
    base: str,
    raw_name: str,
    *,
    tech,
    embedded,
    explicit_edition: str = "",
) -> ParsedMedia | None:
    """国漫/字幕组多方括号快路径（防 anitopy 吞中文主标题，如 `[GM-Team][国漫][凡人修仙传][2020][125]`）。"""
    matches = list(_RE_BRACKET_BLOCK.finditer(base))
    if len(matches) < 3:
        return None
    outside = _RE_BRACKET_BLOCK.sub(" ", base).strip(" ._-")
    if len(outside) > 4:
        return None

    segments = [(m.group(1) or m.group(2) or "").strip() for m in matches]
    title_candidates: list[str] = []
    year: int | None = None
    season: int | None = None
    has_explicit_season = False
    ep_start: int | None = None
    ep_end: int | None = None
    is_special = False
    special_tag = ""
    is_extra = False

    for idx, seg in enumerate(segments):
        if not seg:
            continue
        if _RE_BRACKET_YEAR.fullmatch(seg):
            year = int(seg)
            continue
        m_se = _RE_BRACKET_SE.fullmatch(seg)
        if m_se:
            season = int(m_se.group(1))
            has_explicit_season = True
            ep_start = int(m_se.group(2))
            if m_se.group(3):
                ep_end = int(m_se.group(3))
            continue
        m_s = _RE_BRACKET_SEASON.fullmatch(seg)
        if m_s:
            g = m_s.group(1) or m_s.group(2) or m_s.group(3)
            sv = parse_cn_number(g)
            if sv is not None and 0 <= sv <= 99:
                season = sv
                has_explicit_season = True
                continue
        m_sp = _RE_SPECIAL_ANIME.fullmatch(seg)
        if m_sp:
            is_special = True
            season = 0
            has_explicit_season = True
            special_tag = (m_sp.group(1) or m_sp.group(3) or "SP").upper()
            sp_n = m_sp.group(2) or m_sp.group(4)
            if sp_n and sp_n.isdigit():
                ep_start = int(sp_n)
            continue
        if _RE_EXTRA_ANIME_HARD.fullmatch(seg) or _RE_EXTRA_ANIME_SOFT.fullmatch(seg):
            is_extra = True
            continue
        m_ep = _RE_BRACKET_EP.fullmatch(seg)
        if m_ep and ep_start is None:
            if m_ep.group(3) and m_ep.group(4):
                a, b = int(m_ep.group(3)), int(m_ep.group(4))
                if 0 < a < b <= 9999 and a not in (480, 576, 720, 1080, 2160):
                    ep_start, ep_end = a, b
                    continue
            raw_ep = m_ep.group(1) or m_ep.group(2) or m_ep.group(5)
            ev = parse_cn_number(raw_ep)
            if ev is not None and 0 < ev <= 9999 and ev not in (480, 576, 720, 1080, 2160):
                ep_start = ev
                continue
        if _is_group_or_tag_segment(seg, idx):
            continue
        title_candidates.append(seg)

    if not title_candidates:
        return None
    # 优先选含中文的候选作为主标题，其余作 alt_title
    cjk_titles = [t for t in title_candidates if _RE_CJK.search(t)]
    other_titles = [t for t in title_candidates if not _RE_CJK.search(t)]
    primary_raw = cjk_titles[0] if cjk_titles else title_candidates[0]
    alt_raw = other_titles[0] if (cjk_titles and other_titles) else (title_candidates[1] if len(title_candidates) >= 2 else "")

    primary, alt2 = _split_bilingual_title(primary_raw)
    alt = alt_raw or alt2
    primary, extracted_s = _extract_season_from_anime_title(primary)
    if extracted_s is not None and season is None:
        season = extracted_s
        has_explicit_season = True

    arc_key = extract_arc_key(primary)
    media_type = None if is_extra else ("tv" if (ep_start is not None or season is not None or is_special) else "movie")
    return ParsedMedia(
        raw_name=raw_name,
        clean_title=primary,
        alt_title=alt,
        normalized_key=normalize_title_key(primary),
        media_type_hint=media_type,
        year=year,
        season=0 if is_special else season,
        ep_start=None if is_extra else (ep_start if ep_start is not None else (1 if is_special else None)),
        ep_end=None if is_extra else ep_end,
        abs_ep=ep_start if (ep_start is not None and not has_explicit_season and not is_special and not is_extra) else None,
        is_special=is_special,
        special_tag=special_tag,
        edition=explicit_edition,
        quality_tier=tech.quality_tier,
        quality_score=tech.quality_score,
        codec=tech.codec,
        hdr=tech.hdr,
        audio=tech.audio,
        source_tag=tech.source_tag,
        embedded_tmdb_id=embedded.tmdb_id if embedded else None,
        episode_group_id=embedded.episode_group_id if embedded else None,
        embedded_media_type=embedded.media_type if embedded else None,
        embedded_season=embedded.season if embedded else None,
        embedded_episode=embedded.episode if embedded else None,
        is_extra=is_extra,
        has_explicit_episode=ep_start is not None and not is_extra,
        has_explicit_season=has_explicit_season,
        channel="anime",
        arc_key=arc_key,
        cleaned_name=primary,
    )


def _extract_season_from_anime_title(title: str) -> tuple[str, int | None]:
    s = str(title or "").strip()
    if not s:
        return "", None
    for pat in (_RE_CN_SEASON_IN_TITLE, _RE_S_SEASON_IN_TITLE, _RE_ORDINAL_SEASON_IN_TITLE, _RE_SEASON_WORD_IN_TITLE):
        m = pat.search(s)
        if m:
            sv = parse_cn_number(m.group(1))
            if sv is not None and 1 <= sv <= 99:
                return s[: m.start()].strip(" ._-"), sv
    return s, None


def _parse_anitopy_episode(raw_ep: object) -> tuple[int | None, int | None]:
    if isinstance(raw_ep, list):
        nums: list[int] = []
        for item in raw_ep:
            m = _RE_EP_INT.fullmatch(str(item or "").strip())
            if m:
                nums.append(int(m.group(1)))
        if len(nums) >= 2 and nums[0] < nums[-1]:
            return nums[0], nums[-1]
        if nums:
            return nums[0], None
        return None, None
    s = str(raw_ep or "").strip()
    if not s:
        return None, None
    m_rng = _RE_EP_RANGE.fullmatch(s)
    if m_rng:
        a, b = int(m_rng.group(1)), int(m_rng.group(2))
        if 0 < a < b <= 9999:
            return a, b
    m_one = _RE_EP_INT.fullmatch(s)
    if m_one:
        v = int(m_one.group(1))
        if 0 <= v <= 9999:
            return v, None
    return None, None


def parse_anime_name(file_name: str, *, parent_dir: str = "") -> ParsedMedia:
    """解析番剧/动漫文件名，统一输出不可变 ParsedMedia IR。"""
    raw = str(file_name or "")
    unescaped = unescape_media_name(raw).strip().replace("\\", "/")
    leaf = unescaped
    if "/" in unescaped:
        _h, _t = unescaped.rsplit("/", 1)
        if not any(_h.count(o) > _h.count(c) for o, c in (("【", "】"), ("[", "]"), ("（", "）"), ("(", ")"))) and not (_h.endswith(" ") and _t.startswith(" ")):
            leaf = _t
    embedded = extract_embedded_meta_tag(leaf, parent_dir)
    base_no_ext = strip_known_media_ext(leaf) or leaf
    base_clean = strip_embedded_meta_tags(base_no_ext)[:_MAX_PARSE_LEN]
    tech = extract_tech_profile(base_clean)

    # 剥离新番前缀（★10月新番 / 【7月新番】）、8位CRC32与显式 edition 标签
    work = strip_anime_release_prefixes(base_clean)
    work = strip_crc32_brackets(work)
    work, explicit_edition = extract_explicit_edition(work)

    # 1. 优先尝试国漫/多方括号快路径（彻底防 anitopy 吞中文主标题）
    multi_hit = _parse_multi_bracket_chinese_anime(work, raw, tech=tech, embedded=embedded, explicit_edition=explicit_edition)
    if multi_hit is not None:
        return multi_hit

    # 2. 走纯 Python anitopy 解析（先取明确正片集号，再结合位置守卫判定花絮/特别篇，防误杀《迷宫饭》Menu 1..24 等单集标题）
    try:
        parsed_map = anitopy.parse(work) or {}
    except Exception as exc:
        logger.debug("anitopy.parse failed work=%r err=%s", work, exc)
        parsed_map = {}
    raw_title = str(parsed_map.get("anime_title") or "").strip()
    raw_title = _RE_NOISE_RESIDUE.sub(" ", raw_title)
    raw_title = re.sub(r"\s+", " ", raw_title).strip(" ._-[]【】()")
    raw_title = _polish_anime_title(raw_title) or raw_title

    season: int | None = None
    has_explicit_season = False
    raw_season = parsed_map.get("anime_season")
    if isinstance(raw_season, list) and raw_season:
        raw_season = raw_season[0]
    if raw_season is not None:
        sv = parse_cn_number(str(raw_season))
        if sv is not None and 0 <= sv <= 99:
            season = sv
            has_explicit_season = True

    raw_title, title_season = _extract_season_from_anime_title(raw_title)
    if title_season is not None and season is None:
        season = title_season
        has_explicit_season = True

    clean_title, alt_title = _split_bilingual_title(raw_title)
    clean_title, split_season = _extract_season_from_anime_title(clean_title)
    if split_season is not None and season is None:
        season = split_season
        has_explicit_season = True

    ep_start, ep_end = _parse_anitopy_episode(parsed_map.get("episode_number"))
    # 保护两位数字片名（86 / 24）防 anitopy 吞标题或误把片名当集号
    if not clean_title or clean_title in ("86", "24"):
        rescued = rescue_short_numeric_anime_title(work)
        if rescued is not None:
            clean_title = rescued[0]
            if ep_start is None and rescued[1] is not None:
                ep_start = rescued[1]
    # 兼容中文 `第04话` / `第十二集`（anitopy 不一定认识纯中文数字）
    if ep_start is None:
        m_cn_ep = re.search(r"第\s*([0-9一二两三四五六七八九十百千零〇]{1,6})\s*[集话話]", work)
        if m_cn_ep:
            ep_start = parse_cn_number(m_cn_ep.group(1))
    # 兼容 `S02E03` 紧贴格式
    m_se = re.search(r"(?<![A-Za-z0-9])[Ss](\d{1,2})[\s._\-]*[Ee](\d{1,4})(?:[-~][Ee]?(\d{1,4}))?(?![\d])", work)
    if m_se:
        season = int(m_se.group(1))
        has_explicit_season = True
        ep_start = int(m_se.group(2))
        if m_se.group(3):
            ep_end = int(m_se.group(3))

    has_positive_se = bool(m_se and int(m_se.group(1)) >= 1)
    is_extra = bool(_RE_EXTRA_ANIME_HARD.search(work)) or (ep_start is None and bool(_RE_EXTRA_ANIME_SOFT.search(work)))
    sp_match = _RE_SPECIAL_ANIME.search(work)
    is_special = bool(sp_match) and not is_extra and not has_positive_se
    special_tag = ""
    sp_num: int | None = None
    if sp_match and is_special:
        special_tag = (sp_match.group(1) or sp_match.group(3) or "SP").upper()
        raw_spn = sp_match.group(2) or sp_match.group(4)
        if raw_spn and raw_spn.isdigit():
            sp_num = int(raw_spn)

    year: int | None = None
    raw_year = parsed_map.get("anime_year")
    if raw_year is not None and str(raw_year).isdigit():
        yv = int(str(raw_year))
        if 1900 <= yv <= 2099:
            year = yv
    if year is None and clean_title:
        m_tail_y = re.match(r"^(.+?)\s+((?:19|20)\d{2})$", clean_title)
        if m_tail_y and m_tail_y.group(1).strip():
            clean_title = m_tail_y.group(1).strip()
            year = int(m_tail_y.group(2))

    anime_type = str(parsed_map.get("anime_type") or "").upper()
    if any(k in anime_type for k in ("OVA", "OAD", "SP", "SPECIAL")) and not has_positive_se:
        is_special = True
        if not special_tag:
            special_tag = anime_type.split()[0]
    elif any(k in anime_type for k in ("PV", "CM", "NCOP", "NCED", "PREVIEW", "TRAILER")):
        # 若已有明确数字主集号且仅因单集标题含 Preview/OP/ED/Menu 被 anitopy 误归类，仅对硬标签置 extra
        if ep_start is None or any(k in anime_type for k in ("PV", "CM", "NCOP", "NCED")):
            is_extra = True
            is_special = False

    if is_special:
        season = 0
        has_explicit_season = True
        if ep_start is None:
            ep_start = sp_num if sp_num is not None else 1

    if embedded is not None and not is_extra:
        if embedded.season is not None and season is None:
            season = embedded.season
            has_explicit_season = True
        if embedded.episode is not None and ep_start is None:
            ep_start = embedded.episode

    if is_extra:
        media_type = None
        season = None
        ep_start = None
        ep_end = None
    elif embedded is not None and embedded.media_type in ("tv", "movie"):
        media_type = embedded.media_type
    elif is_special or ep_start is not None or season is not None:
        media_type = "tv"
    elif "MOVIE" in anime_type or "剧场版" in work or year is not None:
        media_type = "movie"
    else:
        media_type = "tv"

    arc_key = extract_arc_key(clean_title) or extract_arc_key(work)
    return ParsedMedia(
        raw_name=raw,
        clean_title=clean_title,
        alt_title=alt_title,
        normalized_key=normalize_title_key(clean_title),
        media_type_hint=media_type,
        year=year,
        season=season,
        ep_start=ep_start,
        ep_end=ep_end,
        abs_ep=ep_start if (ep_start is not None and not has_explicit_season and not is_special and not is_extra) else None,
        is_special=is_special,
        special_tag=special_tag,
        edition=explicit_edition,
        quality_tier=tech.quality_tier,
        quality_score=tech.quality_score,
        codec=tech.codec,
        hdr=tech.hdr,
        audio=tech.audio,
        source_tag=tech.source_tag,
        embedded_tmdb_id=embedded.tmdb_id if embedded else None,
        episode_group_id=embedded.episode_group_id if embedded else None,
        embedded_media_type=embedded.media_type if embedded else None,
        embedded_season=embedded.season if embedded else None,
        embedded_episode=embedded.episode if embedded else None,
        is_extra=is_extra,
        has_explicit_episode=ep_start is not None and not is_extra,
        has_explicit_season=has_explicit_season,
        channel="anime",
        arc_key=arc_key,
        cleaned_name=clean_title,
        reason="检测到预告/花絮/制作特辑，已排除正片入库（需人工确认）" if is_extra else (
            f"剧集特别篇（{special_tag or 'Special'}，归入 Season 00）" if is_special else ""
        ),
    )


__all__ = ["is_anime", "parse_anime_name"]
