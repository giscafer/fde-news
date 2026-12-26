#!/usr/bin/env python3
"""抓取「过去约 48 小时热点」（https://aihot.news/hot）→ data/hot.json

数据获取与 fetch_leaderboard.py 同源：React Router v7 single-fetch
  1) 先请求 /hot.data（turbo-stream）
  2) 失败回退抓 HTML，解析内嵌 streamController.enqueue
只保存实际抓到的字段，不做推算或补全。

输出：
  data/hot.json           最新一次成功抓取（原子写入）
  data/hot_status.json    最近一次抓取尝试状态

失败兜底：不改动 hot.json，退出码 1；构建脚本只读本地 json，抓取失败不阻塞建站。

用法：
  python3 fetch_hot.py
  python3 fetch_hot.py --max-age 3600
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request

# 复用排行榜脚本的 turbo-stream 解码（同源站点）
from fetch_leaderboard import (  # noqa: E402
    extract_html_stream,
    find_payload,
    turbo_decode,
)

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
OUT = os.path.join(DATA_DIR, "hot.json")
STATUS = os.path.join(DATA_DIR, "hot_status.json")

BASE = os.environ.get("HOT_BASE", os.environ.get("LEADERBOARD_BASE", "https://aihot.news")).rstrip("/")
HOT_PATH = "/hot"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
TZ = dt.timezone(dt.timedelta(hours=8), "Asia/Shanghai")


def log(*a):
    print("[hot]", *a, file=sys.stderr)


def now_local():
    return dt.datetime.now(TZ).replace(microsecond=0)


def http_get(url, accept="*/*", retries=3, timeout=25):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept": accept,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Referer": BASE + HOT_PATH,
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read().decode("utf-8", "replace")
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                return body
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, RuntimeError, OSError) as e:
            last = e
            log(f"GET {url} 失败（第 {i + 1}/{retries} 次）：{e}")
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"GET {url} 最终失败：{last}")


def load_hot_root():
    errors = []
    for kind, url in (("data", BASE + HOT_PATH + ".data"), ("html", BASE + HOT_PATH)):
        try:
            raw = http_get(url)
            text = raw if kind == "data" else extract_html_stream(raw)
            # .data 可能多行；解码首行 JSON 数组（与 leaderboard 一致）
            if kind == "data":
                text = text.split("\n", 1)[0]
            return turbo_decode(text), url
        except Exception as e:  # noqa: BLE001
            errors.append(f"{kind}: {e}")
            log(f"{url} 解析失败：{e}")
        time.sleep(1)
    raise RuntimeError("; ".join(errors))


def utc_to_local(s):
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return t.astimezone(TZ).isoformat(timespec="seconds")
    except Exception:  # noqa: BLE001
        return None


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return None


def write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def write_status(ok, message, fetched_at=None):
    prev = read_json(STATUS) or {}
    st = {
        "lastAttemptAt": now_local().isoformat(),
        "ok": ok,
        "message": message,
        "lastSuccessAt": fetched_at or prev.get("lastSuccessAt"),
    }
    write_json_atomic(STATUS, st)


def clean_entry(e):
    """只保留实际字段；story 详情页 URL 由 publicId 按站点真实路径拼接（HTML 中可见 /story/<id>）。"""
    if not isinstance(e, dict):
        return None
    story = e.get("story") if isinstance(e.get("story"), dict) else {}
    title = story.get("title")
    public_id = story.get("publicId")
    if not title or not public_id:
        return None
    cover = e.get("cover") if isinstance(e.get("cover"), dict) else None
    cover_out = None
    if cover and cover.get("url"):
        u = cover["url"]
        if isinstance(u, str) and u.startswith("/"):
            u = BASE + u
        cover_out = {
            "url": u,
            "width": cover.get("width"),
            "height": cover.get("height"),
        }
    names = e.get("sourceNames")
    if not isinstance(names, list):
        names = []
    names = [n for n in names if isinstance(n, str) and n.strip()]
    badges = e.get("badges")
    if not isinstance(badges, list):
        badges = []
    badges = [b for b in badges if isinstance(b, (str, int, float)) or b is None]
    return {
        "rank": e.get("rank"),
        "title": title,
        "summary": e.get("summary") if isinstance(e.get("summary"), str) else None,
        "latest": e.get("latest") if isinstance(e.get("latest"), str) else None,
        "heat": e.get("heat"),
        "trend": e.get("trend") if isinstance(e.get("trend"), str) else None,
        "trendPct": e.get("trendPct"),
        "badges": badges,
        "sourceCount": e.get("sourceCount"),
        "participantCount": e.get("participantCount"),
        "sourceNames": names[:12],
        "storyId": public_id,
        "url": f"{BASE}/story/{public_id}",
        "cover": cover_out,
    }


def validate(entries):
    if not isinstance(entries, list) or not entries:
        return False
    for e in entries:
        if not isinstance(e, dict):
            return False
        if not e.get("title") or not e.get("storyId") or not e.get("url"):
            return False
        if not isinstance(e.get("rank"), int):
            return False
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--max-age", type=int, default=0,
                    help="上次成功抓取距今不足该秒数时跳过（默认 0 = 总是抓取）")
    args = ap.parse_args()

    prev = read_json(OUT)
    if args.max_age and prev and prev.get("fetchedAt"):
        try:
            age = (now_local() - dt.datetime.fromisoformat(prev["fetchedAt"])).total_seconds()
            if 0 <= age < args.max_age:
                log(f"上次成功抓取于 {prev['fetchedAt']}（{int(age)}s 前），未超过 --max-age，跳过")
                return 0
        except Exception:  # noqa: BLE001
            pass

    fetched_at = now_local()
    try:
        root, src_url = load_hot_root()
        # 外层可能是 {hot, expiresAt}；hot 内含 entries / windowHours / computedAt
        wrap = find_payload(root, ["hot"]) or {}
        hot = wrap.get("hot") if isinstance(wrap.get("hot"), dict) else None
        payload = hot if (hot and "entries" in hot) else find_payload(root, ["entries", "windowHours"])
        if payload is None:
            payload = find_payload(root, ["entries"])
        if payload is None:
            raise RuntimeError("解码结果中未找到 entries")
        expires_at = wrap.get("expiresAt") if wrap else payload.get("expiresAt")
        raw_entries = payload.get("entries") or []
        entries = []
        for e in raw_entries:
            c = clean_entry(e)
            if c:
                entries.append(c)
        entries.sort(key=lambda x: (x.get("rank") is None, x.get("rank") if isinstance(x.get("rank"), int) else 10**9))
        if not validate(entries):
            raise RuntimeError(f"条目校验失败（解析到 {len(entries)} 条）")
        computed = payload.get("computedAt")
        out = {
            "schemaVersion": 1,
            "fetchedAt": fetched_at.isoformat(),
            "timezone": "Asia/Shanghai",
            "windowHours": payload.get("windowHours"),
            "computedAt": computed,
            "computedAtLocal": utc_to_local(computed) if isinstance(computed, str) else None,
            "expiresAt": expires_at,
            "entryCount": len(entries),
            "entries": entries,
            "fetchedFrom": src_url,
        }
        write_json_atomic(OUT, out)
        write_status(True, f"成功：{len(entries)} 条（windowHours={out.get('windowHours')}）",
                     fetched_at=fetched_at.isoformat())
        log(f"已写入 {OUT}（{len(entries)} 条，from {src_url}）")
        return 0
    except Exception as e:  # noqa: BLE001
        write_status(False, f"失败：{e}")
        log(f"抓取失败，保留旧数据：{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
