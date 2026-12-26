#!/usr/bin/env python3
"""抓取 AI HOT 大模型排行榜（https://aihot.news/leaderboard）→ data/leaderboard.json

数据获取方式（优先结构化数据）：
  aihot.news 是 React Router v7 SSR 站点，没有公开的排行榜 JSON API（/agent 页明确说
  “模型榜目前只有网页”）。但每个路由都有 single-fetch 数据端点 `<path>.data`，返回
  turbo-stream 编码的 loader 数据（与页面 SSR 内嵌的
  `window.__reactRouterContext.streamController.enqueue(...)` 完全同源）。本脚本：
    1) 先请求 `<path>.data`；
    2) 失败时回退抓 HTML，解析内嵌的 turbo-stream；
  然后解码成普通 JSON，只保存实际抓到的字段，不做任何推算或补全。

  数据格式（两种都支持）：
    - 旧格式（≤2026-10-04）：每个榜单路由各自返回 {board, entries, tabs, run}，
      entries[i] 内嵌 model/price/access。
    - 新格式（2026-10-05 起）：`leaderboard-boards` 布局路由一次返回
      {run, models: {slug: {model, price, access}}, boards: [{board, entries, filterEntries, pending}×5]}，
      entries[i] 只剩 slug/rank/score/sourceCount/coverage，模型名、厂商、上线日期、
      价格、国产/开源权重需按 slug 去 models 映射表关联。缺失字段保持 null，不推算。

输出：
  data/leaderboard.json                 最新一次成功抓取（原子写入）
  data/leaderboard/YYYY-MM-DD.json      当日历史快照（同日多次抓取则覆盖）
  data/leaderboard_status.json          最近一次抓取尝试的状态（成功/失败/原因）

失败兜底：
  - 综合榜抓不到/校验不过 → 不改动 leaderboard.json，退出码 1；
  - 部分分类榜失败 → 沿用上一份 json 中的该榜（标记 stale），退出码 2；
  - 构建脚本 build_site.py 只读本地 json，从不联网，所以抓取失败不影响建站。

用法：
  python3 fetch_leaderboard.py               # 抓取
  python3 fetch_leaderboard.py --max-age 3600  # 若上次成功抓取不足 3600 秒则跳过（退出 0）
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
OUT = os.path.join(DATA_DIR, "leaderboard.json")
HIST_DIR = os.path.join(DATA_DIR, "leaderboard")
STATUS = os.path.join(DATA_DIR, "leaderboard_status.json")

BASE = os.environ.get("LEADERBOARD_BASE", "https://aihot.news").rstrip("/")  # 环境变量仅用于测试失败兜底
LB_URL = BASE + "/leaderboard"
SOURCES_PATH = "/leaderboard/sources"
RULES_URL = BASE + "/leaderboard/rules"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
TZ = dt.timezone(dt.timedelta(hours=8), "Asia/Shanghai")
DEFAULT_TABS = [
    {"key": "overall", "name": "综合", "href": "/leaderboard"},
    {"key": "coding", "name": "编程", "href": "/leaderboard/category/coding"},
    {"key": "reasoning", "name": "推理", "href": "/leaderboard/category/reasoning"},
    {"key": "knowledge", "name": "知识", "href": "/leaderboard/category/knowledge"},
    {"key": "professional", "name": "专业办公", "href": "/leaderboard/category/professional"},
]
# 与 aihot 前端 bundle 中的映射保持一致（assets/leaderboard-*.js）
CONFIDENCE_LABELS = {"HIGH": "较充分", "MEDIUM": "持续积累", "LOW": "证据敏感"}
SOURCE_STATUS_LABELS = {"ranked": "参与排名", "cross_reference": "交叉参考", "observing": "观察中",
                        "reference_only": "仅供参考", "awaiting": "等待成绩"}


def log(*a):
    print("[leaderboard]", *a, file=sys.stderr)


def now_local():
    return dt.datetime.now(TZ).replace(microsecond=0)


def http_get(url, accept="*/*", retries=3, timeout=25):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept": accept,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Referer": LB_URL,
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


# ---------- turbo-stream 解码（React Router single fetch） ----------
_SPECIAL = {-1: None, -2: float("nan"), -3: float("-inf"), -4: -0.0, -5: None, -6: float("inf"), -7: None}


def turbo_decode(text):
    lines = [l for l in text.split("\n") if l.strip()]
    if not lines:
        raise ValueError("empty turbo-stream")
    arr = json.loads(lines[0])
    if not isinstance(arr, list):
        raise ValueError("unexpected turbo-stream root")
    cache = {}

    def v(i):
        if i in _SPECIAL:
            return _SPECIAL[i]
        if i in cache:
            return cache[i]
        x = arr[i]
        if isinstance(x, list):
            if x and isinstance(x[0], str):  # typed value e.g. ["D", ts]
                r = x[1] if x[0] == "D" and len(x) > 1 else {"__type": x[0], "raw": x[1:]}
                cache[i] = r
                return r
            r = []
            cache[i] = r
            r.extend(v(j) for j in x)
            return r
        if isinstance(x, dict):
            r = {}
            cache[i] = r
            for k, j in x.items():
                r[arr[int(k[1:])]] = v(j)
            return r
        cache[i] = x
        return x

    return v(0)


def extract_html_stream(html):
    parts = re.findall(r'streamController\.enqueue\((".*?")\);', html, re.S)
    if not parts:
        raise ValueError("HTML 中未找到内嵌 turbo-stream 数据")
    return "".join(json.loads(p) for p in parts)


def find_payload(obj, must_keys):
    """在解码结果中递归找到包含 must_keys 的 dict（兼容 .data 与 HTML 两种包装）。"""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if all(k in cur for k in must_keys):
                return cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


def load_route(path, must_keys):
    errors = []
    for kind, url in (("data", BASE + path.rstrip("/") + ".data"), ("html", BASE + path)):
        try:
            raw = http_get(url)
            text = raw if kind == "data" else extract_html_stream(raw)
            payload = find_payload(turbo_decode(text), must_keys)
            if payload is None:
                raise ValueError(f"解码结果中缺少字段 {must_keys}")
            return payload, url
        except Exception as e:  # noqa: BLE001
            errors.append(f"{kind}: {e}")
            log(f"{url} 解析失败：{e}")
        time.sleep(1)
    raise RuntimeError("; ".join(errors))


def load_root(path):
    """抓取并解码一个路由的完整 turbo-stream（.data 优先，失败回退 HTML）。返回 (decoded, url)。"""
    errors = []
    for kind, url in (("data", BASE + path.rstrip("/") + ".data"), ("html", BASE + path)):
        try:
            raw = http_get(url)
            text = raw if kind == "data" else extract_html_stream(raw)
            return turbo_decode(text), url
        except Exception as e:  # noqa: BLE001
            errors.append(f"{kind}: {e}")
            log(f"{url} 解析失败：{e}")
        time.sleep(1)
    raise RuntimeError("; ".join(errors))


def find_new_format(root):
    """新格式：找到同时含 models（映射）与 boards（列表）的 dict。找不到返回 None。"""
    stack = [root]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if isinstance(cur.get("boards"), list) and isinstance(cur.get("models"), (dict, list)):
                return cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


def index_models(models):
    """把 models（{slug: {...}} 或 [{...}]）规整成 {slug: {"model":{}, "price":..., "access":...}}。"""
    out = {}
    items = models.items() if isinstance(models, dict) else ((None, x) for x in (models or []))
    for key, rec in items:
        if not isinstance(rec, dict):
            continue
        m = rec.get("model") if isinstance(rec.get("model"), dict) else rec  # 兼容扁平记录
        slug = (m or {}).get("slug") or rec.get("slug") or key
        if slug:
            out[slug] = {"model": m or {}, "price": rec.get("price"), "access": rec.get("access")}
    return out


def resolve_entry(e, models):
    """把条目规整成旧格式（model 内嵌）。旧格式条目原样保留；新格式按 slug 关联 models。"""
    if not isinstance(e, dict):
        return e
    em = e.get("model") if isinstance(e.get("model"), dict) else {}
    slug = e.get("slug") or em.get("slug")
    ref = (models or {}).get(slug) or {}
    rm = ref.get("model") or {}
    out = dict(e)
    out["model"] = {k: (em.get(k) if em.get(k) is not None else rm.get(k))
                    for k in ("slug", "name", "provider", "releasedAt")}
    out["model"]["slug"] = slug
    for k in ("price", "access"):
        if out.get(k) is None:
            out[k] = ref.get(k)
    return out


def board_href(key):
    for t in DEFAULT_TABS:
        if t["key"] == key:
            return t["href"]
    return "/leaderboard" if key == "overall" else f"/leaderboard/category/{key}"


def validate_entries(entries):
    if not isinstance(entries, list) or not entries:
        return False
    for e in entries:
        if not isinstance(e, dict) or not isinstance(e.get("rank"), int):
            return False
        m = e.get("model") or {}
        if not m.get("name") or not m.get("slug"):
            return False
    return True


def clean_entry(e):
    m = e.get("model") or {}
    out = {
        "rank": e.get("rank"),
        "score": e.get("score"),
        "model": {k: m.get(k) for k in ("slug", "name", "provider", "releasedAt")},
        "detailUrl": f"{BASE}/leaderboard/{m.get('slug')}",
        "sourceCount": e.get("sourceCount"),
        "coverage": e.get("coverage"),
        "confidence": e.get("confidence"),
        "confidenceLabel": CONFIDENCE_LABELS.get(e.get("confidence"), e.get("confidence")),
        "stability": e.get("stability"),
        "price": e.get("price"),
        "access": e.get("access"),
    }
    return out


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return None


def write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def write_status(ok, message, fetched_at=None, partial=None):
    prev = read_json(STATUS) or {}
    st = {
        "lastAttemptAt": now_local().isoformat(),
        "ok": ok,
        "message": message,
        "lastSuccessAt": fetched_at or prev.get("lastSuccessAt"),
    }
    if partial:
        st["staleBoards"] = partial
    write_json_atomic(STATUS, st)


def utc_to_local(s):
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return t.astimezone(TZ).isoformat(timespec="seconds")
    except Exception:  # noqa: BLE001
        return None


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
    # 1) 综合榜（必需）
    models = {}          # slug -> {model, price, access}（新格式才有）
    prefetched = {}      # board key -> payload（新格式一次拿到全部榜单）
    fmt = "legacy"
    try:
        root, overall_url = load_root("/leaderboard")
        nf = find_new_format(root)
        if nf is not None:
            fmt = "models-map"
            models = index_models(nf.get("models"))
            for bp in nf.get("boards") or []:
                if isinstance(bp, dict) and isinstance(bp.get("board"), dict) and bp["board"].get("key"):
                    prefetched[bp["board"]["key"]] = bp
            overall = dict(prefetched.get("overall") or {})
            overall["run"] = nf.get("run")
            tabs = [{"key": k, "name": (p.get("board") or {}).get("name"), "href": board_href(k)}
                    for k, p in prefetched.items()]
        else:
            overall = find_payload(root, ("board", "entries"))
            if overall is None:
                raise ValueError("解码结果中缺少字段 ('board', 'entries')，且未识别到 models/boards 新格式")
            tabs = overall.get("tabs") or DEFAULT_TABS
        overall = dict(overall)
        overall["entries"] = [resolve_entry(e, models) for e in overall.get("entries") or []]
        if not validate_entries(overall.get("entries")):
            raise ValueError(f"综合榜 entries 为空或字段缺失（格式={fmt}）")
    except Exception as e:  # noqa: BLE001
        msg = f"综合榜抓取失败，保留上一份数据：{e}"
        log(msg)
        write_status(False, msg)
        return 1
    log(f"数据格式：{fmt}；models 映射 {len(models)} 个；预取榜单 {list(prefetched) or '无'}")

    prev_boards = {b.get("key"): b for b in (prev or {}).get("boards", [])}
    boards, stale = [], []
    for tab in tabs:
        key, href = tab.get("key"), tab.get("href") or ""
        if not key or not href.startswith("/"):
            continue
        try:
            if key == "overall" or href == "/leaderboard":
                payload, src_url = overall, overall_url
            elif key in prefetched:
                payload, src_url = prefetched[key], overall_url
            else:
                time.sleep(1.0)  # 礼貌间隔
                sub_root, src_url = load_root(href)
                nf2 = find_new_format(sub_root)
                if nf2 is not None:
                    models.update(index_models(nf2.get("models")))
                    payload = next((bp for bp in nf2.get("boards") or []
                                    if (bp.get("board") or {}).get("key") == key), None)
                else:
                    payload = find_payload(sub_root, ("board", "entries"))
                if payload is None:
                    raise ValueError(f"{href} 中未找到榜单 {key}")
            payload = dict(payload)
            payload["entries"] = [resolve_entry(e, models) for e in payload.get("entries") or []]
            payload["filterEntries"] = [resolve_entry(e, models) for e in payload.get("filterEntries") or []]
            if not validate_entries(payload.get("entries")):
                raise ValueError("entries 为空或字段缺失")
            b = payload.get("board") or {}
            boards.append({
                "key": key,
                "name": tab.get("name") or b.get("name") or key,
                "title": b.get("title"),
                "description": b.get("description"),
                "howToRead": b.get("howToRead"),
                "sourceCount": b.get("sourceCount"),
                "operatorCount": b.get("operatorCount"),
                "modelCount": b.get("modelCount"),
                "url": BASE + href,
                "fetchedFrom": src_url,
                "fetchedAt": fetched_at.isoformat(),
                "runId": (payload.get("run") or {}).get("id"),
                "entries": [clean_entry(e) for e in payload["entries"]],
                "filterEntries": [clean_entry(e) for e in (payload.get("filterEntries") or [])
                                  if isinstance(e, dict) and (e.get("model") or {}).get("slug")],
            })
        except Exception as e:  # noqa: BLE001
            log(f"榜单 {key} 抓取失败：{e}")
            if key in prev_boards:
                ob = dict(prev_boards[key])
                ob["stale"] = True
                boards.append(ob)
                stale.append(key)
            else:
                stale.append(key)

    # 2) 评测来源（可选，失败沿用旧值）
    sources = None
    try:
        time.sleep(1.0)
        sp, _ = load_route(SOURCES_PATH, ("groups", "rankedCount"))
        groups = []
        for g in sp.get("groups") or []:
            groups.append({
                "key": g.get("key"), "name": g.get("name"), "blurb": g.get("blurb"),
                "sources": [{
                    "key": s.get("key"), "name": s.get("name"), "operator": s.get("operator"),
                    "description": s.get("description"), "status": s.get("status"),
                    "statusLabel": SOURCE_STATUS_LABELS.get(s.get("status"), s.get("status")),
                    "budget": s.get("budget"),
                } for s in g.get("sources") or []],
            })
        sources = {"rankedCount": sp.get("rankedCount"), "totalCount": sp.get("totalCount"),
                   "url": BASE + SOURCES_PATH, "groups": groups}
    except Exception as e:  # noqa: BLE001
        log(f"评测来源页抓取失败（沿用上一份）：{e}")
        sources = (prev or {}).get("sources")
        stale.append("sources")

    run = dict(overall.get("run") or {})
    if run.get("generatedAt"):
        run["generatedAtLocal"] = utc_to_local(run["generatedAt"])
    data = {
        "schemaVersion": 1,
        "fetchedAt": fetched_at.isoformat(),
        "timezone": "Asia/Shanghai",
        "source": {
            "name": "AI HOT 排行榜",
            "url": LB_URL,
            "sourcesUrl": BASE + SOURCES_PATH,
            "rulesUrl": RULES_URL,
            "method": "React Router single-fetch .data（turbo-stream）解码；失败回退 HTML 内嵌数据",
            "format": fmt,
        },
        "run": run,
        "labels": {"confidence": CONFIDENCE_LABELS, "sourceStatus": SOURCE_STATUS_LABELS},
        "boards": boards,
        "sources": sources,
    }
    write_json_atomic(OUT, data)
    write_json_atomic(os.path.join(HIST_DIR, f"{fetched_at.date().isoformat()}.json"), data)
    summary = ", ".join(f"{b['name']}{len(b['entries'])}" for b in boards)
    if stale:
        msg = f"部分成功：{summary}；沿用旧数据/缺失：{', '.join(stale)}"
        log(msg)
        write_status(False, msg, fetched_at.isoformat(), stale)
        print(f"[leaderboard] data/leaderboard.json 已更新（部分）：{summary}")
        return 2
    write_status(True, f"成功：{summary}", fetched_at.isoformat())
    print(f"[leaderboard] data/leaderboard.json 已更新 @ {fetched_at.isoformat()}：{summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
