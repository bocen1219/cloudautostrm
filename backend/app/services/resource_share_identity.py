"""v3.3.0 WP-1: 资源搜索分享链接身份规范化、去重合并、综合打分、TMDB 提权与季感知查询构造。

从 resource_search.py / resource_search_providers.py / drama_share_autoupdate.py 拆薄而出，
严守结构棘轮与 INV-46 不变量：
1. 保留非根子目录 fid 的规范化去重键 `(drive_type, share_code, subdir_fid)`；
2. 画质 × 集数/季覆盖 × 时效透明综合打分 `rank_score`（0-1000）；
3. 聚影本地 TMDB 提权（0 额外请求）与 RE0 TMDB 透传/详情页提权；
4. 进度索引季感知推导（严禁访问不存在的 `task.season`）与 `search_queries` / `match_names` 拆分。
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import html
import json
import logging
import re
from typing import Any, Iterable
import unicodedata
from urllib.parse import parse_qs, unquote, urlparse, urlunparse

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.drama_episode_progress_index import DramaEpisodeProgressIndex
from app.services.drama_quality_policy import parse_media_quality
from app.services.drama_update_progress import resolve_tmdb_latest_aired_episode
from app.services.media_parser import parse_media_path
from app.services.media_parser.normalizers import parse_cn_number

logger = logging.getLogger(__name__)

_ROOT_FID_TOKENS = frozenset({"", "0", "root"})
_MAGNET_BTIH_RE = re.compile(r"(?:^|[?&])xt=urn:btih:([A-Za-z0-9]+)", re.IGNORECASE)
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_BASE32_32_RE = re.compile(r"^[A-Z2-7]{32}$")
_LIST_SHARE_FID_RE = re.compile(r"/list/share/([^?#]+)", re.IGNORECASE)
_QUARK_UC_FID_LABEL_RE = re.compile(r"^([A-Za-z0-9_]{2,128})-(.+)$")
_ALIYUN_FOLDER_RE = re.compile(r"/s/([A-Za-z0-9_-]+)/folder/([A-Za-z0-9_-]{2,128})", re.IGNORECASE)
_SHARE_CODE_S_RE = re.compile(r"/(?:s|ps|123pan)/([A-Za-z0-9_-]{3,128})", re.IGNORECASE)
_ALIYUN_SHARE_RE = re.compile(r"/(?:s|t)/([A-Za-z0-9_-]{3,128})", re.IGNORECASE)
_CLOUD189_T_RE = re.compile(r"/(?:t|s)/([A-Za-z0-9_-]{3,128})", re.IGNORECASE)
_CLOUD139_WI_RE = re.compile(r"/(?:(?:w|m)/i|share|s)/([A-Za-z0-9_-]{3,128})", re.IGNORECASE)

_SEASON_MARKER_RE = re.compile(
    r"(?:第\s*(?:\d{1,2}|[一二三四五六七八九十]+)\s*季|\bS0?\d{1,2}\b|\bSeason\s*\d{1,2}\b)",
    re.IGNORECASE,
)
_CN_SEASON_RE = re.compile(r"第\s*(\d{1,2}|[一二三四五六七八九十]+)\s*季")
_FULL_SERIES_RE = re.compile(r"(?:全\s*(\d{1,4})\s*[集话話期]|全集|完结|完結|complete|full\s*season)", re.IGNORECASE)
_UPDATED_TO_EP_RE = re.compile(r"(?:更(?:新)?至|连载至|已更)\s*第?\s*(\d{1,4})\s*[集话話期]?", re.IGNORECASE)
_EP_RANGE_RE = re.compile(r"\bE(?:P)?\s*(\d{1,4})\s*[-~～]\s*E?(?:P)?\s*(\d{1,4})\b", re.IGNORECASE)
_TRAILER_NOISE_RE = re.compile(
    r"(?:预告|預告|花絮|先导片|先導片|样片|樣片|片花|特辑|\btrailer\b|\bteaser\b|\bsample\b|\bpv\b|\bcm\b)",
    re.IGNORECASE,
)

_CN_DIGIT_MAP = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}

_HOST_DRIVE_MAP: tuple[tuple[str, str], ...] = (
    ("pan.quark.cn", "quark"),
    ("drive.uc.cn", "uc"),
    ("fast.uc.cn", "uc"),
    ("115.com", "115"),
    ("115cdn.com", "115"),
    ("anxia.com", "115"),
    ("115vod.com", "115"),
    ("123pan.com", "123"),
    ("123pan.cn", "123"),
    ("123684.com", "123"),
    ("123684.cn", "123"),
    ("123685.com", "123"),
    ("123685.cn", "123"),
    ("123865.com", "123"),
    ("123865.cn", "123"),
    ("123864.com", "123"),
    ("123864.cn", "123"),
    ("123912.com", "123"),
    ("123912.cn", "123"),
    ("123952.com", "123"),
    ("123952.cn", "123"),
    ("123592.com", "123"),
    ("123592.cn", "123"),
    ("123565.com", "123"),
    ("123565.cn", "123"),
    ("123242.com", "123"),
    ("123242.cn", "123"),
    ("alipan.com", "aliyun"),
    ("alipan.cn", "aliyun"),
    ("aliyundrive.com", "aliyun"),
    ("aliyundrive.cn", "aliyun"),
    ("cloud.189.cn", "cloud189"),
    ("content.21cn.com", "cloud189"),
    ("caiyun.139.com", "cloud139"),
    ("yun.139.com", "cloud139"),
    ("mcloud.139.com", "cloud139"),
    ("pan.baidu.com", "baidu"),
    ("yun.baidu.com", "baidu"),
    ("pan.xunlei.com", "xunlei"),
    ("guangya", "guangya"),
)

_DRIVE_ALIAS_MAP = {
    "ali": "aliyun",
    "alipan": "aliyun",
    "aliyundrive": "aliyun",
    "189": "cloud189",
    "tianyi": "cloud189",
    "139": "cloud139",
    "caiyun": "cloud139",
    "mobile": "cloud139",
    "123pan": "123",
    "baidupan": "baidu",
    "bd": "baidu",
    "xl": "xunlei",
    "gy": "guangya",
}


def _canonical_drive(raw: str | None) -> str:
    s = str(raw or "").strip().lower()
    return _DRIVE_ALIAS_MAP.get(s, s)


def _detect_drive_from_host(host: str, hint: str | None = None) -> str:
    h = host.lower().strip()
    for suffix, dt in _HOST_DRIVE_MAP:
        if h == suffix or h.endswith("." + suffix) or (suffix == "guangya" and "guangya" in h):
            return dt
    return _canonical_drive(hint)


def _clean_subdir_fid(raw: str | None, *, from_list_share: bool = False, drive_type: str = "") -> str:
    s = unquote(str(raw or "")).strip().strip("/")
    if not s or s.lower() in _ROOT_FID_TOKENS:
        return ""
    if "/" in s:
        parts = [p.strip() for p in s.split("/") if p.strip()]
        if not parts:
            return ""
        if from_list_share or parts[0].lower() in ("list", "share", "folder"):
            s = parts[-1]
        else:
            s = "/".join(parts)
    if from_list_share and "-" in s:
        m_lbl = _QUARK_UC_FID_LABEL_RE.match(s)
        if m_lbl:
            fid_part, label_part = m_lbl.group(1), m_lbl.group(2)
            # 夸克/UC `<fid>-<目录显示名>` 统一剥离显示名后缀；非 ASCII 显示名或 32 位十六进制 fid 亦剥离
            if drive_type in ("quark", "uc") or any(ord(ch) > 127 or ch.isspace() for ch in label_part) or len(fid_part) == 32:
                s = fid_part
    return "" if s.lower() in _ROOT_FID_TOKENS else s


def _first_param(qs: dict[str, list[str]], keys: tuple[str, ...]) -> str:
    lower_map = {k.lower(): v for k, v in qs.items()}
    for key in keys:
        vals = lower_map.get(key.lower())
        if vals:
            val = str(vals[0] or "").strip()
            if val:
                return val
    return ""


def _parse_fragment_query(fragment: str) -> tuple[str, dict[str, list[str]]]:
    frag = str(fragment or "").strip()
    if "?" in frag:
        fpath, fq = frag.split("?", 1)
        return fpath, parse_qs(fq, keep_blank_values=False)
    return frag, {}


_EXTRACT_CODE_INLINE_RE = re.compile(
    r"(?:提取码|访问码|密码|口令|pwd|passcode|password)\s*[:：=]?\s*([A-Za-z0-9]{4,8})",
    re.IGNORECASE,
)
# v3.2.0: 匹配直接粘连在 URL 尾部/参数值上的中文或百分号编码访问码（含前导 %20/+、全半角圆/方/六角括号）
_GLUED_PASSCODE_IN_URL_RE = re.compile(
    r"(?:%20|\+)*"
    r"(?:%EF%BC%88|%28|%E3%80%90|%5B|[（(\[【])?"
    r"(?:%20|\+)*"
    r"(?:%E8%AE%BF%E9%97%AE%E7%A0%81|%E6%8F%90%E5%8F%96%E7%A0%81|%E5%AF%86%E7%A0%81|%E5%8F%A3%E4%BB%A4|访问码|提取码|密码|口令)"
    r"(?:%EF%BC%9A|%3A|%3D|%20|\+|[：:=\s])*"
    r"([A-Za-z0-9]{4,8})"
    r"(?:%20|\+)*"
    r"(?:%EF%BC%89|%29|%E3%80%91|%5D|[)）\]】])?",
    re.IGNORECASE,
)
_HTTP_URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"'<>《》「」【】（）()，,；;！!]+", re.IGNORECASE)
_HAS_QUERY_PWD_RE = re.compile(r"(?:[?&](?:pwd|password|passcode|passwd|accesscode|receive_code)=)", re.IGNORECASE)


def _detach_glued_passcode_from_url(url: str) -> tuple[str, str]:
    """拆离直接粘在 URL 路径或查询值尾部的中文/URL 编码「（访问码：xxxx）」「（提取码：xxxx）」。"""
    m = _GLUED_PASSCODE_IN_URL_RE.search(url)
    if not m:
        return url, ""
    cand = str(m.group(1) or "").strip()
    cleaned = (url[: m.start()] + url[m.end() :]).rstrip("?&")
    cleaned = re.sub(r"\?&+", "?", cleaned)
    cleaned = re.sub(r"&{2,}", "&", cleaned)
    if cand and not re.fullmatch(r"(?:19|20)\d{2}", cand) and not re.fullmatch(r"\d{3,4}p", cand, re.I):
        return cleaned, cand
    return cleaned, ""


def extract_share_url_from_text(raw_text: str | None) -> str:
    """从网盘官方复制的整段分享文案中抽取纯净链接，并将周边或尾部粘连的「提取码/访问码/密码/口令」合入 URL query。"""
    text = html.unescape(str(raw_text or "").strip())
    if not text or text.lower().startswith(("magnet:", "ed2k:")):
        return text
    if not re.search(r"\s", text) and text.lower().startswith(("http://", "https://")):
        cleaned, glued_pwd = _detach_glued_passcode_from_url(text)
        if glued_pwd:
            if not _HAS_QUERY_PWD_RE.search(cleaned):
                before_hash, hash_sep, frag = cleaned.partition("#")
                sep = "&" if "?" in before_hash else "?"
                return f"{before_hash}{sep}pwd={glued_pwd}{hash_sep}{frag}"
            return cleaned
        return text
    m_url = _HTTP_URL_IN_TEXT_RE.search(text)
    if not m_url:
        return text
    url = m_url.group(0).rstrip(".,;!?）)】]>\"'，。；：:")
    url, glued_pwd = _detach_glued_passcode_from_url(url)
    tail = text[m_url.end():]
    head = text[:m_url.start()]
    pwd = glued_pwd
    if not pwd:
        for chunk in (tail, head):
            if not chunk:
                continue
            m_pwd = _EXTRACT_CODE_INLINE_RE.search(chunk)
            if m_pwd:
                cand = str(m_pwd.group(1) or "").strip()
                if cand and not re.fullmatch(r"(?:19|20)\d{2}", cand) and not re.fullmatch(r"\d{3,4}p", cand, re.I):
                    pwd = cand
                    break
    if pwd and not _HAS_QUERY_PWD_RE.search(url) and not extract_passcode_from_url_parts(url):
        before_hash, hash_sep, frag = url.partition("#")
        sep = "&" if "?" in before_hash else "?"
        url = f"{before_hash}{sep}pwd={pwd}{hash_sep}{frag}"
    return url


def sanitize_share_url(raw_url: str | None) -> str:
    """规范化搜索源/文本提取到的分享链接：支持整段分享文案抽取、还原 HTML 实体（如 &amp;#）、剥离尾部噪声标点与悬空 &/#。"""
    text = extract_share_url_from_text(raw_url)
    if not text:
        return ""
    text = text.rstrip(".,;!?）)】]>\"'")
    if not text or text.lower().startswith("magnet:"):
        return text
    parsed = urlparse(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return text
    clean_query = (parsed.query or "").rstrip("&")
    clean_frag = parsed.fragment or ""
    # 清理类似 `https://115cdn.com/s/xxx?password=u353&amp;#...` 还原后的尾部空 `#` 或重复锚点噪声
    # 严禁误伤天翼 `#/t/...`/`#/s/...`、移动 `#/w/...`/`#/m/...`/`#/s/...`/`#/share/...` 及 21cn `#...?shareCode=` 必填路由
    _keep_frag = (
        clean_frag.startswith(("/list/share/", "/t/", "/s/", "/w/", "/m/", "/share/"))
        or any(k in clean_frag.lower() for k in ("list/share", "fid=", "folder", "sharecode="))
    )
    if clean_frag and not _keep_frag:
        low_q = clean_query.lower()
        has_q_pwd = any(k in low_q for k in ("password=", "pwd=", "passcode="))
        if has_q_pwd:
            clean_frag = ""
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, clean_query, clean_frag))


