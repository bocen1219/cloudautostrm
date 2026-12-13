"""v3.1.0 ([P0-1]): 官方插件市场精选扩展配方拆分模块（含新增 Emby/Jellyfin 观影周报配方）。"""

from __future__ import annotations

from typing import Any

EXTRA_CURATED_RECIPES: list[dict[str, Any]] = [
    {
        "id": "curated:notion_media_database",
        "kind": "organize",
        "plugin_key": "notion_media_database",
        "filename": "notion_media_database.py",
        "name": "Notion 影视数据库直写",
        "version": "1.0.0",
        "author": "cloudautostrm",
        "category": "账本与记录",
        "description": "整理入库后直接调用 Notion 官方 REST API 往影视数据库新增记录（片名、季集、TMDB ID、路径），无需自建中转网关。",
        "tags": ["Notion", "账本", "影视记录", "整理入库"],
        "source_name": "官方精选",
        "code": '''"""Notion 官方 API 影视入库数据库直写插件（整理入库后置）。"""

from __future__ import annotations

import logging
import requests

logger = logging.getLogger(__name__)


def _safe_req(method: str, url: str, **kwargs):
    try:
        return safe_http_request(method, url, **kwargs)
    except NameError:
        kwargs.setdefault("allow_redirects", False)
        return requests.request(method, url, **kwargs)


def _safe_err(exc: Exception) -> str:
    try:
        return mask_secrets(str(exc))[:160]
    except NameError:
        return "request_failed"


class NotionMediaDatabase:
    plugin_name = "notion_media_database"
    plugin_version = "1.0.0"
    plugin_trigger = "organize"
    plugin_category = "账本与记录"

    default_config = {
        "notion_token": "",  # Notion Integration Token（secret_xxx，自动脱敏存储，留空不激活）
        "database_id": "",  # 目标 Notion Database ID
        "title_property": "Name",  # 数据库标题列名称（默认 Name）
        "detail_property": "",  # 可选文本列名称（用于写入季集/TMDB/目标路径）
        "max_items_per_run": 10,  # 单次最多写入条数（防触发 Notion 频率限制）
        "timeout": 12,  # 请求超时秒数
    }

    default_task_config = {}
    is_active = False

    def __init__(self, **kwargs):
        self.notion_token = str(kwargs.get("notion_token") or "").strip()
        self.database_id = str(kwargs.get("database_id") or "").strip()
        self.title_property = str(kwargs.get("title_property") or "Name").strip() or "Name"
        self.detail_property = str(kwargs.get("detail_property") or "").strip()
        self.max_items_per_run = max(1, min(30, int(kwargs.get("max_items_per_run") or 10)))
        self.timeout = int(kwargs.get("timeout") or 12)
        if self.notion_token and self.database_id:
            self.is_active = True

    def run(self, task, **kwargs):
        if not isinstance(task, dict):
            return task
        items = [it for it in (task.get("items") or []) if isinstance(it, dict)]
        if not items:
            return task
        headers = {
            "Authorization": f"Bearer {self.notion_token}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        }
        written = 0
        for it in items[: self.max_items_per_run]:
            title = str(it.get("title") or "未命名作品").strip()
            s = it.get("season")
            e = it.get("episode")
            se = f" S{int(s):02d}E{int(e):02d}" if (s is not None and e is not None) else ""
            tmdb_id = it.get("tmdb_id")
            dest = str(it.get("dest_path") or "").strip()
            props = {self.title_property: {"title": [{"text": {"content": f"{title}{se}"[:180]}}]}}
            if self.detail_property:
                detail = f"TMDB:{tmdb_id or '-'} | {dest}"[:1800]
                props[self.detail_property] = {"rich_text": [{"text": {"content": detail}}]}
            try:
                resp = _safe_req(
                    "POST",
                    "https://api.notion.com/v1/pages",
                    headers=headers,
                    json={"parent": {"database_id": self.database_id}, "properties": props},
                    timeout=self.timeout,
                )
                if resp.ok:
                    written += 1
            except Exception as exc:
                logger.warning("[%s] Notion 写入失败 title=%s err=%s", self.plugin_name, title, _safe_err(exc))
        logger.info("[%s] 已写入 Notion %d/%d 条", self.plugin_name, written, min(len(items), self.max_items_per_run))
        return task
''',
    },
    {
        "id": "curated:qinglong_batch_runner",
        "kind": "schedule",
        "plugin_key": "qinglong_batch_runner",
        "filename": "qinglong_batch_runner.py",
        "name": "青龙面板任务触发 / 多站批量签到",
        "version": "1.0.0",
        "author": "cloudautostrm",
        "category": "联动与工具",
        "description": "按 Cron 定时调用青龙面板 OpenAPI 批量触发指定定时脚本，并支持附带多站点 URL 顺序签到与结果汇总推送。",
        "tags": ["青龙面板", "多站签到", "联动", "独立定时"],
        "source_name": "官方精选",
        "code": '''"""青龙面板 OpenAPI 任务触发与多站点批量签到插件（独立定时触发）。"""

from __future__ import annotations

import logging
import requests

logger = logging.getLogger(__name__)


def _safe_req(method: str, url: str, **kwargs):
    try:
        return safe_http_request(method, url, **kwargs)
    except NameError:
        kwargs.setdefault("allow_redirects", False)
        return requests.request(method, url, **kwargs)


def _safe_err(exc: Exception, secret: str = "") -> str:
    try:
        msg = mask_secrets(str(exc))
    except NameError:
        msg = "request_failed"
    if secret:
        msg = msg.replace(secret, "***")
    return msg[:120]


class QinglongBatchRunner:
    plugin_name = "qinglong_batch_runner"
    plugin_version = "1.0.0"
    plugin_trigger = "schedule"
    plugin_category = "联动与工具"
    default_cron = "15 8 * * *"

    default_config = {
        "cron": "15 8 * * *",  # 5 段 crontab 定时表达式（默认每天 08:15）
        "ql_url": "",  # 青龙面板地址（如 http://192.168.1.10:5700，可与下方批量 URL 二选一或同时启用）
        "ql_client_id": "",  # 青龙应用 Client ID（可选）
        "ql_client_secret": "",  # 青龙应用 Client Secret（自动脱敏存储）
        "ql_cron_ids": "",  # 逗号分隔的青龙任务 ID（如 1,3,8）
        "checkin_urls": "",  # 可选：多行或逗号分隔的 HTTP 签到 URL 列表
        "notify_webhook": "",  # 可选：执行汇总汇报 Webhook
        "timeout": 15,  # 请求超时秒数
    }

    default_task_config = {}
    is_active = False

    def __init__(self, **kwargs):
        self.cron = str(kwargs.get("cron") or self.default_cron).strip()
        self.ql_url = str(kwargs.get("ql_url") or "").strip().rstrip("/")
        self.ql_client_id = str(kwargs.get("ql_client_id") or "").strip()
        self.ql_client_secret = str(kwargs.get("ql_client_secret") or "").strip()
        self.ql_cron_ids = [x.strip() for x in str(kwargs.get("ql_cron_ids") or "").split(",") if x.strip()]
        raw_urls = str(kwargs.get("checkin_urls") or "").replace("\\n", ",")
        self.checkin_urls = [u.strip() for u in raw_urls.split(",") if u.strip().startswith(("http://", "https://"))]
        self.notify_webhook = str(kwargs.get("notify_webhook") or "").strip()
        self.timeout = int(kwargs.get("timeout") or 15)
        has_ql = bool(self.ql_url and self.ql_client_id and self.ql_client_secret and self.ql_cron_ids)
        if has_ql or self.checkin_urls:
            self.is_active = True

    def run(self, context=None, **kwargs):
        report = {"qinglong": None, "checkins": []}
        if self.ql_url and self.ql_client_id and self.ql_client_secret and self.ql_cron_ids:
            try:
                tok_resp = _safe_req(
                    "GET",
                    f"{self.ql_url}/open/auth/token",
                    params={"client_id": self.ql_client_id, "client_secret": self.ql_client_secret},
                    timeout=self.timeout,
                )
                token = str(((tok_resp.json() or {}).get("data") or {}).get("token") or "").strip()
                if token:
                    ids = [int(x) if x.isdigit() else x for x in self.ql_cron_ids]
                    run_resp = _safe_req(
                        "PUT",
                        f"{self.ql_url}/open/crons/run",
                        json=ids,
                        headers={"Authorization": f"Bearer {token}"},
                        timeout=self.timeout,
                    )
                    report["qinglong"] = {"ok": run_resp.ok, "status_code": run_resp.status_code, "count": len(ids)}
                else:
                    report["qinglong"] = {"ok": False, "error": "获取青龙 token 失败"}
            except Exception as exc:
                err_msg = _safe_err(exc, self.ql_client_secret)
                logger.warning("[%s] 青龙面板触发失败: %s", self.plugin_name, err_msg)
                report["qinglong"] = {"ok": False, "error": err_msg}

        for u in self.checkin_urls[:20]:
            try:
                r = _safe_req("POST", u, headers={"User-Agent": "cloudautostrm-batch/1.0"}, timeout=self.timeout)
                report["checkins"].append({"url": u.split("?", 1)[0][:80], "ok": 200 <= r.status_code < 300, "status_code": r.status_code})
            except Exception as exc:
                report["checkins"].append({"url": u.split("?", 1)[0][:80], "ok": False, "error": _safe_err(exc)})

        logger.info("[%s] 定时联动执行完毕 ql=%s checkins=%d", self.plugin_name, report["qinglong"], len(report["checkins"]))
        if self.notify_webhook:
            try:
                _safe_req(
                    "POST",
                    self.notify_webhook,
                    json={"event": "qinglong_batch_runner", "plugin": self.plugin_name, "report": report},
                    timeout=10,
                )
            except Exception as notify_exc:
                logger.warning("[%s] 汇总推送失败: %s", self.plugin_name, _safe_err(notify_exc))
        return report
''',
    },
    {
        "id": "curated:emby_watch_weekly_report",
        "kind": "schedule",
        "plugin_key": "emby_watch_weekly_report",
        "filename": "emby_watch_weekly_report.py",
        "name": "Emby / Jellyfin 观影周报",
        "version": "1.0.0",
        "author": "cloudautostrm",
        "category": "通知与播报",
        "description": "每周定时统计 Emby / Jellyfin 近 7 天已播影片与剧集数、最近活跃观看 Top 10 及新增入库概览，并推送到自定义 Webhook。",
        "tags": ["Emby", "Jellyfin", "观影周报", "独立定时"],
        "source_name": "官方精选",
        "code": '''"""Emby / Jellyfin 每周观影周报插件（独立定时触发，每周日 20:30）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import requests

logger = logging.getLogger(__name__)


def _safe_req(method: str, url: str, **kwargs):
    try:
        return safe_http_request(method, url, **kwargs)
    except NameError:
        kwargs.setdefault("allow_redirects", False)
        return requests.request(method, url, **kwargs)


def _safe_err(exc: Exception, secret: str = "") -> str:
    try:
        msg = mask_secrets(str(exc))
    except NameError:
        msg = "request_failed"
    if secret:
        msg = msg.replace(secret, "***")
    return msg[:140]


def _parse_iso_dt(raw: str | None):
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text[:32])
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


class EmbyWatchWeeklyReport:
    plugin_name = "emby_watch_weekly_report"
    plugin_version = "1.0.0"
    plugin_trigger = "schedule"
    plugin_category = "通知与播报"
    default_cron = "30 20 * * 0"

    default_config = {
        "cron": "30 20 * * 0",  # 5 段 crontab 表达式（默认每周日 20:30）
        "server_url": "",  # Emby / Jellyfin 服务地址（如 http://192.168.1.10:8096）
        "api_key": "",  # Emby / Jellyfin API Key（自动脱敏存储）
        "user_id": "",  # 可选：指定用户 ID，留空则取首位管理员用户
        "days": 7,  # 统计天数（默认 7 天）
        "notify_webhook": "",  # 可选：周报汇总推送 Webhook
        "timeout": 15,  # 请求超时秒数
    }

    default_task_config = {}
    is_active = False

    def __init__(self, **kwargs):
        self.cron = str(kwargs.get("cron") or self.default_cron).strip()
        self.server_url = str(kwargs.get("server_url") or "").strip().rstrip("/")
        self.api_key = str(kwargs.get("api_key") or "").strip()
        self.user_id = str(kwargs.get("user_id") or "").strip()
        self.days = max(1, min(30, int(kwargs.get("days") or 7)))
        self.notify_webhook = str(kwargs.get("notify_webhook") or "").strip()
        self.timeout = int(kwargs.get("timeout") or 15)
        if self.server_url and self.api_key:
            self.is_active = True

    def _headers(self) -> dict:
        return {"X-Emby-Token": self.api_key, "Accept": "application/json"}

    def _resolve_user_id(self) -> str:
        if self.user_id:
            return self.user_id
        resp = _safe_req("GET", f"{self.server_url}/Users", headers=self._headers(), timeout=self.timeout)
        users = resp.json() if resp.ok else []
        if isinstance(users, list) and users:
            for u in users:
                if isinstance(u, dict) and (u.get("Policy") or {}).get("IsAdministrator"):
                    return str(u.get("Id") or "")
            if isinstance(users[0], dict):
                return str(users[0].get("Id") or "")
        return ""

    def run(self, context=None, **kwargs):
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.days)
        uid = self._resolve_user_id()
        if not uid:
            logger.warning("[%s] 未找到可用 Emby/Jellyfin 用户，跳过本周统计", self.plugin_name)
            return {"ok": False, "error": "no_user_found"}

        played_movies = 0
        played_episodes = 0
        top_watched = []
        recent_added_count = 0

        try:
            resp = _safe_req(
                "GET",
                f"{self.server_url}/Users/{uid}/Items",
                headers=self._headers(),
                params={
                    "Recursive": "true",
                    "IncludeItemTypes": "Movie,Episode",
                    "Filters": "IsPlayed",
                    "SortBy": "DatePlayed",
                    "SortOrder": "Descending",
                    "Limit": 80,
                    "Fields": "UserData,DateCreated",
                },
                timeout=self.timeout,
            )
            items = ((resp.json() or {}).get("Items") or []) if resp.ok else []
            for it in items:
                if not isinstance(it, dict):
                    continue
                ud = it.get("UserData") or {}
                played_dt = _parse_iso_dt(ud.get("LastPlayedDate"))
                if played_dt is None or played_dt < cutoff:
                    continue
                kind = str(it.get("Type") or "")
                if kind == "Movie":
                    played_movies += 1
                    label = str(it.get("Name") or "未命名电影")
                else:
                    played_episodes += 1
                    series = str(it.get("SeriesName") or "").strip()
                    ep_name = str(it.get("Name") or "").strip()
                    label = f"{series} · {ep_name}" if series else (ep_name or "未命名剧集")
                if len(top_watched) < 10:
                    top_watched.append(label[:80])
        except Exception as exc:
            logger.warning("[%s] 获取已播记录失败: %s", self.plugin_name, _safe_err(exc, self.api_key))

        try:
            add_resp = _safe_req(
                "GET",
                f"{self.server_url}/Users/{uid}/Items",
                headers=self._headers(),
                params={
                    "Recursive": "true",
                    "IncludeItemTypes": "Movie,Episode",
                    "SortBy": "DateCreated",
                    "SortOrder": "Descending",
                    "Limit": 100,
                    "Fields": "DateCreated",
                },
                timeout=self.timeout,
            )
            added_items = ((add_resp.json() or {}).get("Items") or []) if add_resp.ok else []
            for it in added_items:
                if not isinstance(it, dict):
                    continue
                created_dt = _parse_iso_dt(it.get("DateCreated"))
                if created_dt is not None and created_dt >= cutoff:
                    recent_added_count += 1
        except Exception as exc:
            logger.warning("[%s] 获取近期入库失败: %s", self.plugin_name, _safe_err(exc, self.api_key))

        summary = {
            "days": self.days,
            "played_movies": played_movies,
            "played_episodes": played_episodes,
            "recent_added": recent_added_count,
            "top_watched": top_watched,
        }
        lines = [
            f"近 {self.days} 天观影周报：电影 {played_movies} 部 / 剧集 {played_episodes} 集，新增入库 {recent_added_count} 项。",
        ]
        if top_watched:
            lines.append("最近活跃观看 Top 10：")
            for idx, title in enumerate(top_watched, start=1):
                lines.append(f"{idx}. {title}")
        text = "\\n".join(lines)
        logger.info("[%s] %s", self.plugin_name, lines[0])

        if self.notify_webhook:
            try:
                _safe_req(
                    "POST",
                    self.notify_webhook,
                    json={"event": "emby_watch_weekly_report", "title": "Emby / Jellyfin 观影周报", "text": text, "summary": summary},
                    timeout=10,
                )
            except Exception as notify_exc:
                logger.warning("[%s] 周报推送失败: %s", self.plugin_name, _safe_err(notify_exc))
        return {"ok": True, "summary": summary}
''',
    },
]
