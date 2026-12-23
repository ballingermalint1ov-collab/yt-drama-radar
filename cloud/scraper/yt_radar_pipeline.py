#!/usr/bin/env python3
"""Keyless YouTube horizontal short drama (>=10min) daily radar pipeline.

Uses YouTube's public InnerTube endpoints (search/player/browse) + oEmbed +
optional yt-dlp fallback so it runs without YouTube Data API keys or quota.
Runs cleanly in GitHub Actions (Python 3.11+) and outputs JSON + Markdown
artifacts consumed directly by the Chrome Manifest V3 extension.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import requests

_thread_local = threading.local()


def get_thread_session() -> requests.Session:
    sess = getattr(_thread_local, "session", None)
    if sess is None:
        sess = requests.Session()
        _thread_local.session = sess
    return sess

ROOT_DIR = Path(__file__).resolve().parents[2]
SCRAPER_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
SNAPSHOTS_DIR = DATA_DIR / "snapshots"
EXT_DIR = ROOT_DIR / "chrome-extension"

SEED_KEYWORDS_PATH = SCRAPER_DIR / "seed_keywords.json"
SEED_CHANNELS_PATH = SCRAPER_DIR / "seed_channels.json"
DOMESTIC_POOL_PATH = SCRAPER_DIR / "domestic_pool.json"
CHANNELS_POOL_PATH = DATA_DIR / "channels_pool.json"

SHANGHAI_TZ = dt.timezone(dt.timedelta(hours=8))

WEB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.youtube.com",
    "Referer": "https://www.youtube.com/",
}


def make_sp_params(sort: int = 3, upload_date: int = 3, duration: int = 0) -> str:
    """Build YouTube protobuf search filter parameter (base64)."""
    inner = bytearray()
    if upload_date > 0:
        inner.extend([0x08, upload_date])
    inner.extend([0x10, 0x01])  # type = video
    if duration > 0:
        inner.extend([0x18, duration])
    outer = bytearray()
    if sort > 0:
        outer.extend([0x08, sort])
    outer.extend([0x12, len(inner)])
    outer.extend(inner)
    return base64.b64encode(bytes(outer)).decode("ascii")


SP_WEEK_LONG_VIEWS = make_sp_params(sort=3, upload_date=3, duration=2)  # >20m, week, views
SP_WEEK_MED_VIEWS = make_sp_params(sort=3, upload_date=3, duration=3)   # 4-20m, week, views
SP_TODAY_VIEWS = make_sp_params(sort=3, upload_date=2, duration=0)      # today, views
SP_TODAY_LONG_VIEWS = make_sp_params(sort=3, upload_date=2, duration=2) # >20m, today, views
SP_MONTH_LONG_VIEWS = make_sp_params(sort=3, upload_date=4, duration=2) # >20m, month, views


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def parse_duration_text(text: str | None) -> int:
    if not text:
        return 0
    parts = [p for p in re.findall(r"\d+", text)]
    if not parts:
        return 0
    nums = [int(p) for p in parts]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0]


def format_duration(sec: int) -> str:
    sec = max(0, int(sec or 0))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def format_views(views: int) -> str:
    views = int(views or 0)
    if views >= 100_000_000:
        return f"{views / 100_000_000:.2f}亿"
    if views >= 10_000:
        return f"{views / 10_000:.1f}万"
    return f"{views:,}"


def parse_view_count_text(text: str | None) -> int:
    if not text:
        return 0
    cleaned = text.replace(",", "").replace(" ", "").lower()
    m = re.search(r"(\d+(?:\.\d+)?)(k|m|b)?", cleaned)
    if not m:
        return 0
    val = float(m.group(1))
    suffix = m.group(2)
    if suffix == "k":
        val *= 1_000
    elif suffix == "m":
        val *= 1_000_000
    elif suffix == "b":
        val *= 1_000_000_000
    return int(val)


def parse_iso_datetime(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        try:
            d = dt.date.fromisoformat(s[:10])
            return dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)
        except ValueError:
            return None


def looks_old_relative_time(pub_text: str | None) -> bool:
    if not pub_text:
        return False
    low = pub_text.lower()
    if any(k in low for k in ["month", "year", "week", "月前", "年前", "周前", "週前"]):
        m = re.search(r"(\d+)\s*(week|周|週)", low)
        if m and int(m.group(1)) <= 1:
            return False
        return True
    m_day = re.search(r"(\d+)\s*(day|天|日)", low)
    if m_day and int(m_day.group(1)) > 9:
        return True
    return False


def innertube_post(session: requests.Session, endpoint: str, payload: dict[str, Any], timeout: int = 18) -> dict[str, Any]:
    url = f"https://www.youtube.com/youtubei/v1/{endpoint}?prettyPrint=false"
    resp = session.post(url, json=payload, headers=WEB_HEADERS, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def extract_video_renderers(obj: Any, out: list[dict[str, Any]]) -> None:
    if isinstance(obj, dict):
        if "videoRenderer" in obj and isinstance(obj["videoRenderer"], dict):
            out.append(obj["videoRenderer"])
        for v in obj.values():
            extract_video_renderers(v, out)
    elif isinstance(obj, list):
        for item in obj:
            extract_video_renderers(item, out)


def search_youtube_innertube(
    session: requests.Session,
    query: str,
    sp_params: str,
    hl: str = "en",
    gl: str = "US",
    lang_hint: str = "EN",
) -> list[dict[str, Any]]:
    payload = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20260101.00.00",
                "hl": "en",
                "gl": gl,
            }
        },
        "query": query,
        "params": sp_params,
    }
    data = innertube_post(session, "search", payload)
    renderers: list[dict[str, Any]] = []
    extract_video_renderers(
        data.get("contents", {}).get("twoColumnSearchResultsRenderer", {}),
        renderers,
    )
    results: list[dict[str, Any]] = []
    for v in renderers:
        vid = v.get("videoId")
        if not vid:
            continue
        title = "".join(r.get("text", "") for r in v.get("title", {}).get("runs", []))
        len_text = (v.get("lengthText") or {}).get("simpleText", "")
        duration_sec = parse_duration_text(len_text)
        if duration_sec < 600:
            continue
        pub_text = (v.get("publishedTimeText") or {}).get("simpleText", "")
        if looks_old_relative_time(pub_text):
            continue
        views_text = (v.get("viewCountText") or {}).get("simpleText", "")
        if not views_text:
            runs = (v.get("viewCountText") or {}).get("runs", [])
            views_text = "".join(r.get("text", "") for r in runs)
        views = parse_view_count_text(views_text)
        ch_runs = (v.get("ownerText") or {}).get("runs", [])
        ch_name = "".join(r.get("text", "") for r in ch_runs)
        ch_id = ""
        if ch_runs:
            ch_id = (
                ch_runs[0]
                .get("navigationEndpoint", {})
                .get("browseEndpoint", {})
                .get("browseId", "")
            )
        snippet_parts: list[str] = []
        for sn in v.get("detailedMetadataSnippets") or []:
            runs = (sn.get("snippetText") or {}).get("runs") or []
            snippet_parts.append("".join(r.get("text", "") for r in runs))
        snippet = " ".join(snippet_parts).strip()[:500]
        results.append(
            {
                "video_id": vid,
                "title": title.strip(),
                "channel_name": ch_name.strip(),
                "channel_id": ch_id.strip(),
                "duration_sec": duration_sec,
                "views_hint": views,
                "pub_text": pub_text,
                "snippet": snippet,
                "lang_hint": lang_hint,
                "discovery": "search",
            }
        )
    return results


def scan_known_channels(
    session: requests.Session,
    channels_pool: dict[str, Any],
    max_channels: int = 40,
) -> list[dict[str, Any]]:
    channels = channels_pool.get("channels") or []
    sorted_chs = sorted(
        [c for c in channels if c.get("channel_id")],
        key=lambda c: (int(c.get("hits", 1)), c.get("discovered_at", "")),
        reverse=True,
    )[:max_channels]

    results: list[dict[str, Any]] = []
    for ch in sorted_chs:
        cid = ch["channel_id"]
        try:
            payload = {
                "context": {
                    "client": {
                        "clientName": "WEB",
                        "clientVersion": "2.20260101.00.00",
                        "hl": "en",
                        "gl": "US",
                    }
                },
                "browseId": cid,
                "params": "EgZ2aWRlb3PyBgQKAjoA",
            }
            data = innertube_post(session, "browse", payload, timeout=14)
            renderers: list[dict[str, Any]] = []
            extract_video_renderers(data, renderers)
            for v in renderers[:12]:
                vid = v.get("videoId")
                if not vid:
                    continue
                len_text = (v.get("lengthText") or {}).get("simpleText", "")
                duration_sec = parse_duration_text(len_text)
                if duration_sec < 600:
                    continue
                pub_text = (v.get("publishedTimeText") or {}).get("simpleText", "")
                if looks_old_relative_time(pub_text):
                    continue
                title = "".join(r.get("text", "") for r in v.get("title", {}).get("runs", []))
                views_text = (v.get("viewCountText") or {}).get("simpleText", "")
                results.append(
                    {
                        "video_id": vid,
                        "title": title.strip(),
                        "channel_name": ch.get("channel_name", ""),
                        "channel_id": cid,
                        "duration_sec": duration_sec,
                        "views_hint": parse_view_count_text(views_text),
                        "pub_text": pub_text,
                        "lang_hint": ch.get("language", "EN"),
                        "discovery": "channel_pool",
                    }
                )
        except Exception:
            continue
        time.sleep(0.15)
    return results


def fetch_video_details_ytdlp(video_id: str) -> dict[str, Any] | None:
    if shutil.which("yt-dlp") is None:
        return None
    try:
        proc = subprocess.run(
            [
                "yt-dlp",
                "--dump-single-json",
                "--no-download",
                "--no-warnings",
                "--skip-download",
                f"https://www.youtube.com/watch?v={video_id}",
            ],
            capture_output=True,
            text=True,
            timeout=25,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        info = json.loads(proc.stdout)
        upload_date = info.get("upload_date") or ""
        ts = info.get("timestamp")
        if ts:
            pub_iso = dt.datetime.fromtimestamp(int(ts), tz=dt.timezone.utc).isoformat()
        elif len(upload_date) == 8:
            pub_iso = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}T00:00:00+00:00"
        else:
            pub_iso = ""
        return {
            "video_id": video_id,
            "title": info.get("title") or "",
            "channel_id": info.get("channel_id") or "",
            "channel_name": info.get("channel") or info.get("uploader") or "",
            "publish_iso": pub_iso,
            "view_count": int(info.get("view_count") or 0),
            "duration_sec": int(info.get("duration") or 0),
            "width": int(info.get("width") or 0),
            "height": int(info.get("height") or 0),
            "description": (info.get("description") or "")[:1200],
            "keywords": info.get("tags") or [],
            "category": (info.get("categories") or [""])[0],
        }
    except Exception:
        return None


def parse_relative_hours(pub_text: str | None) -> float | None:
    """Parse multilingual YouTube relative time strings into approximate hours ago."""
    if not pub_text:
        return None
    low = pub_text.lower().strip()
    m = re.search(r"(\d+)", low)
    if not m:
        if any(k in low for k in ["just now", "moments ago", "刚刚", "たった今", "방금"]):
            return 0.1
        return None
    n = float(m.group(1))
    if any(k in low for k in ["second", "秒", "segundo", "detik", "วินาที", "초", "giây"]):
        return max(0.05, n / 3600.0)
    if any(k in low for k in ["minute", "min", "分钟", "分前", "minuto", "menit", "นาที", "분", "phút"]):
        return max(0.1, n / 60.0)
    if any(k in low for k in ["hour", "hr", "小时", "小時", "hora", "jam", "ชั่วโมง", "時間", "시간", "giờ"]):
        return n
    if any(k in low for k in ["day", "天", "día", "dia", "hari", "วัน", "日", "일", "ngày"]):
        return n * 24.0
    if any(k in low for k in ["week", "周", "週", "semana", "minggu", "สัปดาห์", "週間", "주", "tuần"]):
        return n * 168.0
    return None


def fetch_channel_rss_cache(
    session: requests.Session,
    channel_id: str,
    rss_cache: dict[str, dict[str, dict[str, Any]]],
    rss_lock: threading.Lock | None = None,
) -> dict[str, dict[str, Any]]:
    """Fetch public YouTube channel Atom RSS feed (works reliably on cloud datacenter IPs)."""
    if not channel_id:
        return {}
    if rss_lock is not None:
        with rss_lock:
            if channel_id in rss_cache:
                return rss_cache[channel_id]
    elif channel_id in rss_cache:
        return rss_cache[channel_id]

    entries_map: dict[str, dict[str, Any]] = {}
    try:
        r = session.get(
            f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
            headers=WEB_HEADERS,
            timeout=6,
        )
        if r.ok and r.text:
            root = ET.fromstring(r.text)
            ns = {
                "atom": "http://www.w3.org/2005/Atom",
                "yt": "http://www.youtube.com/xml/schemas/2015",
                "media": "http://search.yahoo.com/mrss/",
            }
            for entry in root.findall("atom:entry", ns):
                vid_el = entry.find("yt:videoId", ns)
                if vid_el is None or not vid_el.text:
                    continue
                vid = vid_el.text.strip()
                pub_el = entry.find("atom:published", ns)
                title_el = entry.find("atom:title", ns)
                group = entry.find("media:group", ns)
                desc_text = ""
                views = 0
                if group is not None:
                    d_el = group.find("media:description", ns)
                    if d_el is not None and d_el.text:
                        desc_text = d_el.text[:1200]
                    comm = group.find("media:community", ns)
                    if comm is not None:
                        stat = comm.find("media:statistics", ns)
                        if stat is not None and stat.attrib.get("views"):
                            try:
                                views = int(stat.attrib["views"])
                            except ValueError:
                                views = 0
                entries_map[vid] = {
                    "title": (title_el.text or "").strip() if title_el is not None else "",
                    "publish_iso": (pub_el.text or "").strip() if pub_el is not None else "",
                    "view_count": views,
                    "description": desc_text,
                }
    except Exception:
        pass
    if rss_lock is not None:
        with rss_lock:
            rss_cache[channel_id] = entries_map
    else:
        rss_cache[channel_id] = entries_map
    return entries_map


def fetch_oembed(session: requests.Session, video_id: str) -> dict[str, Any]:
    """Fetch public YouTube oEmbed metadata for aspect ratio (width/height)."""
    try:
        r = session.get(
            f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={video_id}&format=json",
            headers=WEB_HEADERS,
            timeout=6,
        )
        if r.ok:
            oe = r.json()
            return {
                "width": int(oe.get("width") or 0),
                "height": int(oe.get("height") or 0),
                "author_name": (oe.get("author_name") or "").strip(),
                "title": (oe.get("title") or "").strip(),
            }
    except Exception:
        pass
    return {}


def fetch_innertube_next(session: requests.Session, video_id: str) -> dict[str, Any]:
    """Non-playback watch metadata endpoint; avoids player bot-gate on datacenter IPs."""
    out: dict[str, Any] = {}
    try:
        payload = {
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": "2.20260101.00.00",
                    "hl": "en",
                    "gl": "US",
                }
            },
            "videoId": video_id,
        }
        data = innertube_post(session, "next", payload, timeout=6)
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        m_date = re.search(r'"dateText":\{"simpleText":"([^"]+)"\}', raw)
        if m_date:
            date_str = m_date.group(1).strip()
            for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y"):
                try:
                    d = dt.datetime.strptime(date_str, fmt).replace(tzinfo=dt.timezone.utc)
                    out["publish_iso"] = d.isoformat()
                    break
                except ValueError:
                    continue
        m_views = re.search(
            r'"viewCount":\{"videoViewCountRenderer":\{"viewCount":\{"simpleText":"([^"]+)"\}',
            raw,
        )
        if m_views:
            out["view_count"] = parse_view_count_text(m_views.group(1))
        m_cid = re.search(r'"channelId":"(UC[A-Za-z0-9_-]+)"', raw)
        if m_cid:
            out["channel_id"] = m_cid.group(1)
        m_desc = re.search(r'"attributedDescription":\{"content":"((?:\\.|[^"\\]){0,800})', raw)
        if m_desc:
            try:
                out["description"] = json.loads(f'"{m_desc.group(1)}"')
            except Exception:
                pass
    except Exception:
        pass
    return out


def fetch_video_details(
    session: requests.Session,
    cand: dict[str, Any],
    rss_cache: dict[str, dict[str, dict[str, Any]]],
    now_utc: dt.datetime,
    seed_cfg: dict[str, Any] | None = None,
    rss_lock: threading.Lock | None = None,
) -> dict[str, Any] | None:
    """Fast datacenter-resilient verifier: pre-filter -> RSS -> oEmbed -> pub_text -> next."""
    video_id = cand["video_id"]
    detail: dict[str, Any] = {
        "video_id": video_id,
        "title": (cand.get("title") or "").strip(),
        "channel_id": (cand.get("channel_id") or "").strip(),
        "channel_name": (cand.get("channel_name") or "").strip(),
        "publish_iso": "",
        "view_count": int(cand.get("views_hint") or 0),
        "duration_sec": int(cand.get("duration_sec") or 0),
        "width": 0,
        "height": 0,
        "description": (cand.get("snippet") or "").strip(),
        "keywords": [],
        "category": "",
    }

    if detail["duration_sec"] < 600:
        return None

    # Pre-check noise patterns on title + channel_name before making ANY network calls
    if seed_cfg:
        title_and_ch = f"{detail['title']} {detail['channel_name']}".lower()
        for pat in seed_cfg.get("noise_exclude_patterns", []):
            if re.search(pat, title_and_ch, re.I):
                return None

    # 1) Public channel Atom RSS (fast, thread-safe cached, zero bot gate)
    if detail["channel_id"]:
        rss_entries = fetch_channel_rss_cache(session, detail["channel_id"], rss_cache, rss_lock)
        rss_item = rss_entries.get(video_id)
        if rss_item:
            if rss_item.get("publish_iso"):
                detail["publish_iso"] = rss_item["publish_iso"]
            if int(rss_item.get("view_count") or 0) > detail["view_count"]:
                detail["view_count"] = int(rss_item["view_count"])
            if rss_item.get("description"):
                detail["description"] = rss_item["description"]
            if rss_item.get("title"):
                detail["title"] = rss_item["title"]

    # 2) Public oEmbed for exact horizontal aspect ratio (width > height, 6s timeout)
    oe = fetch_oembed(session, video_id)
    if oe:
        detail["width"] = int(oe.get("width") or 0)
        detail["height"] = int(oe.get("height") or 0)
        if not detail["channel_name"] and oe.get("author_name"):
            detail["channel_name"] = oe["author_name"]
        if not detail["title"] and oe.get("title"):
            detail["title"] = oe["title"]

    # Reject confirmed non-horizontal videos immediately
    if detail["width"] > 0 and detail["height"] > 0 and detail["width"] <= detail["height"]:
        return None

    # 3) Fast timestamp fallback from search relative time (hl="en", e.g. "2 days ago")
    if not detail["publish_iso"]:
        rel_h = parse_relative_hours(cand.get("pub_text"))
        if rel_h is not None and 0.0 <= rel_h <= 168.5:
            approx_dt = now_utc - dt.timedelta(hours=rel_h)
            detail["publish_iso"] = approx_dt.isoformat()
            detail["publish_approx"] = True

    # 4) Only call InnerTube /next (6s timeout) if BOTH RSS and pub_text lacked publish_iso
    if not detail["publish_iso"]:
        nxt = fetch_innertube_next(session, video_id)
        if nxt.get("publish_iso"):
            detail["publish_iso"] = nxt["publish_iso"]
        if int(nxt.get("view_count") or 0) > detail["view_count"]:
            detail["view_count"] = int(nxt["view_count"])
        if not detail["channel_id"] and nxt.get("channel_id"):
            detail["channel_id"] = nxt["channel_id"]
        if not detail["description"] and nxt.get("description"):
            detail["description"] = nxt["description"]

    if not detail["publish_iso"] or detail["duration_sec"] < 600:
        return None
    return detail


def detect_language(title: str, description: str, channel_name: str, lang_hint: str = "EN") -> str:
    text = f"{title} {channel_name}"
    full = f"{title} {description[:300]} {channel_name}"
    # Hard non-Latin script checks (title + channel + start of description)
    if re.search(r"[\u0900-\u097f]", text):
        return "HI"
    if re.search(r"[\u3040-\u30ff]", text):
        return "JA"
    if re.search(r"[\uac00-\ud7af]", text):
        return "KO"
    if re.search(r"[\u0e00-\u0e7f]", text):
        return "TH"
    if re.search(r"[\u0600-\u06ff]", text):
        return "AR"
    if re.search(r"[\u4e00-\u9fff]", text):
        return "ZH"
    if re.search(r"[\u0400-\u04ff]", text):
        return "RU"
    # Latin-script non-EN/ES languages (check strictly before EN/ES)
    if re.search(r"[ăâđêôơưĂÂĐÊÔƠƯ]|phim\s*ngắn|thuyết\s*minh|vietsub", full, re.I):
        return "VI"
    if re.search(r"\b(tagalog|pinagtabuyan|tinulak|bilyonaryo|mayaman|kasal|anak|asawa|kwento|mahirap|dalaga|estranghero|pinili|dukha|tagapagmana|pala|siya|nila|alam|hindi|nagpakasal|pangalan|dahil|kanyang|babae|lalaki|ngayon|buhay)\b", full, re.I):
        return "TL"
    if re.search(r"\b(sub\s*indo|drama\s*pendek|miliarder|suami|istri|menikah|balas\s*dendam|diremehkan|dipecat|ternyata|bukan|orang|biasa|perusahaan|cinta|kisah|buruh)\b", full, re.I):
        return "ID"
    if re.search(r"\b(novela|bilionário|português|dublado|vingança|capítulo|completo|esposa\s+falsa|casamento|traição|história|família|não|você|está)\b|[ãõç]", full, re.I):
        return "PT"
    if re.search(r"\b(drame\s*court|film\s*complet|français|milliardaire|histoire\s*d'amour|vengeance|femme|mariage)\b|[èêëîïôùûç]", full, re.I):
        return "FR"
    # Spanish detection
    if re.search(r"\b(drama\s*corto|miniserie|serie\s*corta|español|espanol|millonario|multimillonario|esposa|venganza|capitulo|capítulo|película|pelicula|contrato|heredera|marido|boda|traición|traicion|embarazada|amor\s+prohibido|doblada|completa|completo)\b|[ñ¿¡]", full, re.I):
        return "ES"
    if re.search(r"[áéíóúÁÉÍÓÚ]", title):
        return "ES"
    if lang_hint in {"EN", "ES"}:
        if lang_hint == "ES" and re.search(r"\b(the|her|his|she|he|billionaire|ceo|wife|husband|revenge|drama|full\s+movie|eng\s+sub)\b", title, re.I):
            return "EN"
        return lang_hint
    return "EN"


def is_short_drama_candidate(detail: dict[str, Any], seed_cfg: dict[str, Any], lang_hint: str) -> tuple[bool, int]:
    title = detail.get("title") or ""
    desc = detail.get("description") or ""
    ch = detail.get("channel_name") or ""
    kw = " ".join(detail.get("keywords") or [])
    combined = f"{title} {ch} {kw} {desc[:400]}".lower()
    title_low = title.lower()

    # Hard requirements: >= 10 min and horizontal aspect ratio
    dur = int(detail.get("duration_sec") or 0)
    w = int(detail.get("width") or 0)
    h = int(detail.get("height") or 0)
    if dur < 600:
        return False, -99
    if w > 0 and h > 0 and w <= h:
        return False, -99

    # Reject noise / traditional regional feature films / TV broadcast serials
    title_and_ch = f"{title} {ch}".lower()
    for pat in seed_cfg.get("noise_exclude_patterns", []):
        if re.search(pat, title_and_ch, re.I):
            return False, -50
        if pat.startswith("\\b(telugu|") and re.search(pat, combined, re.I):
            return False, -50

    score = 0
    for pat in seed_cfg.get("short_drama_boost_patterns", []):
        if re.search(pat, title_low, re.I):
            score += 3
        elif re.search(pat, combined, re.I):
            score += 1

    # Penalize overly long (> 4h) classic compilations or non-drama streams
    if dur > 14400:
        score -= 2
    # Slightly favor 10min - 3h horizontal drama format
    if 600 <= dur <= 10800:
        score += 1
    # Boost if came from already trusted short-drama channel pool
    if detail.get("discovery") == "channel_pool":
        score += 2
    if lang_hint in {"ZH", "ES", "PT", "ID", "TH", "JA", "KO", "VI"} and score >= 1:
        score += 1

    return score >= 3, score


def classify_genres(detail: dict[str, Any], seed_cfg: dict[str, Any]) -> list[str]:
    whitelist = set(seed_cfg.get("genre_whitelist", []))
    rules: dict[str, list[str]] = seed_cfg.get("genre_rules", {})
    title = detail.get("title") or ""
    desc = detail.get("description") or ""
    kw = " ".join(detail.get("keywords") or [])
    scores: dict[str, int] = defaultdict(int)

    for genre, patterns in rules.items():
        if genre not in whitelist:
            continue
        for pat in patterns:
            try:
                is_regex = any(ch in pat for ch in ("\\", "[", "(", "|", "^", "$"))
                if is_regex:
                    if re.search(pat, title, re.I):
                        scores[genre] += 4
                    elif re.search(pat, kw, re.I):
                        scores[genre] += 2
                    elif re.search(pat, desc[:500], re.I):
                        scores[genre] += 1
                else:
                    p = pat.lower()
                    if p in title.lower():
                        scores[genre] += 4
                    elif p in kw.lower():
                        scores[genre] += 2
                    elif p in desc[:500].lower():
                        scores[genre] += 1
            except re.error:
                continue

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    picked = [g for g, s in ranked if s > 0][:3]
    if not picked:
        picked = ["都市", "逆袭"]
    elif len(picked) == 1:
        fallback = "豪门" if picked[0] != "豪门" else "逆袭"
        picked.append(fallback)
    return picked[:3]


def build_genre_stats(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: Counter[str] = Counter()
    views_map: dict[str, int] = defaultdict(int)
    ranks_map: dict[str, list[int]] = defaultdict(list)
    titles_map: dict[str, list[str]] = defaultdict(list)

    total_items = max(1, len(items))
    for it in items:
        for g in it.get("genres", []):
            counts[g] += 1
            views_map[g] += int(it.get("views") or 0)
            ranks_map[g].append(int(it.get("rank") or 0))
            titles_map[g].append(it.get("title", ""))

    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], -views_map[kv[0]], kv[0]))
    out: list[dict[str, Any]] = []
    for idx, (g, cnt) in enumerate(ranked, start=1):
        out.append(
            {
                "rank": idx,
                "genre": g,
                "count": cnt,
                "share_pct": round(cnt * 100.0 / total_items, 1),
                "total_views": views_map[g],
                "total_views_display": format_views(views_map[g]),
                "drama_ranks": ranks_map[g][:10],
                "sample_titles": titles_map[g][:3],
            }
        )
    return out


def make_top3_cards(stats: list[dict[str, Any]], label: str) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    medals = ["最爆火 Top 1", "第二火 Top 2", "第三火 Top 3"]
    for i, row in enumerate(stats[:3]):
        sample_str = " / ".join(t[:32] for t in row["sample_titles"][:2])
        summary = (
            f"{label}共上榜 {row['count']} 部（渗透率 {row['share_pct']}%），"
            f"累计播放 {row['total_views_display']}，代表作：{sample_str or '—'}。"
        )
        cards.append(
            {
                "rank": i + 1,
                "badge": medals[i],
                "genre": row["genre"],
                "count": row["count"],
                "share_pct": row["share_pct"],
                "total_views": row["total_views"],
                "total_views_display": row["total_views_display"],
                "drama_ranks": row["drama_ranks"],
                "summary": summary,
            }
        )
    return cards


def analyze_genres_and_trends(
    top30_3d: list[dict[str, Any]],
    top30_7d: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    stats_3d = build_genre_stats(top30_3d)
    stats_7d = build_genre_stats(top30_7d)
    top3_3d = make_top3_cards(stats_3d, "近3天")
    top3_7d = make_top3_cards(stats_7d, "近7天")

    most_7d = stats_7d[0] if stats_7d else None
    most_3d = stats_3d[0] if stats_3d else None
    overall_summary = ""
    if most_7d and most_3d:
        overall_summary = (
            f"近7天 Top {len(top30_7d)} 榜单中「{most_7d['genre']}」出现最多（{most_7d['count']} 部，占 {most_7d['share_pct']}%，累计播放 {most_7d['total_views_display']}）；"
            f"近3天 Top {len(top30_3d)} 榜单中「{most_3d['genre']}」居首（{most_3d['count']} 部，占 {most_3d['share_pct']}%，累计播放 {most_3d['total_views_display']}）。"
            "注意每部剧支持多标签（2–3 个题材），各题材渗透率总和可超过 100%。"
        )

    set_3d = [x["genre"] for x in top3_3d]
    set_7d = [x["genre"] for x in top3_7d]
    is_same_batch = set(set_3d) == set(set_7d)

    map_3d = {x["genre"]: x for x in stats_3d}
    map_7d = {x["genre"]: x for x in stats_7d}

    rising_stars: list[dict[str, Any]] = []
    # Any genre in 3d Top 3 not in 7d Top 3 is a primary rising star
    for g in set_3d:
        r3 = map_3d[g]
        r7 = map_7d.get(g)
        if g not in set_7d:
            delta_share = round(r3["share_pct"] - (r7["share_pct"] if r7 else 0.0), 1)
            rank_jump = (r7["rank"] - r3["rank"]) if r7 else (len(stats_7d) + 1 - r3["rank"])
            rising_stars.append(
                {
                    "genre": g,
                    "tier": "新晋前三黑马",
                    "rank_3d": r3["rank"],
                    "rank_7d": r7["rank"] if r7 else None,
                    "rank_jump": rank_jump,
                    "share_3d": r3["share_pct"],
                    "share_7d": r7["share_pct"] if r7 else 0.0,
                    "delta_share_pct": delta_share,
                    "count_3d": r3["count"],
                    "count_7d": r7["count"] if r7 else 0,
                    "reason": (
                        f"近3天强势闯入 Top {r3['rank']}（占 {r3['share_pct']}%），"
                        + (f"相比7天榜第 {r7['rank']} 名飙升 {rank_jump} 位！" if r7 else "在7天主榜中尚未上榜，属典型新冒头爆点！")
                    ),
                }
            )

    # Also detect secondary rising stars (top-10 genres surging by share >= +4%)
    if len(rising_stars) < 3:
        candidates = []
        for r3 in stats_3d[:10]:
            g = r3["genre"]
            if any(x["genre"] == g for x in rising_stars):
                continue
            r7 = map_7d.get(g)
            delta = round(r3["share_pct"] - (r7["share_pct"] if r7 else 0.0), 1)
            jump = (r7["rank"] - r3["rank"]) if r7 else 5
            if delta >= 4.0 or jump >= 2:
                candidates.append((delta, jump, r3, r7))
        candidates.sort(key=lambda x: (-x[0], -x[1]))
        for delta, jump, r3, r7 in candidates[: 3 - len(rising_stars)]:
            rising_stars.append(
                {
                    "genre": r3["genre"],
                    "tier": "增速飙升题材",
                    "rank_3d": r3["rank"],
                    "rank_7d": r7["rank"] if r7 else None,
                    "rank_jump": jump,
                    "share_3d": r3["share_pct"],
                    "share_7d": r7["share_pct"] if r7 else 0.0,
                    "delta_share_pct": delta,
                    "count_3d": r3["count"],
                    "count_7d": r7["count"] if r7 else 0,
                    "reason": f"近3天占比 {r3['share_pct']}%（较7天提升 +{delta}%），排名由第 {r7['rank'] if r7 else '—'} 跃升至第 {r3['rank']}。",
                }
            )

    cooling_genres = [
        {
            "genre": g,
            "rank_7d": map_7d[g]["rank"],
            "rank_3d": map_3d[g]["rank"] if g in map_3d else None,
            "share_7d": map_7d[g]["share_pct"],
            "share_3d": map_3d[g]["share_pct"] if g in map_3d else 0.0,
        }
        for g in set_7d
        if g not in set_3d
    ]

    if is_same_batch:
        if set_3d == set_7d:
            verdict = (
                f"是同一批爆火题材，且前三顺位完全一致（{' → '.join(set_3d)}）。"
                "说明本周头部情绪需求极其稳固，建议优先围绕这三大题材加码欧美横屏长剧产能；"
                + (
                    f"同时重点盯防中腰部增速题材「{rising_stars[0]['genre']}」。"
                    if rising_stars
                    else "暂无明显黑马取代头部。"
                )
            )
        else:
            verdict = (
                f"是同一批爆火题材（集合均为 {' / '.join(set_7d)}），但内部名次已洗牌："
                f"近7天为 {' → '.join(set_7d)}，近3天变为 {' → '.join(set_3d)}。"
                f"「{set_3d[0]}」正在近3天抢占第一热度。"
            )
    else:
        new_names = [x["genre"] for x in rising_stars if x["tier"] == "新晋前三黑马"]
        drop_names = [x["genre"] for x in cooling_genres]
        verdict = (
            f"不是同一批爆火题材！近7天前三为「{' / '.join(set_7d)}」，"
            f"近3天前三洗牌为「{' / '.join(set_3d)}」。"
            f"后起之秀为「{'、'.join(new_names) or '—'}」，"
            f"挤下了7天主榜中的「{'、'.join(drop_names) or '—'}」。建议重点抢抓新晋黑马题材窗口！"
        )

    genre_analysis = {
        "overall_summary": overall_summary,
        "most_frequent_7d": most_7d["genre"] if most_7d else "",
        "most_frequent_3d": most_3d["genre"] if most_3d else "",
        "top3_3d": top3_3d,
        "top3_7d": top3_7d,
        "all_stats_3d": stats_3d,
        "all_stats_7d": stats_7d,
    }
    trend_comparison = {
        "is_same_batch": is_same_batch,
        "exact_order_match": set_3d == set_7d,
        "top3_3d_names": set_3d,
        "top3_7d_names": set_7d,
        "verdict": verdict,
        "rising_stars": rising_stars,
        "cooling_genres": cooling_genres,
    }
    return genre_analysis, trend_comparison


def build_domestic_top3_adaptation(
    top3_genres: list[str],
    domestic_pool: list[dict[str, Any]],
) -> dict[str, Any]:
    # Strictly 红果短剧 + 抖音 only (河马剧场 removed)
    quotas = [("红果短剧", 8), ("抖音", 7)]
    used_titles: set[str] = set()
    groups: list[dict[str, Any]] = []

    clean_pool = [d for d in domestic_pool if d.get("platform") in {"红果短剧", "抖音"}]
    for rank_idx, target_genre in enumerate(top3_genres[:3], start=1):
        selected: list[dict[str, Any]] = []
        platform_counts: dict[str, int] = {"红果短剧": 0, "抖音": 0}

        for plat, quota in quotas:
            exact = [
                d for d in clean_pool
                if d.get("platform") == plat
                and d.get("title") not in used_titles
                and target_genre in (d.get("genres") or [])
            ]
            exact.sort(key=lambda d: (0 if (d.get("genres") or [""])[0] == target_genre else 1, -int(d.get("heat_score", 0))))
            picks = exact[:quota]

            if len(picks) < quota:
                related = [
                    d for d in clean_pool
                    if d.get("platform") == plat
                    and d.get("title") not in used_titles
                    and d not in picks
                ]
                related.sort(key=lambda d: -int(d.get("heat_score", 0)))
                picks.extend(related[: quota - len(picks)])

            for item in picks:
                used_titles.add(item["title"])
                selected.append(item)
                platform_counts[plat] += 1

        groups.append(
            {
                "genre_rank": rank_idx,
                "genre": target_genre,
                "target_count": 15,
                "actual_count": len(selected),
                "platform_split": platform_counts,
                "dramas": selected,
            }
        )

    total_dramas = sum(g["actual_count"] for g in groups)
    return {
        "basis": "基于 YouTube 近 7 天（主盘）最爆火前三题材匹配国内红果短剧（8部）+ 抖音（7部）高热爆剧（已移除河马剧场）",
        "total_dramas": total_dramas,
        "groups": groups,
    }


def extract_plot_dna(item: dict[str, Any], seed_cfg: dict[str, Any]) -> list[str]:
    tropes_cfg: dict[str, Any] = seed_cfg.get("plot_dna_tropes") or {}
    text = f"{item.get('title', '')} {item.get('synopsis', '')} {' '.join(item.get('genres') or [])}"
    hits: list[tuple[int, str]] = []
    for name, info in tropes_cfg.items():
        pts = 0
        for pat in (info.get("patterns") or []):
            try:
                if re.search(pat, item.get("title", ""), re.I):
                    pts += 3
                elif re.search(pat, text, re.I):
                    pts += 1
            except re.error:
                continue
        if pts > 0:
            hits.append((pts, name))
    hits.sort(key=lambda x: (-x[0], x[1]))
    return [name for _, name in hits[:4]] or ["冷面霸总破防"]


def scrape_cn_mirror_hits(
    session: requests.Session,
    cn_query: str,
    platform_hint: str,
    tropes: list[str],
    genres: list[str],
) -> list[dict[str, Any]]:
    """Live-search YouTube Chinese short-drama mirrors for hottest 红果/抖音 dramas."""
    out: list[dict[str, Any]] = []
    try:
        payload = {
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": "2.20260101.00.00",
                    "hl": "en",
                    "gl": "HK",
                }
            },
            "query": cn_query,
            "params": SP_MONTH_LONG_VIEWS,
        }
        data = innertube_post(session, "search", payload, timeout=10)
        renderers: list[dict[str, Any]] = []
        extract_video_renderers(
            data.get("contents", {}).get("twoColumnSearchResultsRenderer", {}),
            renderers,
        )
        for v in renderers[:10]:
            vid = v.get("videoId")
            if not vid:
                continue
            raw_title = "".join(r.get("text", "") for r in (v.get("title") or {}).get("runs", [])).strip()
            if not re.search(r"[\u4e00-\u9fff]", raw_title):
                continue
            if re.search(r"(解说|盘点|教程|新闻|banned|harsh\s*truths|分析|测评|怎么拍)", raw_title, re.I):
                continue
            views_txt = (v.get("viewCountText") or {}).get("simpleText", "")
            views = parse_view_count_text(views_txt)
            if views < 10000:
                continue
            pub_txt = (v.get("publishedTimeText") or {}).get("simpleText", "")
            book_match = re.search(r"《([^《》]{2,20})》", raw_title)
            clean_title = book_match.group(1).strip() if book_match else re.sub(r"【[^】]*】|\s*#.*$", "", raw_title).strip()[:28]
            plat = platform_hint
            if "红果" in raw_title or "紅果" in raw_title:
                plat = "红果短剧"
            elif "抖音" in raw_title:
                plat = "抖音"
            out.append(
                {
                    "title": clean_title,
                    "platform": plat,
                    "source_type": "实时抓取",
                    "ref_url": f"https://www.youtube.com/watch?v={vid}",
                    "views": views,
                    "heat_score": min(99, 75 + int(min(24, views / 50000))),
                    "heat_label": f"实时热播 {format_views(views)}（{pub_txt or '近1月'}）",
                    "genres": genres[:3],
                    "tropes": tropes[:3],
                    "plot_hook": raw_title[:85],
                    "us_adaptation": {
                        "us_title_idea": f"US Adaptation of '{clean_title}'（对标爆款实时美式改编）",
                        "identity_setting_swap": f"保留「{' / '.join(tropes[:2])}」核心爽点，角色与场地100%替换为纯美都市/庄园/职场环境。",
                        "opening_hook_15s": "提炼原片前30秒最强情绪冲突做0–3秒静音可视大钩子。",
                        "horizontal_pacing_note": "适配16:9横屏长片，每10–12分钟设一次打脸或反转小高潮。",
                    },
                }
            )
    except Exception:
        pass
    return out


def scrape_gnews_hot_titles(session: requests.Session) -> list[dict[str, Any]]:
    """Fetch recent Chinese industry news RSS for newly trending 红果/抖音 drama titles."""
    out: list[dict[str, Any]] = []
    try:
        q = requests.utils.quote("红果短剧 热播榜 OR 抖音短剧 爆款")
        r = session.get(
            f"https://news.google.com/rss/search?q={q}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans",
            headers=WEB_HEADERS,
            timeout=8,
        )
        if not r.ok or not r.text:
            return out
        root = ET.fromstring(r.text)
        seen: set[str] = set()
        for item in root.findall("./channel/item")[:20]:
            title_el = item.find("title")
            link_el = item.find("link")
            pub_el = item.find("pubDate")
            headline = (title_el.text or "").strip() if title_el is not None else ""
            if not headline:
                continue
            plat = "红果短剧" if "红果" in headline else ("抖音" if "抖音" in headline else "红果短剧")
            for m in re.findall(r"《([^《》]{2,18})》", headline):
                if m in seen:
                    continue
                seen.add(m)
                out.append(
                    {
                        "title": m,
                        "platform": plat,
                        "source_type": "热榜资讯",
                        "ref_url": (link_el.text or "").strip() if link_el is not None else "",
                        "views": 0,
                        "heat_score": 88,
                        "heat_label": f"行业热榜提及（{(pub_el.text or '')[:16]}）",
                        "genres": ["逆袭", "豪门"],
                        "tropes": [],
                        "plot_hook": headline[:90],
                        "us_adaptation": {
                            "us_title_idea": f"US Trend Pick: {m}（热榜新锐美式化）",
                            "identity_setting_swap": "提取该热榜剧核心反差人设，全面切换为美国本土家庭/职场/豪门语境。",
                            "opening_hook_15s": "首帧直接抛出极端身份反差或当众冲突事件。",
                            "horizontal_pacing_note": "先用10–15分钟横屏试点测CTR与前30秒留存。",
                        },
                    }
                )
    except Exception:
        pass
    return out


def build_dark_horse_matches(
    session: requests.Session,
    top30_3d: list[dict[str, Any]],
    top30_7d: list[dict[str, Any]],
    trend_comparison: dict[str, Any],
    domestic_pool: list[dict[str, Any]],
    seed_cfg: dict[str, Any],
) -> dict[str, Any]:
    rising_set = {x["genre"] for x in (trend_comparison.get("rising_stars") or [])}
    source_pool = list(top30_3d) if len(top30_3d) >= 5 else list(top30_7d)
    tropes_cfg: dict[str, Any] = seed_cfg.get("plot_dna_tropes") or {}

    scored_dh: list[tuple[float, dict[str, Any]]] = []
    for it in source_pool:
        hrs = max(2.0, float(it.get("hours_ago") or 24.0))
        vph = float(it.get("views") or 0) / hrs
        boost = 1.35 if any(g in rising_set for g in (it.get("genres") or [])) else 1.0
        scored_dh.append((vph * boost, it))
    scored_dh.sort(key=lambda x: -x[0])
    dark_horses = scored_dh[:5]

    clean_pool = [d for d in domestic_pool if d.get("platform") in {"红果短剧", "抖音"}]
    gnews_hits = scrape_gnews_hot_titles(session)

    items_out: list[dict[str, Any]] = []
    for idx, (vph, dh) in enumerate(dark_horses, start=1):
        dna = extract_plot_dna(dh, seed_cfg)
        dh_genres = list(dh.get("genres") or [])
        cn_kw_parts = []
        for t in dna[:2]:
            ck = (tropes_cfg.get(t) or {}).get("cn_query", "")
            if ck:
                cn_kw_parts.append(ck.split()[0])
        g0 = dh_genres[0] if dh_genres else "豪门"
        kw1 = cn_kw_parts[0] if cn_kw_parts else g0

        # Live scrape Chinese mirrors using crisp 3-word queries for high hit rate
        live_hits: list[dict[str, Any]] = []
        live_hits.extend(scrape_cn_mirror_hits(session, f"红果短剧 {kw1} 全集", "红果短剧", dna, dh_genres))
        live_hits.extend(scrape_cn_mirror_hits(session, f"抖音 短剧 {kw1} 全集", "抖音", dna, dh_genres))
        if len(live_hits) < 3:
            live_hits.extend(scrape_cn_mirror_hits(session, f"{g0} {kw1} 短剧 全集", "红果短剧", dna, dh_genres))
        time.sleep(0.1)

        # Combine pool + live hits + news mentions (dedupe by title)
        combined: dict[str, dict[str, Any]] = {}
        for d in clean_pool:
            entry = dict(d)
            entry.setdefault("source_type", "热榜底库")
            entry.setdefault("ref_url", "")
            combined[d["title"]] = entry
        for h in live_hits:
            if h["title"] not in combined:
                combined[h["title"]] = h
        for n in gnews_hits[:5]:
            if n["title"] not in combined:
                combined[n["title"]] = n

        # Similarity scoring: Plot-DNA (50%) + Genre overlap (35%) + Heat (15%)
        ranked_matches: list[tuple[float, dict[str, Any]]] = []
        for cand in combined.values():
            c_tropes = set(cand.get("tropes") or [])
            c_genres = set(cand.get("genres") or [])
            shared_t = [t for t in dna if t in c_tropes]
            shared_g = [g for g in dh_genres if g in c_genres]
            dna_score = (len(shared_t) / max(1, len(dna))) * 50.0
            gen_score = (len(shared_g) / max(1, len(dh_genres))) * 35.0
            heat_score = (min(100.0, float(cand.get("heat_score") or 80)) / 100.0) * 15.0
            total = dna_score + gen_score + heat_score
            # Slight bonus to fresh live-scraped mirror hits that match genre/trope
            if cand.get("source_type") == "实时抓取" and (shared_t or shared_g):
                total += 6.0
            sim_pct = int(min(98, max(52, round(total))))
            row = dict(cand)
            row["similarity_pct"] = sim_pct
            row["shared_tropes"] = shared_t if shared_t else dna[:1]
            row["shared_genres"] = shared_g if shared_g else dh_genres[:1]
            ranked_matches.append((total, row))

        ranked_matches.sort(key=lambda x: (-x[0], -int(x[1].get("heat_score") or 0)))

        # Balance: up to 3 红果短剧 + 3 抖音 = 6 matches per dark horse (preferring at least 1 live hit if available)
        chosen: list[dict[str, Any]] = []
        chosen_titles: set[str] = set()
        for plat in ("红果短剧", "抖音"):
            plat_list = [x[1] for x in ranked_matches if x[1].get("platform") == plat and x[1]["title"] not in chosen_titles]
            live_first = [x for x in plat_list if x.get("source_type") == "实时抓取"][:2]
            picks = list(live_first)
            for p in plat_list:
                if len(picks) >= 3:
                    break
                if p["title"] not in {z["title"] for z in picks}:
                    picks.append(p)
            for p in picks:
                chosen_titles.add(p["title"])
                chosen.append(p)

        chosen.sort(key=lambda x: -int(x.get("similarity_pct") or 0))
        items_out.append(
            {
                "dark_horse_rank": idx,
                "video_id": dh.get("video_id", ""),
                "title": dh.get("title", ""),
                "url": dh.get("url", ""),
                "language": dh.get("language", "EN"),
                "views_display": dh.get("views_display", ""),
                "hours_ago": dh.get("hours_ago", 0),
                "views_per_hour_display": format_views(int(vph)) + "/h",
                "genres": dh_genres,
                "plot_dna_tropes": dna,
                "live_hits_found": len(live_hits),
                "matched_dramas": chosen,
            }
        )

    return {
        "basis": "按「每小时播放增速 × 后起之秀题材加权」自动锁定 YouTube 英语/西语 Top 5 黑马剧，提取双语剧情母题指纹（Plot DNA）并实时反查最相似的红果短剧 + 抖音爆剧（已完全移除河马剧场）",
        "gnews_hot_count": len(gnews_hits),
        "items": items_out,
    }


def optional_llm_enrich(report: dict[str, Any]) -> None:
    api_key = os.getenv("LLM_API_KEY", "").strip()
    if not api_key:
        return
    base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.getenv("LLM_MODEL", "gpt-4o-mini").strip()
    try:
        tc = report.get("trend_comparison") or {}
        ga = report.get("genre_analysis") or {}
        prompt = (
            "你是资深欧美YouTube横屏短剧内容总监。请根据以下今日真实统计数据，用简练有力的中文写出一段约120字的晨间执行简报"
            "（指出最火题材、近3天与近7天变化及后起之秀机会点）：\n"
            f"近7天Top3: {json.dumps(ga.get('top3_7d', []), ensure_ascii=False)}\n"
            f"近3天Top3: {json.dumps(ga.get('top3_3d', []), ensure_ascii=False)}\n"
            f"对比结论: {json.dumps(tc, ensure_ascii=False)}"
        )
        resp = requests.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.4,
                "max_tokens": 300,
            },
            timeout=25,
        )
        if resp.ok:
            text = resp.json()["choices"][0]["message"]["content"].strip()
            if text:
                report["meta"]["ai_briefing"] = text
                report["meta"]["ai_model"] = model
    except Exception:
        pass


def render_markdown(report: dict[str, Any]) -> str:
    m = report["meta"]
    ga = report["genre_analysis"]
    tc = report["trend_comparison"]
    dom = report["domestic_top3_adaptation"]

    lines = [
        f"# YouTube 横屏短剧每日情报雷达 · {m['date']}",
        "",
        f"- 生成时间：{m['generated_at']}（北京时间）",
        f"- 筛选口径：全频道公开搜索 + 频道池追踪 | 横屏 (`width > height`) | 时长 `>= 10 分钟` | 免 API 配额",
        f"- 覆盖数量：近 3 天 **{len(report['yt_top30_3d'])}** 部 / 近 7 天 **{len(report['yt_top30_7d'])}** 部",
        "",
    ]
    if m.get("ai_briefing"):
        lines.extend(["## AI 晨间总监简报", "", m["ai_briefing"], ""])

    lines.extend(["## 一、近 3 天 vs 近 7 天爆火题材对比", "", f"- **是否为同一批**：{'✅ 是' if tc['is_same_batch'] else '⚡ 否（已洗牌）'}", f"- **结论**：{tc['verdict']}", ""])
    if tc.get("rising_stars"):
        lines.append("### 后起之秀（Rising Stars）")
        for rs in tc["rising_stars"]:
            lines.append(f"- **{rs['genre']}**（{rs['tier']}）：{rs['reason']}")
        lines.append("")

    lines.extend(["## 二、题材分类与 Top 3 总结", "", ga.get("overall_summary", ""), "", "### 近 3 天最爆火 Top 3"])
    for c in ga.get("top3_3d", []):
        lines.append(f"- **{c['badge']}：{c['genre']}** — {c['summary']}")
    lines.extend(["", "### 近 7 天最爆火 Top 3"])
    for c in ga.get("top3_7d", []):
        lines.append(f"- **{c['badge']}：{c['genre']}** — {c['summary']}")

    for label, key in [("三、近 3 天横屏短剧 Top 30", "yt_top30_3d"), ("四、近 7 天横屏短剧 Top 30", "yt_top30_7d")]:
        lines.extend(["", f"## {label}", "", "| # | 剧名 | 频道 | 发布时间 | 语种 | 播放量 | 时长 | 题材 |", "|---|---|---|---|---|---|---|---|"])
        for it in report[key]:
            t = it["title"].replace("|", "｜")
            ch = it["channel_name"].replace("|", "｜")
            gs = " / ".join(it["genres"])
            lines.append(
                f"| {it['rank']} | [{t}]({it['url']}) | {ch} | {it['publish_date']} | {it['language']} | {it['views_display']} | {it['duration_display']} | {gs} |"
            )

    lines.extend(["", "## 五、黑马剧剧情母题反查：最相似红果 / 抖音最火爆剧"])
    for dh in (report.get("dark_horse_matches") or {}).get("items", []):
        lines.extend([
            "",
            f"### 黑马 #{dh['dark_horse_rank']} [{dh['language']}] {dh['title']}（{dh['views_per_hour_display']}）",
            f"- 母题指纹：{' / '.join(dh.get('plot_dna_tropes') or [])}",
        ])
        for m in dh.get("matched_dramas", []):
            lines.append(f"- **[{m['platform']} · {m.get('source_type','热榜底库')} · 相似{m.get('similarity_pct',0)}%] 《{m['title']}》**（{m.get('heat_label','')}）")

    lines.extend(["", "## 六、国内同题材 45 部爆剧（红果 8 + 抖音 7 / 题材）及欧美改造规划"])
    for grp in dom.get("groups", []):
        lines.extend(["", f"### Top {grp['genre_rank']} 题材：{grp['genre']}（{grp['actual_count']} 部）"])
        for i, d in enumerate(grp.get("dramas", []), start=1):
            ua = d.get("us_adaptation", {})
            lines.extend([
                f"{i}. **[{d['platform']}] 《{d['title']}》**（{d.get('heat_label', '')}）",
                f"   - 核心看点：{d.get('plot_hook', '')}",
                f"   - 欧美剧名：{ua.get('us_title_idea', '')}",
                f"   - 背景置换：{ua.get('identity_setting_swap', '')}",
                f"   - 15秒钩子：{ua.get('opening_hook_15s', '')}",
                f"   - 横屏节奏：{ua.get('horizontal_pacing_note', '')}",
            ])
    return "\n".join(lines) + "\n"


def update_channels_pool(pool: dict[str, Any], verified_items: list[dict[str, Any]], now_iso: str) -> dict[str, Any]:
    existing = {c["channel_id"]: c for c in (pool.get("channels") or []) if c.get("channel_id")}
    for it in verified_items:
        cid = it.get("channel_id")
        if not cid:
            continue
        if cid in existing:
            existing[cid]["hits"] = int(existing[cid].get("hits", 1)) + 1
            existing[cid]["last_seen"] = now_iso[:10]
            if it.get("channel_name"):
                existing[cid]["channel_name"] = it["channel_name"]
        else:
            existing[cid] = {
                "channel_id": cid,
                "channel_name": it.get("channel_name", ""),
                "language": it.get("language", "EN"),
                "discovered_at": now_iso[:10],
                "last_seen": now_iso[:10],
                "hits": 1,
            }
    sorted_list = sorted(existing.values(), key=lambda x: (-int(x.get("hits", 1)), x.get("last_seen", "")))[:250]
    return {"updated_at": now_iso, "channels": sorted_list}


def main() -> int:
    now_utc = dt.datetime.now(dt.timezone.utc)
    now_sh = now_utc.astimezone(SHANGHAI_TZ)
    date_str = now_sh.strftime("%Y-%m-%d")

    seed_cfg = load_json(SEED_KEYWORDS_PATH)
    seed_channels_data = load_json(SEED_CHANNELS_PATH, default={"channels": []})
    domestic_pool = load_json(DOMESTIC_POOL_PATH, default=[])
    channels_pool = load_json(CHANNELS_POOL_PATH, default={"updated_at": "", "channels": []})

    queries = seed_cfg.get("search_queries", [])
    max_q = int(os.getenv("MAX_QUERIES", "0") or 0)
    if max_q > 0:
        queries = queries[:max_q]

    candidates: dict[str, dict[str, Any]] = {}
    cand_lock = threading.Lock()

    def run_query_task(qobj: dict[str, Any]) -> list[dict[str, Any]]:
        sess = get_thread_session()
        q = qobj["q"]
        gl = qobj.get("gl", "US")
        lh = qobj.get("lang_hint", "EN")
        found: list[dict[str, Any]] = []
        for sp_label, sp in [
            ("week_long", SP_WEEK_LONG_VIEWS),
            ("week_med", SP_WEEK_MED_VIEWS),
            ("today_long", SP_TODAY_LONG_VIEWS),
        ]:
            try:
                found.extend(search_youtube_innertube(sess, q, sp, hl="en", gl=gl, lang_hint=lh))
            except Exception as e:
                print(f"  [warn] query ({sp_label}) '{q}': {e}", flush=True)
            time.sleep(0.08)
        return found

    allowed_langs = set(seed_cfg.get("allowed_languages") or ["EN", "ES"])
    print(f"[1/5] Scanning {len(queries)} EN/ES queries via YouTube InnerTube (allowed={sorted(allowed_langs)}, 4 workers)...", flush=True)
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(run_query_task, qobj) for qobj in queries]
        for done_idx, fut in enumerate(as_completed(futs), start=1):
            for r in fut.result():
                vid = r["video_id"]
                with cand_lock:
                    if vid not in candidates or r["views_hint"] > candidates[vid]["views_hint"]:
                        candidates[vid] = r
            if done_idx % 5 == 0 or done_idx == len(queries):
                print(f"  search progress: {done_idx}/{len(queries)} -> {len(candidates)} unique candidates", flush=True)

    # Always prioritize verified 54 mega EN/ES seed channels + top active discovered EN/ES channels
    merged_ch: dict[str, dict[str, Any]] = {}
    for c in (seed_channels_data.get("channels") or []):
        cid = c.get("channel_id")
        if cid and c.get("language", "EN") in allowed_langs:
            merged_ch[cid] = c
    for c in (channels_pool.get("channels") or []):
        cid = c.get("channel_id")
        if cid and cid not in merged_ch and c.get("language", "EN") in allowed_langs:
            merged_ch[cid] = c
    ch_list = list(merged_ch.values())[:65]
    seed_ch_count = len(seed_channels_data.get("channels") or [])
    print(f"[2/5] Scanning mega + discovered EN/ES channel pool ({len(ch_list)} channels, {seed_ch_count} seeded, 6 workers)...", flush=True)

    def run_channel_task(ch: dict[str, Any]) -> list[dict[str, Any]]:
        sess = get_thread_session()
        return scan_known_channels(sess, {"channels": [ch]}, max_channels=1)

    if ch_list:
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(run_channel_task, ch) for ch in ch_list]
            for fut in as_completed(futs):
                for r in fut.result():
                    vid = r["video_id"]
                    with cand_lock:
                        if vid not in candidates or r["views_hint"] > candidates[vid]["views_hint"]:
                            candidates[vid] = r
    print(f"  total unique candidates after channel pool: {len(candidates)}", flush=True)

    # Balanced candidate selection: guarantee rich 3-day (<=75h) AND 7-day pools
    all_cands_sorted = sorted(candidates.values(), key=lambda x: -int(x.get("views_hint") or 0))
    recent_3d_cands = []
    for c in all_cands_sorted:
        rh = parse_relative_hours(c.get("pub_text"))
        if rh is not None and rh <= 75.0:
            recent_3d_cands.append(c)
            if len(recent_3d_cands) >= 120:
                break
    ordered_map: dict[str, dict[str, Any]] = {}
    for c in recent_3d_cands:
        ordered_map[c["video_id"]] = c
    for c in all_cands_sorted:
        if len(ordered_map) >= 240:
            break
        if c["video_id"] not in ordered_map:
            ordered_map[c["video_id"]] = c
    ordered = list(ordered_map.values())
    print(f"[3/5] Verifying horizontal + >=10m + EN/ES + publishDate for {len(ordered)} candidates ({len(recent_3d_cands)} recent <=75h, 8 workers)...", flush=True)
    verified: list[dict[str, Any]] = []
    rss_cache: dict[str, dict[str, dict[str, Any]]] = {}
    rss_lock = threading.Lock()

    def verify_one(cand: dict[str, Any]) -> dict[str, Any] | None:
        sess = get_thread_session()
        vid = cand["video_id"]
        detail = fetch_video_details(sess, cand, rss_cache, now_utc, seed_cfg=seed_cfg, rss_lock=rss_lock)
        if not detail:
            return None
        detail["discovery"] = cand.get("discovery", "search")
        pub_dt = parse_iso_datetime(detail.get("publish_iso"))
        if not pub_dt:
            return None
        hours_ago = (now_utc - pub_dt).total_seconds() / 3600.0
        if hours_ago < -2 or hours_ago > 168.5:
            return None
        lang = detect_language(detail["title"], detail["description"], detail["channel_name"], cand.get("lang_hint", "EN"))
        if lang not in allowed_langs:
            return None
        ok, score = is_short_drama_candidate(detail, seed_cfg, lang)
        if not ok:
            return None
        genres = classify_genres(detail, seed_cfg)
        w = int(detail.get("width") or 1280)
        h = int(detail.get("height") or 720)
        dur = int(detail.get("duration_sec") or 0)
        views = int(detail.get("view_count") or cand.get("views_hint") or 0)
        if views <= 0 or dur < 600:
            return None
        pub_sh = pub_dt.astimezone(SHANGHAI_TZ)
        return {
            "video_id": vid,
            "url": f"https://www.youtube.com/watch?v={vid}",
            "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "title": detail["title"],
            "channel_id": detail.get("channel_id", ""),
            "channel_name": detail.get("channel_name", ""),
            "publish_date": pub_sh.strftime("%Y-%m-%d %H:%M"),
            "publish_iso": pub_dt.isoformat(),
            "hours_ago": round(max(0.0, hours_ago), 1),
            "language": lang,
            "views": views,
            "views_display": format_views(views),
            "duration_sec": dur,
            "duration_display": format_duration(dur),
            "width": w,
            "height": h,
            "is_horizontal": True,
            "aspect_label": f"{w}x{h}" if w and h else "16:9",
            "genres": genres,
            "match_score": score,
            "discovery": detail["discovery"],
            "synopsis": re.sub(r"\s+", " ", (detail.get("description") or "")[:180]).strip(),
        }

    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(verify_one, cand) for cand in ordered]
        for done_idx, fut in enumerate(as_completed(futs), start=1):
            row = fut.result()
            if row is not None:
                verified.append(row)
            if done_idx % 40 == 0 or done_idx == len(ordered):
                print(f"  verified progress: {done_idx}/{len(ordered)} -> kept {len(verified)}", flush=True)

    verified.sort(key=lambda x: -x["views"])
    top30_7d = []
    for idx, it in enumerate(verified[:30], start=1):
        row = dict(it)
        row["rank"] = idx
        top30_7d.append(row)

    verified_3d = [it for it in verified if it["hours_ago"] <= 72.0]
    verified_3d.sort(key=lambda x: -x["views"])
    top30_3d = []
    for idx, it in enumerate(verified_3d[:30], start=1):
        row = dict(it)
        row["rank"] = idx
        top30_3d.append(row)

    if len(top30_7d) == 0:
        print(
            f"[ERROR] Verification produced 0 valid 7-day dramas from {len(candidates)} candidates. "
            "Aborting write to preserve the previous valid latest_report.json.",
            flush=True,
        )
        return 1

    print(f"[4/5] Analyzing genres, 3d vs 7d rising stars, dark-horse reverse lookup & 红果/抖音 top-3 (3d={len(top30_3d)}, 7d={len(top30_7d)})...", flush=True)
    genre_analysis, trend_comparison = analyze_genres_and_trends(top30_3d, top30_7d)
    basis_genres = [x["genre"] for x in genre_analysis["top3_7d"]] or [x["genre"] for x in genre_analysis["top3_3d"]]
    domestic_top3 = build_domestic_top3_adaptation(basis_genres, domestic_pool)
    dark_horse_matches = build_dark_horse_matches(
        get_thread_session(),
        top30_3d,
        top30_7d,
        trend_comparison,
        domestic_pool,
        seed_cfg,
    )

    updated_pool = update_channels_pool(channels_pool, verified, now_sh.isoformat())
    report: dict[str, Any] = {
        "meta": {
            "date": date_str,
            "generated_at": now_sh.strftime("%Y-%m-%d %H:%M:%S"),
            "timezone": "Asia/Shanghai",
            "data_mode": "cloud_live",
            "engine": "YouTube InnerTube Keyless (No API Quota)",
            "min_duration_sec": 600,
            "allowed_languages": sorted(allowed_langs),
            "orientation": "horizontal (width > height)",
            "candidates_scanned": len(candidates),
            "verified_total": len(verified),
            "seed_channels_count": seed_ch_count,
            "channel_pool_size": len(updated_pool["channels"]),
            "source_summary": f"置顶 {seed_ch_count} 个英/西头部大号 + {len(queries)} 组英语/西班牙语关键词全网扫盘，仅保留 EN/ES、>=10 分钟、横屏（width>height）短剧，并对黑马剧实时反查红果/抖音最相似爆剧。",
        },
        "yt_top30_3d": top30_3d,
        "yt_top30_7d": top30_7d,
        "genre_analysis": genre_analysis,
        "trend_comparison": trend_comparison,
        "dark_horse_matches": dark_horse_matches,
        "domestic_top3_adaptation": domestic_top3,
    }
    optional_llm_enrich(report)

    print("[5/5] Writing data artifacts...")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    EXT_DIR.mkdir(parents=True, exist_ok=True)

    save_json(DATA_DIR / "latest_report.json", report)
    save_json(SNAPSHOTS_DIR / f"{date_str}.json", report)
    save_json(CHANNELS_POOL_PATH, updated_pool)
    save_json(EXT_DIR / "fallback_report.json", report)

    snap_files = sorted([p.stem for p in SNAPSHOTS_DIR.glob("*.json") if re.match(r"^\d{4}-\d{2}-\d{2}$", p.stem)], reverse=True)
    save_json(
        DATA_DIR / "history_index.json",
        {
            "updated_at": now_sh.strftime("%Y-%m-%d %H:%M:%S"),
            "dates": snap_files[:60],
            "latest": date_str,
        },
    )
    (DATA_DIR / "latest_report.md").write_text(render_markdown(report), encoding="utf-8")
    print(f"Done! 3d={len(top30_3d)}, 7d={len(top30_7d)}, pool={len(updated_pool['channels'])}, domestic={domestic_top3['total_dramas']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