def extract_passcode_from_url_parts(query: str, fragment: str = "") -> str:
    """从 URL 的 query/fragment 提取提取码，兼容 `?pwd=`、`?password=` 及 `?提取码:XXXX` / `?提取码%EF%BC%9AXXXX`。"""
    for raw_part in (query, fragment):
        if not raw_part:
            continue
        decoded = unquote(html.unescape(str(raw_part)))
        m = _EXTRACT_CODE_INLINE_RE.search(decoded)
        if m:
            return str(m.group(1) or "").strip()
    return ""


def normalize_share_identity(url: str, drive_type: str | None = None) -> tuple[str, str, str, str] | None:
    """规范化分享链接为 `(drive_type, share_code, subdir_fid, pwd)`。

    - 剥离 `entry`/`from`/`utm_*` 等噪声查询参数与裸锚点（`#`、`#/`、`#/list/share`）；
    - 严格保留非根子目录 `subdir_fid`（如 `#/list/share/<fid>`、`?fid=<fid>`、`/folder/<fid>`）；
    - 磁力链统一将 32 位 base32 / 40 位 hex BTIH 归一化为 40 位小写十六进制。
    """
    raw = sanitize_share_url(url)
    if not raw:
        return None
    if raw.lower().startswith("magnet:"):
        m = _MAGNET_BTIH_RE.search(raw)
        if not m:
            return None
        btih = m.group(1).strip()
        if _HEX40_RE.match(btih):
            norm_hash = btih.lower()
        elif _BASE32_32_RE.match(btih.upper()):
            try:
                norm_hash = base64.b32decode(btih.upper()).hex().lower()
            except Exception:
                norm_hash = btih.lower()
        else:
            norm_hash = btih
        return ("magnet", norm_hash, "", "")

    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None

    dt = _detect_drive_from_host(parsed.hostname or "", hint=drive_type)
    if not dt:
        return None

    path = parsed.path or ""
    qs = parse_qs(parsed.query or "", keep_blank_values=False)
    frag_path, frag_qs = _parse_fragment_query(parsed.fragment or "")

    share_code = ""
    subdir_fid = ""
    pwd = _first_param(qs, ("pwd", "password", "passcode", "receive_code", "accesscode", "sharepwd", "passwd"))
    if not pwd:
        pwd = _first_param(frag_qs, ("pwd", "password", "passcode", "receive_code", "accesscode", "sharepwd", "passwd"))
    if not pwd:
        pwd = extract_passcode_from_url_parts(parsed.query or "", parsed.fragment or "")
    if not pwd and dt in ("115", "baidu", "cloud189") and re.fullmatch(r"[A-Za-z0-9]{4,8}", frag_path):
        pwd = frag_path

    if dt == "aliyun":
        m_folder = _ALIYUN_FOLDER_RE.search(path)
        if m_folder:
            share_code = m_folder.group(1)
            subdir_fid = _clean_subdir_fid(m_folder.group(2))
        else:
            m_s = _ALIYUN_SHARE_RE.search(path)
            if m_s:
                share_code = m_s.group(1)
    elif dt == "cloud189":
        m_t = _CLOUD189_T_RE.search(path) or _CLOUD189_T_RE.search(frag_path)
        if m_t:
            share_code = m_t.group(1)
            if not pwd:
                cand_c = _first_param(qs, ("code",)) or _first_param(frag_qs, ("code",))
                if cand_c and re.fullmatch(r"[A-Za-z0-9]{4,8}", cand_c):
                    pwd = cand_c
        else:
            share_code = _first_param(qs, ("code", "sharecode")) or _first_param(frag_qs, ("code", "sharecode"))
        subdir_fid = _clean_subdir_fid(
            _first_param(qs, ("fid", "folderid", "fileid")) or _first_param(frag_qs, ("fid", "folderid", "fileid"))
        )
    elif dt == "cloud139":
        m_wi = _CLOUD139_WI_RE.search(path) or _CLOUD139_WI_RE.search(frag_path)
        if m_wi:
            share_code = m_wi.group(1)
        else:
            share_code = _first_param(qs, ("linkid", "code")) or _first_param(frag_qs, ("linkid", "code"))
            if not share_code and path.rstrip("/").endswith("/m/i") and parsed.query:
                first_tok = parsed.query.split("&", 1)[0].strip()
                if first_tok and "=" not in first_tok:
                    share_code = first_tok
            if not share_code and frag_path.rstrip("/").endswith("/m/i") and "?" in (parsed.fragment or ""):
                first_ftok = (parsed.fragment or "").split("?", 1)[1].split("&", 1)[0].strip()
                if first_ftok and "=" not in first_ftok:
                    share_code = first_ftok
        subdir_fid = _clean_subdir_fid(_first_param(qs, ("fid", "catalogid")) or _first_param(frag_qs, ("fid", "catalogid")))
    elif dt == "baidu":
        m_s = _SHARE_CODE_S_RE.search(path)
        if m_s:
            share_code = m_s.group(1)
            if share_code.startswith("1") and len(share_code) > 6:
                share_code = share_code[1:]
        else:
            share_code = _first_param(qs, ("surl",))
        subdir_fid = _clean_subdir_fid(_first_param(qs, ("path", "dir", "fid", "pid")) or _first_param(frag_qs, ("path", "dir", "fid", "pid")))
    elif dt == "guangya":
        if not pwd:
            pwd = _first_param(qs, ("code",)) or _first_param(frag_qs, ("code",))
        share_code = _first_param(qs, ("shareid", "share_id", "id", "sid")) or _first_param(frag_qs, ("shareid", "share_id", "id", "sid"))
        if not share_code:
            m_gy = re.search(r"/(?:share|s|link|download)/([A-Za-z0-9_-]{3,128})", path, re.IGNORECASE)
            if m_gy:
                share_code = m_gy.group(1)
        subdir_fid = _clean_subdir_fid(_first_param(qs, ("parentid", "parent_id", "pdir_fid", "fid", "fileid")) or _first_param(frag_qs, ("parentid", "parent_id", "pdir_fid", "fid", "fileid")))
        if not subdir_fid and frag_path:
            m_gy_f = re.search(r"(?:^|/)share/([A-Za-z0-9_-]{2,128})", frag_path, re.IGNORECASE)
            if m_gy_f:
                subdir_fid = _clean_subdir_fid(m_gy_f.group(1))
    else:
        m_s = _SHARE_CODE_S_RE.search(path)
        if m_s:
            share_code = m_s.group(1)
            if dt == "123" and share_code.lower().endswith(".html"):
                share_code = share_code[:-5]

    if not share_code:
        return None

    # 通用 `#/list/share/<subdir_fid>` 及显式 query fid 提取
    if not subdir_fid:
        m_ls = _LIST_SHARE_FID_RE.search(frag_path)
        if m_ls:
            subdir_fid = _clean_subdir_fid(m_ls.group(1), from_list_share=True, drive_type=dt)
    if not subdir_fid:
        subdir_fid = _clean_subdir_fid(
            _first_param(qs, ("fid", "cid", "parentfileid", "parent_id"))
            or _first_param(frag_qs, ("fid", "cid", "parentfileid", "parent_id"))
        )

    return (dt, share_code, subdir_fid, pwd)


_QUARK_PATH_SEG_RE = re.compile(r"/(\w{32})-?([^/?#]+)?")
_BARE_LINK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_SCHEMELESS_DRIVE_HOST_RE = re.compile(
    r"(?:(?:yun|caiyun|mcloud)\.139\.com|(?:[a-z0-9-]+\.)?cloud\.189\.cn|content\.21cn\.com|(?:www\.|app\.)?(?:guangyapan\.com|guangya\.cn))[^\s\"'<>《》「」【】（）()，,；;！!]*",
    re.IGNORECASE,
)


def extract_share_url_for_adapter(
    url: str | None,
    *,
    drive_type: str,
    default_pdir_fid: Any = "0",
    include_quark_paths: bool = False,
    baidu_keep_leading_one: bool = False,
    pdir_fid_as_int: bool = False,
    allow_bare_code: bool = False,
) -> tuple[str | None, str, Any, list[dict[str, str]]]:
    """单一真相源适配器桥接：供全 10 盘 `extract_url()` 统一复用 `sanitize_share_url` + `normalize_share_identity`。

    统一收口 query + fragment + 大小写无关密码键 + 整段文案/编码括号粘连，消除适配器各自手写正则漂移。
    """
    raw = str(url or "").strip()
    if not raw:
        return None, "", default_pdir_fid, []

    canon_dt = _canonical_drive(drive_type)
    if allow_bare_code and "/" not in raw and _BARE_LINK_ID_RE.fullmatch(raw):
        return raw, "", default_pdir_fid, []

    candidate = raw
    if not re.search(r"https?://", candidate, re.IGNORECASE):
        m_host = _SCHEMELESS_DRIVE_HOST_RE.search(candidate)
        if m_host:
            candidate = candidate[: m_host.start()] + "https://" + candidate[m_host.start() :]

    clean_url = sanitize_share_url(candidate)
    ident = normalize_share_identity(clean_url, drive_type=canon_dt)
    if not ident:
        return None, "", default_pdir_fid, []

    _, share_code, subdir_fid, passcode = ident
    if baidu_keep_leading_one and canon_dt == "baidu" and share_code:
        if len(share_code) >= 6 or "surl=" in clean_url.lower():
            share_code = f"1{share_code}"

    pdir_fid: Any = subdir_fid if subdir_fid else default_pdir_fid
    if pdir_fid_as_int:
        if isinstance(pdir_fid, str) and pdir_fid.isdigit():
            pdir_fid = int(pdir_fid)
        elif not isinstance(pdir_fid, int):
            pdir_fid = default_pdir_fid

    paths: list[dict[str, str]] = []
    if include_quark_paths:
        for fid_m, name_m in _QUARK_PATH_SEG_RE.findall(clean_url):
            name_clean = unquote(name_m).replace("*101", "-") if name_m else ""
            paths.append({"fid": fid_m, "name": name_clean})
        if (pdir_fid in (0, "0", "", None) or pdir_fid == default_pdir_fid) and paths:
            pdir_fid = paths[-1]["fid"]

    return (share_code or None), passcode, pdir_fid, paths


def _merge_item_metadata(target: dict[str, Any], incoming: dict[str, Any], *, prefer_incoming_url: bool) -> None:
    sources = list(target.get("merged_sources") or [])
    for src_val in (target.get("source"), incoming.get("source")):
        s = str(src_val or "").strip()
        if s and s not in sources:
            sources.append(s)
    if sources:
        target["merged_sources"] = sources

    if prefer_incoming_url and str(incoming.get("shareurl") or "").strip():
        target["shareurl"] = str(incoming.get("shareurl") or "").strip()

    inc_dt = str(incoming.get("datetime") or "").strip()
    cur_dt = str(target.get("datetime") or "").strip()
    if inc_dt and (not cur_dt or inc_dt > cur_dt):
        target["datetime"] = inc_dt

    inc_name = str(incoming.get("taskname") or "").strip()
    cur_name = str(target.get("taskname") or "").strip()
    if len(inc_name) > len(cur_name):
        target["taskname"] = inc_name

    inc_content = str(incoming.get("content") or "").strip()
    cur_content = str(target.get("content") or "").strip()
    if len(inc_content) > len(cur_content):
        target["content"] = inc_content


def dedupe_search_results(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 `(drive_type, share_code, subdir_fid)` 规范化去重合并多来源结果。

    - 同 `(drive_type, share_code, subdir_fid)`：一有 pwd 一无 pwd 合并并保留带 pwd 的 URL；
      两条带不同非空 pwd 分别保留绝不误合并；
    - 合并时汇总 `merged_sources` 并保留较新 `datetime` 与更完整标题。
    """
    sorted_items = sorted(
        (dict(x) for x in (items or []) if isinstance(x, dict)),
        key=lambda x: str(x.get("datetime") or ""),
        reverse=True,
    )
    results: list[dict[str, Any]] = []
    # base_key -> list of (pwd, item_ref)
    by_base: dict[tuple[str, str, str], list[tuple[str, dict[str, Any]]]] = {}
    fallback_urls: set[str] = set()

    for item in sorted_items:
        url = str(item.get("shareurl") or "").strip()
        if not url:
            continue
        item["shareurl"] = url
        src = str(item.get("source") or "").strip()
        if src:
            item["merged_sources"] = [src]
        ident = normalize_share_identity(url, drive_type=str(item.get("drive_type") or item.get("type") or ""))
        if ident is None:
            if url in fallback_urls:
                continue
            fallback_urls.add(url)
            results.append(item)
            continue

        dt, code, subdir_fid, pwd = ident
        base_key = (dt, code, subdir_fid)
        bucket = by_base.setdefault(base_key, [])

        matched_idx: int | None = None
        for idx, (ex_pwd, _ex_item) in enumerate(bucket):
            if ex_pwd == pwd or (not ex_pwd) or (not pwd):
                # 同 pwd 或其中一方缺 pwd 时允许合并；不同非空 pwd 不合并
                if ex_pwd and pwd and ex_pwd != pwd:
                    continue
                matched_idx = idx
                break

        if matched_idx is None:
            bucket.append((pwd, item))
            results.append(item)
        else:
            ex_pwd, ex_item = bucket[matched_idx]
            prefer_incoming = bool(pwd and not ex_pwd)
            _merge_item_metadata(ex_item, item, prefer_incoming_url=prefer_incoming)
            if prefer_incoming:
                bucket[matched_idx] = (pwd, ex_item)

    return results


def _parse_cn_or_int_season(token: str) -> int | None:
    t = str(token or "").strip()
    if t.isdigit():
        val = int(t)
        return val if 1 <= val <= 50 else None
    if t in _CN_DIGIT_MAP:
        return _CN_DIGIT_MAP[t]
    if t.startswith("十") and len(t) == 2 and t[1] in _CN_DIGIT_MAP:
        return 10 + _CN_DIGIT_MAP[t[1]]
    return None


def _parse_datetime_utc(raw: str | None) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    norm = s.replace("Z", "+00:00").replace("/", "-")
    for candidate in (norm, norm[:19], norm[:10]):
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError as exc:
            logger.debug("resource_share_identity skip datetime candidate=%r: %s", candidate, exc)
            continue
    return None


def compute_suggestion_rank_score(
    item: dict[str, Any],
    *,
    target_season: int | None = None,
    now_utc: datetime | None = None,
) -> tuple[int, str, str]:
    """计算搜索条目的透明综合排序分（0–1000）与展示标签 `(rank_score, quality_label, episode_hint)`。"""
    title = str(item.get("taskname") or "").strip()
    content = str(item.get("content") or "").strip()
    combined = f"{title} {content}".strip()

    # 1. 画质分（0-400）
    qinfo = parse_media_quality(title or content, context_hint=content if title else None)
    rank_to_score = {0: 0, 1: 80, 2: 140, 3: 240, 4: 340, 5: 375}
    quality_score = rank_to_score.get(int(qinfo.rank), 80)
    if qinfo.is_cam_ts:
        quality_score = 0
    elif qinfo.rank >= 3:
        if qinfo.has_dv and qinfo.has_hdr:
            quality_score = min(400, quality_score + 40)
        elif qinfo.has_dv or qinfo.has_hdr:
            quality_score = min(400, quality_score + 25)
    quality_label = ""
    if qinfo.label and qinfo.label != "unknown":
        quality_label = qinfo.label
        if qinfo.has_dv and qinfo.has_hdr:
            quality_label += " DV/HDR"
        elif qinfo.has_dv:
            quality_label += " DV"
        elif qinfo.has_hdr:
            quality_label += " HDR"

    # 2. 集数与季覆盖分（0-350）
    parsed = parse_media_path(title or content, treat_as_path=False)
    detected_season = parsed.season
    if detected_season is None:
        m_cn = _CN_SEASON_RE.search(combined)
        if m_cn:
            detected_season = _parse_cn_or_int_season(m_cn.group(1))

    ep_score = 30
    episode_hint = ""
    m_full = _FULL_SERIES_RE.search(combined)
    m_upd = _UPDATED_TO_EP_RE.search(combined)
    m_rng = _EP_RANGE_RE.search(combined)

    if m_full:
        ep_score = 210
        cnt = m_full.group(1)
        episode_hint = f"全{cnt}集" if cnt else "全集"
    elif m_upd:
        ep_num = int(m_upd.group(1))
        ep_score = min(220, 100 + min(120, ep_num * 3))
        episode_hint = f"更至{ep_num}集"
    elif m_rng:
        e1, e2 = int(m_rng.group(1)), int(m_rng.group(2))
        ep_score = min(220, 100 + min(120, max(e1, e2) * 3))
        episode_hint = f"E{e1:02d}-E{e2:02d}"
    elif parsed.ep_end is not None and parsed.ep_start is not None and parsed.ep_end > parsed.ep_start:
        ep_score = min(220, 100 + min(120, parsed.ep_end * 3))
        episode_hint = f"E{parsed.ep_start:02d}-E{parsed.ep_end:02d}"
    elif parsed.ep_start is not None:
        ep_score = min(180, 80 + min(100, parsed.ep_start * 2))
        episode_hint = f"E{parsed.ep_start:02d}"

    if detected_season is not None and episode_hint:
        episode_hint = f"S{detected_season:02d} {episode_hint}"
    elif detected_season is not None:
        episode_hint = f"S{detected_season:02d}"

    if target_season is not None and target_season > 0:
        if detected_season == target_season:
            ep_score += 120
        elif detected_season is not None and detected_season != target_season:
            ep_score -= 80

    ep_score = max(0, min(350, ep_score))

    # 3. 时效新鲜度分（0-150）
    ref_now = now_utc or datetime.now(timezone.utc)
    dt_val = _parse_datetime_utc(str(item.get("datetime") or ""))
    if dt_val is None:
        fresh_score = 10
    else:
        age_days = max(0.0, (ref_now - dt_val).total_seconds() / 86400.0)
        if age_days <= 7.0:
            fresh_score = 150
        elif age_days <= 30.0:
            fresh_score = 100
        elif age_days <= 180.0:
            fresh_score = 50
        else:
            fresh_score = 10

    # 4. 预告/花絮/样片惩罚（-200）与非精确相关标题降权（-220，保证精确同剧永远高于衍生/续作）
    penalty = 0
    if _TRAILER_NOISE_RE.search(combined) and not m_full and not m_upd and not m_rng:
        penalty += 200
    if str(item.get("title_match_tier") or "").strip().lower() == "related":
        penalty += 220

    total = max(0, min(1000, quality_score + ep_score + fresh_score - penalty))
    return (total, quality_label, episode_hint)


_RELATED_SHORT_TITLE_TAIL_RE = re.compile(
    r"^(?:"
    r"\d{1,2}(?:[\u4e00-\u9fff]{1,6})?"
    r"|(?:ii|iii|iv|v|vi|vii|viii|ix|x)"
    r"|之[\u4e00-\u9fff0-9a-z]{1,10}"
    r"|[\u4e00-\u9fff]{0,4}(?:季|篇|部)"
    r"|[\u4e00-\u9fff]{0,4}(?:番外|特别篇|特辑|大电影|电影版|剧场版|动画版?|真人版|前传|后传|外传|续集|重[制置]版)"
    r")$",
    re.IGNORECASE,
)


def _compact_title_token(val: str) -> str:
    return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", str(val or ""))).lower()


def _is_series_related_compact(nk: str, sc: str) -> bool:
    """判定紧凑标题是否属同系列续作/分篇（严防短片名前后缀串剧，如 大侦探→大侦探波洛/民国大侦探、奔跑吧→奔跑吧医生）。"""
    if not nk or not sc or len(nk) < 2:
        return False
    if sc.startswith(nk):
        tail = sc[len(nk) :]
        if not tail:
            return True
        if len(nk) >= 4:
            return True
        return bool(_RELATED_SHORT_TITLE_TAIL_RE.match(tail))
    if len(sc) >= 4 and nk.startswith(sc):
        return bool(_RELATED_SHORT_TITLE_TAIL_RE.match(nk[len(sc) :]))
    return False


def filter_and_annotate_suggestions_by_title(
    items: list[dict[str, Any]],
    *,
    keyword: str,
    match_names: Iterable[str] | None = None,
    tmdb_id: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """用 title_match 过滤 tg_user/PanSou 等全文检索混入的完全无关异剧，并区分 exact / related 梯度。

    - Tier 1 (`exact`): `title_match_score >= 0.85` 或条目携带精确匹配的 `tmdb_id`；
    - Tier 2 (`related`): 系列/副标题前缀相关（如搜「唐朝诡事录」保留「唐朝诡事录之西行」）或高相似度 `>= 0.60`，排名低于 Tier 1；
    - 其余标题无关的全文噪声（如搜「三体」混入《风生水起》《星期三》《任贤齐》，搜「藏海传」混入《幻想水浒传》）直接过滤。
    """
    from app.services.title_match import parse_title, title_match_score

    names: list[str] = []
    seen_names: set[str] = set()
    for raw in [keyword, *(match_names or ())]:
        s = str(raw or "").strip()
        if s and s.lower() not in seen_names:
            seen_names.add(s.lower())
            names.append(s)

    target_compacts: list[str] = []
    for n in names:
        parsed_n = parse_title(n)
        for sub in (parsed_n.subjects or (n,)):
            c = _compact_title_token(sub)
            if len(c) >= 2 and c not in target_compacts:
                target_compacts.append(c)
        c_raw = _compact_title_token(n)
        if len(c_raw) >= 2 and c_raw not in target_compacts:
            target_compacts.append(c_raw)

    if not target_compacts:
        return list(items), 0

    kept: list[dict[str, Any]] = []
    removed = 0
    tid_int = int(tmdb_id) if (tmdb_id is not None and int(tmdb_id) > 0) else None

    for item in items:
        if not isinstance(item, dict):
            continue
        item_tid = item.get("tmdb_id") or item.get("tmdbId")
        if tid_int is not None and item_tid is not None:
            try:
                if int(item_tid) == tid_int:
                    item["title_match_tier"] = "exact"
                    item["title_match_score"] = 1.0
                    kept.append(item)
                    continue
            except (TypeError, ValueError) as exc:
                logger.debug("filter_and_annotate_suggestions skip non-int tmdb_id=%r: %s", item_tid, exc)

        title = str(item.get("taskname") or "").strip()
        if not title:
            removed += 1
            continue

        score = title_match_score(title, names)
        if score >= 0.85:
            item["title_match_tier"] = "exact"
            item["title_match_score"] = round(score, 3)
            kept.append(item)
            continue

        parsed_t = parse_title(title)
        sub_compacts = [_compact_title_token(s) for s in (parsed_t.subjects or (title,))]
        sub_compacts = [c for c in sub_compacts if c]
        is_related = score >= 0.60
        if not is_related and sub_compacts:
            for nk in target_compacts:
                if any(_is_series_related_compact(nk, sc) for sc in sub_compacts):
                    is_related = True
                    break

        if is_related:
            item["title_match_tier"] = "related"
            item["title_match_score"] = round(score, 3)
            kept.append(item)
        else:
            removed += 1

    return kept, removed


def collect_tmdb_suggestion_match_names(
    open_db: Any,
    *,
    keyword: str,
    tmdb_id: int | None,
    media_type: str | None,
) -> list[str]:
    """基于本地 TMDBMediaCache 补齐中英别名（0 外网请求），避免合法英文/原名候选被标题清洗误杀。"""
    names: list[str] = [keyword] if keyword else []
    if not tmdb_id or int(tmdb_id) <= 0:
        return names
    try:
        from app.models.tmdb_media_cache import TMDBMediaCache

        with open_db() as tdb:
            stmt = select(TMDBMediaCache).where(TMDBMediaCache.tmdb_id == int(tmdb_id))
            if media_type in ("tv", "movie"):
                stmt = stmt.where(TMDBMediaCache.media_type == media_type)
            row = tdb.execute(stmt).scalars().first()
            if row is None:
                return names
            for attr_val in (getattr(row, "display_title", None), getattr(row, "original_title", None)):
                v = str(attr_val or "").strip()
                if v and v not in names:
                    names.append(v)
            raw_payload = getattr(row, "payload_json", None)
            if not raw_payload:
                return names
            detail = json.loads(raw_payload) if isinstance(raw_payload, str) else {}
            if not isinstance(detail, dict):
                return names
            for k in ("title", "name", "original_title", "original_name"):
                v = str(detail.get(k) or "").strip()
                if v and v not in names:
                    names.append(v)
            alt = detail.get("alternative_titles") or detail.get("aliases") or []
            if isinstance(alt, dict):
                alt = alt.get("titles") or alt.get("results") or []
            if isinstance(alt, list):
                for entry in alt[:12]:
                    val = str(entry.get("title") or entry.get("name") or "") if isinstance(entry, dict) else str(entry or "")
                    val = val.strip()
                    if val and val not in names:
                        names.append(val)
    except Exception as exc:
        logger.debug("collect suggestion tmdb aliases skipped tmdb_id=%s err=%s", tmdb_id, exc)
    return names


def apply_suggestion_title_filter(
    items: list[dict[str, Any]],
    *,
    open_db: Any,
    keyword: str,
    tmdb_id: int | None,
    media_type: str | None,
    message: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    if not items:
        return items, message
    names = collect_tmdb_suggestion_match_names(open_db, keyword=keyword, tmdb_id=tmdb_id, media_type=media_type)
    kept, removed = filter_and_annotate_suggestions_by_title(items, keyword=keyword, match_names=names, tmdb_id=tmdb_id)
    if removed > 0:
        extra_t = f"已过滤不相关标题：{removed}"
        message = f"{message}; {extra_t}" if message else extra_t
    return kept, message


def score_and_annotate_suggestions(
    items: list[dict[str, Any]],
    *,
    target_season: int | None = None,
) -> list[dict[str, Any]]:
    now_utc = datetime.now(timezone.utc)
    for item in items:
        score, q_label, ep_hint = compute_suggestion_rank_score(item, target_season=target_season, now_utc=now_utc)
        item["rank_score"] = score
        if q_label:
            item["quality_label"] = q_label
        if ep_hint:
            item["episode_hint"] = ep_hint
    return items


def boost_juying_tmdb_matches(movies: list[Any], tmdb_id: Any) -> list[Any]:
    """聚影本地 TMDB 提权：单次响应内把 `tmdb_id` 精确命中项排到最前（0 额外配额/请求）。"""
    if not isinstance(movies, list) or len(movies) <= 1:
        return movies if isinstance(movies, list) else []
    try:
        tid = int(tmdb_id or 0)
    except (TypeError, ValueError):
        return movies
    if tid <= 0:
        return movies
    matched: list[Any] = []
    others: list[Any] = []
    for mv in movies:
        if isinstance(mv, dict):
            try:
                mv_tid = int(mv.get("tmdb_id") or mv.get("tmdbId") or 0)
            except (TypeError, ValueError):
                mv_tid = 0
            if mv_tid == tid:
                matched.append(mv)
                continue
        others.append(mv)
    return matched + others


def build_re0_openapi_params(keyword: str, deep: int, cfg: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    """构造 RE0 OpenAPI 查询参数；若配置透传 `_tmdb_id` 则附带 `tmdb_id`/`media_type`。"""
    params: dict[str, Any] = {"q": keyword, "query": keyword, "page": 1, "page_size": 20 if deep else 10}
    has_tmdb = False
    c = cfg or {}
    try:
        tid = int(c.get("_tmdb_id") or 0)
    except (TypeError, ValueError):
        tid = 0
    if tid > 0:
        params["tmdb_id"] = tid
        has_tmdb = True
        mt = str(c.get("_media_type") or "").strip().lower()
        if mt in ("tv", "movie"):
            params["media_type"] = mt
    return params, has_tmdb


def prioritize_re0_detail_paths(
    html_search: str,
    detail_paths: list[str],
    *,
    tmdb_id: Any = None,
    keyword: str = "",
) -> list[str]:
    """RE0 Cookie 网页检索模式优先挑选附近包含目标 `tmdb_id` 或精确片名的详情链接。"""
    if not detail_paths or len(detail_paths) <= 1:
        return detail_paths
    tid_str = ""
    try:
        tid_val = int(tmdb_id or 0)
        if tid_val > 0:
            tid_str = str(tid_val)
    except (TypeError, ValueError):
        tid_str = ""
    kw_low = str(keyword or "").strip().lower()
    html_low = str(html_search or "").lower()

    def _score_path(dp: str) -> tuple[int, int]:
        pos = html_low.find(dp.lower())
        if pos < 0:
            return (0, 0)
        start = html_low.rfind("<a", max(0, pos - 120), pos)
        if start < 0:
            start = max(0, pos - 60)
        end_tag = html_low.find("</a>", pos + len(dp))
        next_a = html_low.find("<a", pos + len(dp))
        candidates = [p for p in (end_tag + 4 if end_tag >= 0 else -1, next_a) if p > pos]
        end = min(candidates) if candidates else min(len(html_low), pos + len(dp) + 160)
        win = html_low[start:end]
        s_tmdb = 1 if (tid_str and tid_str in win) else 0
        s_kw = 1 if (kw_low and len(kw_low) >= 2 and kw_low in win) else 0
        return (s_tmdb, s_kw)

    scored = sorted(enumerate(detail_paths), key=lambda pair: (_score_path(pair[1]), -pair[0]), reverse=True)
    return [dp for _idx, dp in scored]


def _parse_task_extra(task: Any) -> dict[str, Any]:
    raw = getattr(task, "extra_json", None)
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except (TypeError, ValueError) as exc:
            logger.debug("resource_share_identity skip malformed extra_json: %s", exc)
    return {}


def derive_target_season_for_task(
    db: Session,
    task: Any,
    *,
    tmdb_detail: dict[str, Any] | None = None,
) -> int | None:
    """推导追剧任务当前目标季号（严禁访问不存在的 `task.season` 列）。"""
    extra = _parse_task_extra(task)
    for key in ("target_season", "season", "only_after_season"):
        val = extra.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                iv = int(val)
                if iv > 0:
                    return iv
            except (TypeError, ValueError) as exc:
                logger.debug("resource_share_identity skip non-int season key=%s: %s", key, exc)
                continue

    task_id = int(getattr(task, "id", 0) or 0)
    max_season: int | None = None
    max_ep: int = 0
    if task_id > 0:
        try:
            row = db.execute(
                select(
                    DramaEpisodeProgressIndex.season,
                    func.max(DramaEpisodeProgressIndex.episode),
                )
                .where(DramaEpisodeProgressIndex.task_id == task_id)
                .group_by(DramaEpisodeProgressIndex.season)
                .order_by(DramaEpisodeProgressIndex.season.desc())
                .limit(1)
            ).first()
            if row and row[0] is not None:
                max_season = int(row[0])
                max_ep = int(row[1] or 0)
        except Exception as exc:
            logger.debug("derive_target_season_for_task progress query skipped: %s", exc)

    tmdb_s, tmdb_e, _reason = resolve_tmdb_latest_aired_episode(tmdb_detail)
    if max_season is not None and max_season > 0:
        # 若该季在 TMDB 已完结/已追平且 TMDB 最新已播季更高，切到最新季
        if tmdb_s is not None and tmdb_s > max_season:
            seasons_list = tmdb_detail.get("seasons") if isinstance(tmdb_detail, dict) else None
            cur_season_total = 0
            if isinstance(seasons_list, list):
                for s_obj in seasons_list:
                    if isinstance(s_obj, dict) and int(s_obj.get("season_number") or 0) == max_season:
                        cur_season_total = int(s_obj.get("episode_count") or 0)
                        break
            if cur_season_total <= 0 or max_ep >= cur_season_total:
                return int(tmdb_s)
        return max_season

    if tmdb_s is not None and tmdb_s > 0:
        return int(tmdb_s)
    return None


def build_season_aware_search_queries(base_names: list[str], target_season: int | None) -> list[str]:
    """为 `target_season >= 2` 构造季感知检索词，保留原名兜底（与 `match_names` 严格拆分）。"""
    clean_base = [str(x or "").strip() for x in (base_names or []) if str(x or "").strip()]
    if not clean_base:
        return []
    if target_season is None or int(target_season) < 2:
        return clean_base
    s_num = int(target_season)
    out: list[str] = []
    seen: set[str] = set()
    for name in clean_base:
        if not _SEASON_MARKER_RE.search(name):
            season_kw = f"{name} 第{s_num}季"
            if season_kw.lower() not in seen:
                seen.add(season_kw.lower())
                out.append(season_kw)
        if name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


_RE_EXPLICIT_SEASON_RANGE_S = re.compile(
    r"(?<![A-Za-z0-9])S0*(\d{1,2})\s*[-~～至到]\s*S?0*(\d{1,2})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_EXPLICIT_SEASON_RANGE_EN = re.compile(
    r"\bSeason\s*0*(\d{1,2})\s*[-~～至到]\s*(?:Season\s*)?0*(\d{1,2})\b",
    re.IGNORECASE,
)
_RE_EXPLICIT_SEASON_RANGE_CN = re.compile(
    r"第\s*([0-9一二两三四五六七八九十百零〇]{1,4})\s*[-~～至到]\s*第?\s*([0-9一二两三四五六七八九十百零〇]{1,4})\s*季"
)
_RE_EXPLICIT_SEASON_ALL_N_CN = re.compile(r"全\s*([0-9一二两三四五六七八九十]{1,3})\s*季")
_RE_EXPLICIT_SEASON_SINGLE_S = re.compile(r"(?<![A-Za-z0-9])S0*(\d{1,2})(?:E\d{1,4})?(?![A-Za-z0-9])", re.IGNORECASE)
_RE_EXPLICIT_SEASON_SINGLE_EN = re.compile(r"\bSeason\s*0*(\d{1,2})\b", re.IGNORECASE)
_RE_EXPLICIT_SEASON_SINGLE_CN = re.compile(r"第\s*([0-9一二两三四五六七八九十百零〇]{1,4})\s*季")


def extract_explicit_target_season(task: Any) -> int | None:
    """INV-67 (Issue #11): 仅提取用户显式锁定的目标季（`extra['target_season']` / `extra['season']`），绝不把 `only_after_season` 当死锁。"""
    extra = _parse_task_extra(task)
    for key in ("target_season", "season"):
        val = extra.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                iv = int(val)
                if iv > 0:
                    return iv
            except (TypeError, ValueError) as exc:
                logger.debug("extract_explicit_target_season skip non-int key=%s: %s", key, exc)
                continue
    return None


def extract_max_tmdb_season(tv_seasons: list[dict[str, Any]] | None) -> int | None:
    """提取 TMDB 季表最大常规季号（忽略 Season 0 特辑）。"""
    if not isinstance(tv_seasons, list) or not tv_seasons:
        return None
    nums: list[int] = []
    for item in tv_seasons:
        if not isinstance(item, dict):
            continue
        raw_sn = item.get("season_number")
        try:
            sn = int(raw_sn)
        except (TypeError, ValueError) as exc:
            logger.debug("extract_max_tmdb_season skip non-int season_number=%r: %s", raw_sn, exc)
            continue
        if sn > 0:
            nums.append(sn)
    return max(nums) if nums else None


def extract_explicit_seasons_from_texts(texts: Iterable[str]) -> set[int]:
    """从标题/目录/样本名集合提取全部显式季号（支持 `S01-S02` / `第1-3季` / `全两季` 多季合集包展开）。"""
    seasons: set[int] = set()
    for raw in texts or ():
        txt = str(raw or "").strip()
        if not txt:
            continue
        for pat in (_RE_EXPLICIT_SEASON_RANGE_S, _RE_EXPLICIT_SEASON_RANGE_EN):
            for m in pat.finditer(txt):
                a, b = int(m.group(1)), int(m.group(2))
                if 1 <= a <= b <= 99 and (b - a) <= 30:
                    seasons.update(range(a, b + 1))
        for m in _RE_EXPLICIT_SEASON_RANGE_CN.finditer(txt):
            a, b = parse_cn_number(m.group(1)), parse_cn_number(m.group(2))
            if a and b and 1 <= a <= b <= 99 and (b - a) <= 30:
                seasons.update(range(a, b + 1))
        for m in _RE_EXPLICIT_SEASON_ALL_N_CN.finditer(txt):
            n = parse_cn_number(m.group(1))
            if n and 2 <= n <= 30:
                seasons.update(range(1, n + 1))
        for pat in (_RE_EXPLICIT_SEASON_SINGLE_S, _RE_EXPLICIT_SEASON_SINGLE_EN):
            for m in pat.finditer(txt):
                v = int(m.group(1))
                if 1 <= v <= 99:
                    seasons.add(v)
        for m in _RE_EXPLICIT_SEASON_SINGLE_CN.finditer(txt):
            v = parse_cn_number(m.group(1))
            if v and 1 <= v <= 99:
                seasons.add(v)
    return seasons


def is_foreign_explicit_season_candidate(
    texts: Iterable[str],
    explicit_target_season: int | None,
    *,
    max_tmdb_season: int | None = None,
) -> bool:
    """INV-67 (Issue #11): 仅当候选显式季集合非空且不含目标季（或全超 TMDB 季数上限）时淘汰，完整保护多季合集包与无季标真源。"""
    seasons = extract_explicit_seasons_from_texts(texts)
    if not seasons:
        return False
    if explicit_target_season is not None and int(explicit_target_season) > 0:
        if int(explicit_target_season) not in seasons:
            return True
    if max_tmdb_season is not None and int(max_tmdb_season) > 0:
        if min(seasons) > int(max_tmdb_season):
            return True
    return False


def _lookup_tv_season_episode_count(
    tv_seasons: list[dict[str, Any]] | None,
    season_number: int | None,
) -> int | None:
    if not isinstance(tv_seasons, list) or season_number is None or int(season_number) <= 0:
        return None
    target = int(season_number)
    for item in tv_seasons:
        if not isinstance(item, dict):
            continue
        try:
            sn = int(item.get("season_number") or 0)
            ep_cnt = int(item.get("episode_count") or 0)
        except (TypeError, ValueError) as exc:
            logger.debug("_lookup_tv_season_episode_count skip invalid season item err=%s", exc)
            continue
        if sn == target and ep_cnt > 0:
            return ep_cnt
    return None


def adjust_multi_season_title_progress(
    title: str,
    season: int | None,
    episode: int | None,
    *,
    explicit_target_season: int | None = None,
    tv_seasons: list[dict[str, Any]] | None = None,
) -> tuple[int | None, int | None]:
    """INV-67 ([P1-4]): 修正多季合集包标题（如 `S01-S02 更新至15集`）的季集归属。

    - 多季合集标题中的连载集号归属 `max(explicit_seasons)`，防止 `target_season=2` 时被误判为 `(1, 15)` 提前丢弃；
    - 当 `explicit_target_season < max(explicit_seasons)`（前序已完结季）时，查 `tv_seasons` 目标季总集数，
      无 `tv_seasons` 时返回 `(None, None)` 送入 `unknown_candidates` 交由目录预览确认。
    """
    explicit_seasons = extract_explicit_seasons_from_texts([title])
    if len(explicit_seasons) < 2:
        return season, episode
    max_s = max(explicit_seasons)
    if explicit_target_season is not None and int(explicit_target_season) > 0:
        target_s = int(explicit_target_season)
        if target_s in explicit_seasons and target_s < max_s:
            ep_cnt = _lookup_tv_season_episode_count(tv_seasons, target_s)
            if ep_cnt is not None:
                return target_s, ep_cnt
            m_full = _FULL_SERIES_RE.search(str(title or ""))
            if m_full and m_full.group(1) and episode is not None and not _UPDATED_TO_EP_RE.search(str(title or "")):
                return target_s, episode
            return None, None
        if target_s == max_s:
            return (max_s, episode) if episode is not None else (None, None)
    if episode is not None:
        return max_s, episode
    return season, episode


def resolve_explicit_season_candidate_progress(
    *,
    title: str,
    title_season: int | None,
    title_episode: int | None,
    latest_season: int | None,
    latest_episode: int | None,
    fallback_season: int | None,
    preview: Any,
    explicit_target_season: int | None,
    tv_seasons: list[dict[str, Any]] | None = None,
) -> tuple[int | None, int | None]:
    """INV-67 ([P1-4]): 提取候选源中真实属于 `explicit_target_season` 的 `(season, episode)`，严禁跨季嫁接集号。"""
    if explicit_target_season is None or int(explicit_target_season) <= 0:
        adj_ts, adj_te = adjust_multi_season_title_progress(
            title, title_season, title_episode, explicit_target_season=None, tv_seasons=tv_seasons
        )
        return (adj_ts or latest_season or fallback_season), (adj_te or latest_episode)

    from app.services.library_episode_dedup import extract_episode_signature

    target_s = int(explicit_target_season)
    latest = getattr(preview, "latest_video", None)
    root_dirs = [str(x or "").strip() for x in (getattr(preview, "root_dir_names", None) or ()) if str(x or "").strip()]
    sample_names: list[str] = []
    if latest is not None and getattr(latest, "name", None):
        sample_names.append(str(getattr(latest, "name", "") or ""))
    for s in (getattr(preview, "sample_names", None) or ()):
        txt = str(s or "").strip()
        if txt and txt not in sample_names:
            sample_names.append(txt)

    cand_seasons = extract_explicit_seasons_from_texts(
        [title, str(getattr(preview, "share_title", "") or ""), *root_dirs, *sample_names]
    )

    sample_target_ep: int | None = None
    for nm in sample_names:
        try:
            sig = extract_episode_signature(nm)
            ep = sig.get("episode")
            sig_sn = sig.get("season")
            if ep is not None and int(ep) > 0 and sig_sn is not None and int(sig_sn) == target_s:
                if sample_target_ep is None or int(ep) > sample_target_ep:
                    sample_target_ep = int(ep)
        except Exception as exc:
            logger.debug("resolve_explicit_season_candidate_progress skip name=%s err=%s", nm, exc)
    if latest is not None:
        try:
            ls_raw = int(getattr(latest, "season", None) or 0)
            le_raw = int(getattr(latest, "episode", None) or 0)
            if ls_raw == target_s and le_raw > 0 and (sample_target_ep is None or le_raw > sample_target_ep):
                sample_target_ep = le_raw
        except (TypeError, ValueError) as exc:
            logger.debug("resolve_explicit_season_candidate_progress skip latest int err=%s", exc)

    if len(cand_seasons) >= 2:
        max_s = max(cand_seasons)
        if target_s < max_s and target_s in cand_seasons:
            if sample_target_ep is not None:
                return target_s, sample_target_ep
            if latest_season == target_s and latest_episode is not None and int(latest_episode) > 0:
                return target_s, int(latest_episode)
            has_dedicated_season_dirs = (
                len(root_dirs) >= 2
                and any(extract_explicit_seasons_from_texts([d]) == {target_s} for d in root_dirs)
            )
            title_explicit_seasons = extract_explicit_seasons_from_texts([title])
            if has_dedicated_season_dirs or (
                preview is None and target_s in title_explicit_seasons and len(title_explicit_seasons) >= 2
            ):
                ep_cnt = _lookup_tv_season_episode_count(tv_seasons, target_s)
                if ep_cnt is not None:
                    return target_s, ep_cnt
            return None, None
        if target_s == max_s:
            adj_ts, adj_te = adjust_multi_season_title_progress(
                title, title_season, title_episode, explicit_target_season=target_s, tv_seasons=tv_seasons
            )
            ep = sample_target_ep or (adj_te if adj_ts == target_s else None)
            return (target_s, ep) if ep is not None else (None, None)
        return None, None

    if sample_target_ep is not None:
        return target_s, (title_episode or sample_target_ep)
    if title_season == target_s and title_episode is not None:
        return target_s, title_episode
    if latest_season == target_s and latest_episode is not None:
        return target_s, latest_episode
    if not cand_seasons or cand_seasons == {target_s}:
        ep = title_episode or latest_episode
        if ep is not None:
            return target_s, ep
    return None, None
