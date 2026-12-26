#!/usr/bin/env python3
"""抓取 a16z「Top 100 Gen AI Consumer Apps」→ data/a16z-apps.json

官方榜单（第 7 期起）把 Web / Mobile / 消费支出三张 Top 50 画成图片，
页面没有可解析的名次表格。本脚本：

  1. 从 a16z.com/100-gen-ai-apps-N/ 探测最新一期（也可用环境变量 A16Z_APPS_URL）；
  2. 下载文中三张榜单图，按图片字节 SHA-256 对照已核对过的转写
     （转写来自这些图片本身，不是估算；哈希不符则不用这份转写）；
  3. 产品官网只从该页文末 “Links” 目录按名称匹配，匹配不到则为 null，不猜测母公司；
  4. 图表未印出的流量/金额一律 value=null，不编造；
  5. 若图片哈希不认识，且页面也没有表格，则尝试 tesseract 对单元格做 OCR，
     只有三榜都凑满 50 个、且名称能对上该页链接目录时才覆盖旧数据；
     否则保留 data/a16z-apps.json，退出码 1。

用法：
  python3 fetch_a16z_apps.py
  python3 fetch_a16z_apps.py --max-age 604800   # 距上次成功不足 7 天则跳过
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
OUT = os.path.join(DATA_DIR, "a16z-apps.json")
HIST_DIR = os.path.join(DATA_DIR, "a16z-apps")
STATUS = os.path.join(DATA_DIR, "a16z-apps-status.json")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
TZ = dt.timezone(dt.timedelta(hours=8), "Asia/Shanghai")

# 榜单图上的产品名（按官方图从左到右、从上到下）。仅当下载到的 PNG 字节
# SHA-256 与下列哈希一致时才采用，避免把过期转写套到新图上。
KNOWN_CHARTS = {
    # Top-Gen-AI-Web-Top-50-List-v2-2.png  （Similarweb, August 2026）
    "6dc7d69f5ac83cafd50a5921854d652025abe177d90982fc079a597fd7bb529b": [
        "ChatGPT", "Gemini", "Claude", "Canva", "DeepSeek", "Grok", "Notion",
        "character.ai", "Gemini Notebook", "Doubao", "Google AI Studio", "Perplexity",
        "Magnific", "Lovable", "Figma", "Copilot", "Quark", "Google Labs", "Suno",
        "remove.bg", "Kimi", "CapCut", "Superhuman", "Qwen", "ElevenLabs", "Arena",
        "QuillBot", "Higgsfield", "Hugging Face", "TurboScribe", "Meta AI", "Emochi",
        "Z.ai", "Gamma", "Cursor", "Photoroom", "Duck.ai", "Manus", "ZeroGPT",
        "OpenRouter", "Picsart", "SEAART.AI", "Venice", "Google Antigravity", "Adot",
        "Base44", "OpenEvidence", "Replit", "Kling AI", "Genspark",
    ],
    # Top-Gen-AI-Apps-Top-50-List-3.png  （Sensor Tower, August 2026）
    "83bac518cd68c08116484a5326d7bddb1b5b02b8f9b7ba3beead5b0de678201e": [
        "ChatGPT", "CapCut", "Gemini", "Canva", "AI Gallery", "Copilot", "Doubao",
        "Picsart", "Dola", "Microsoft Edge", "Meituan", "Claude", "Yandex", "DeepSeek",
        "QQ浏览器", "Goodnotes", "Edits, an instagram app", "Meta AI", "Grok",
        "Adobe Lightroom", "Seekee", "VN", "Remini", "Baidu AI Search", "Perplexity",
        "Meitu", "Facemoji", "Notion", "Wink", "Hypic", "Adobe Express", "Microsoft Bing",
        "YouCut", "Polish", "Gemini Notebook", "Papago", "Gauth", "Hi Translate",
        "BeautyPlus", "BeautyCam", "character.ai", "SNOW", "FaceApp", "NOVA",
        "Photoroom", "Qwen", "Suno", "Faceu", "Photomath", "Emochi",
    ],
    # Top-Gen-AI-Apps-Top-50-List-1.png  （YipitData；图注写明 Gemini 因无法从 Google 收入中拆出而未入榜）
    "fa0f28d451d13e9eda23ccaf355de05c02e379a9dc71d61513a9a3a1fe5afe2b": [
        "OpenAI", "Anthropic", "Canva", "Superhuman", "Higgsfield", "Replit", "Suno",
        "Lovable", "Perplexity", "ElevenLabs", "Midjourney", "OpenArt", "OpenRouter",
        "Otter.ai", "Figma", "PLAUD", "Notion", "Reface", "Manus", "Speechify",
        "Descript", "Zeely", "HeyGen", "Jumpspeak", "Runway", "Kling AI", "Topaz Labs",
        "InVideo", "Topview", "Gamma", "Meshy.ai", "QuillBot", "NovelAI", "JustDone",
        "Fireflies.ai", "Sudowrite", "Jasper", "Photoroom", "Hugging Face", "Genspark",
        "Evoto AI", "MiniMax", "Beautiful.ai", "fal", "n8n", "Cognition", "FaceApp",
        "Moises", "Synthesia", "Nous Research",
    ],
}

# 图上的写法与文末链接目录不一致、但核对过是同一产品时才做别名。
ALIAS_NORM = {
    "seaartai": "seaart",
    "qq浏览器": "qqbrowser",
    "editsaninstagramapp": "edits",
}


def log(*a):
    print("[a16z-apps]", *a, file=sys.stderr)


def now_local():
    return dt.datetime.now(TZ).replace(microsecond=0)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return None


def write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-a16z-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_status(ok, message, fetched_at=None):
    prev = read_json(STATUS) or {}
    st = {
        "ok": bool(ok),
        "at": now_local().isoformat(),
        "message": message,
        "lastSuccessAt": fetched_at or prev.get("lastSuccessAt"),
    }
    try:
        write_json_atomic(STATUS, st)
    except Exception as e:  # noqa: BLE001
        log(f"写状态失败：{e}")


def http_get(url, retries=3, timeout=30, accept="*/*"):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": accept,
                "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                return body, r.geturl()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (404, 410):
                raise
            log(f"GET {url} 失败（第 {i + 1}/{retries} 次）：{e}")
            time.sleep(1.5 * (i + 1))
        except (urllib.error.URLError, TimeoutError, RuntimeError, OSError) as e:
            last = e
            log(f"GET {url} 失败（第 {i + 1}/{retries} 次）：{e}")
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"GET {url} 最终失败：{last}")


def norm(s):
    s = (s or "").lower().replace("&amp;", "&")
    out = []
    for ch in s:
        if ch.isalnum() or "\u4e00" <= ch <= "\u9fff":
            out.append(ch)
    key = "".join(out)
    return ALIAS_NORM.get(key, key)


def unescape(s):
    return (s or "").replace("&amp;", "&").replace("&mdash;", "—").replace("&#038;", "&").replace("&nbsp;", " ")


def discover(explicit=None):
    """返回 (url, html_text)。显式 URL 优先；否则从第 7 期向上探测到 404。"""
    if explicit:
        body, final = http_get(explicit)
        return final, body.decode("utf-8", "replace")
    env = os.environ.get("A16Z_APPS_URL", "").strip()
    if env:
        body, final = http_get(env)
        return final, body.decode("utf-8", "replace")
    found = None
    for n in range(7, 16):
        url = f"https://a16z.com/100-gen-ai-apps-{n}/"
        try:
            body, final = http_get(url, retries=2)
        except urllib.error.HTTPError as e:
            if e.code in (404, 410) and found:
                break
            if e.code in (404, 410):
                continue
            raise
        html = body.decode("utf-8", "replace")
        if re.search(r"Top 100", html, re.I) and re.search(r"Gen AI|Consumer AI", html, re.I):
            found = (final, html, n)
            log(f"发现第 {n} 期：{final}")
        elif found:
            break
    if not found:
        raise RuntimeError("没有找到 a16z Top 100 Gen AI Consumer Apps 页面")
    return found[0], found[1]


def parse_meta(url, html):
    title_m = re.search(r"<title>([^<]+)</title>", html, re.I)
    title = unescape(re.sub(r"\s*\|\s*Andreessen Horowitz\s*$", "", title_m.group(1)).strip()) if title_m else ""
    title = re.sub(r"\s+", " ", title)
    ed = None
    m = re.search(r"(\d+)(?:st|nd|rd|th)\s+Edition", title, re.I)
    if not m:
        m = re.search(r"100-gen-ai-apps-(\d+)", url)
    if m:
        ed = int(m.group(1))
    pub = None
    m = re.search(r'property="article:published_time"\s+content="([^"]+)"', html)
    if not m:
        m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', html)
    if m:
        pub = m.group(1)
    author = "Olivia Moore" if "Olivia Moore" in html else None
    return {"title": title, "edition": ed, "publishedAt": pub, "author": author, "url": url}


def parse_links(html):
    """文末 Links 目录。同一名称可能出现多次（网页 / 商店），全部保留。"""
    i = html.find("Links:")
    if i < 0:
        return []
    chunk = html[i:i + 80000]
    # 截到下一大节之前（作者介绍通常紧跟其后）
    end = chunk.find("Olivia_Moore")
    if end > 0:
        chunk = chunk[:end]
    out = []
    for href, label in re.findall(r'<a href="([^"]+)"[^>]*>([^<]+)</a>', chunk):
        label = unescape(label).strip()
        href = unescape(href).strip()
        if not label or not href.startswith("http"):
            continue
        out.append({"label": label, "url": href})
    return out


def classify_alt(alt):
    a = unescape(alt).lower()
    if "revenue" in a or "spend" in a:
        return "spend"
    if "mobile" in a:
        return "mobile"
    if "web" in a or "visit" in a:
        return "web"
    return None


def _attr(tag, name):
    dq = chr(34)
    sq = chr(39)
    pat = (
        r"\b" + re.escape(name) + r"\s*=\s*(?:"
        + dq + r"([^" + dq + r"]*)" + dq
        + "|" + sq + r"([^" + sq + r"]*)" + sq + ")"
    )
    m = re.search(pat, tag, re.I)
    if not m:
        return None
    return m.group(1) if m.group(1) is not None else m.group(2)


def parse_charts(html):
    """Return {key: {url, alt}}. Alt may use single quotes."""
    found = {}
    for m in re.finditer(r"<img\b[^>]*>", html, re.I):
        tag = m.group(0)
        alt = _attr(tag, "alt")
        src = _attr(tag, "src")
        if not alt or not src:
            continue
        alt = unescape(alt)
        if "top 50" not in alt.lower():
            continue
        key = classify_alt(alt)
        if not key or key in found:
            continue
        found[key] = {"url": unescape(src), "alt": alt}
    return found


def is_store(url):
    u = url or ""
    return "apps.apple.com" in u or "play.google.com" in u


def pick_link(name, board, links):
    key = norm(name)
    cands = [lk for lk in links if norm(lk["label"]) == key]
    if not cands:
        return None
    if board == "mobile":
        stores = [c for c in cands if is_store(c["url"])]
        if stores:
            return stores[0]
    else:
        webs = [c for c in cands if not is_store(c["url"])]
        if webs:
            return webs[0]
    return cands[0]


def official_name(chart_name, link):
    """链接目录里的写法优先（ASCII、且不是图上更长的说明短语）。"""
    if not link:
        return chart_name
    if re.search(r"[\u4e00-\u9fff]", chart_name) or "," in chart_name:
        return chart_name
    return link["label"]


BOARD_META = {
    "web": {
        "name": "网页",
        "title": "Top 50 Gen AI Web Products",
        "order": 1,
        "metric": {
            "label": "月独立访问量",
            "name": "unique monthly visits",
            "provider": "Similarweb",
            "period": "August 2026",
            "value": None,
            "unit": None,
            "note": "官方榜单图只公布名次，未印出具体访问量",
        },
        "note": "按 Similarweb 月独立访问量排名（图表脚注：August 2026）。生成式 AI 须是产品体验的核心。",
    },
    "mobile": {
        "name": "移动",
        "title": "Top 50 Gen AI Mobile Apps",
        "order": 2,
        "metric": {
            "label": "月活跃用户",
            "name": "monthly active users",
            "provider": "Sensor Tower",
            "period": "August 2026",
            "value": None,
            "unit": None,
            "note": "官方榜单图只公布名次，未印出具体月活",
        },
        "note": "按 Sensor Tower 月活跃用户排名（图表脚注：August 2026）。",
    },
    "spend": {
        "name": "消费支出",
        "title": "Top 50 Consumer AI Apps by Monthly Revenue",
        "order": 3,
        "metric": {
            "label": "观察到的美国消费者卡消费 / 月收入",
            "name": "observed U.S. consumer card spend",
            "provider": "YipitData",
            "period": None,
            "value": None,
            "unit": None,
            "note": "图表脚注只写 Source: YipitData，没有公布金额，也没有单列统计月份。样本是面板而非普查，不能当成公司总收入。",
        },
        "note": "按 YipitData 观察到的美国消费者卡消费排名。图表脚注：Gemini is excluded because its revenue could not be reliably separated from Google's broader consumer revenue.",
    },
}

# 榜单图直接印的是公司字标、而不是产品名时，company 取该字标；其余不推测母公司。
COMPANY_LABELS = {"OpenAI", "Anthropic"}


def entries_from_names(names, board, links, article_url):
    if len(names) != 50:
        raise RuntimeError(f"{board} 需要 50 条，实际 {len(names)}")
    metric = dict(BOARD_META[board]["metric"])
    rows = []
    for i, raw in enumerate(names, 1):
        link = pick_link(raw, board, links)
        name = official_name(raw, link)
        company = name if name in COMPANY_LABELS or raw in COMPANY_LABELS else None
        rows.append({
            "rank": i,
            "name": name,
            "chartName": raw,
            "company": company,
            "category": BOARD_META[board]["name"],
            "categoryKey": board,
            "metric": metric,
            "homepage": link["url"] if link else None,
            "homepageLabel": link["label"] if link else None,
            "sourceUrl": article_url,
        })
    return rows


def ocr_names(png_bytes):
    """哈希对不上时的退路。没有 tesseract 或认不满 50 个链接目录内的名字就失败。"""
    if subprocess.call(["bash", "-lc", "command -v tesseract >/dev/null"]) != 0:
        raise RuntimeError("图片哈希不在已核对列表，且本机没有 tesseract，无法读取新榜单图")
    try:
        from PIL import Image  # noqa: WPS433
    except ImportError as e:
        raise RuntimeError("需要 Pillow 才能 OCR 新榜单图") from e
    import io
    im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    # 与第 7 期版式相同的 5×10 网格；版式一变就认不出，宁可不覆盖旧数据
    centers = []
    g = im.convert("L")
    px = g.load()
    w, h = im.size
    in_g = False
    s = e = 0
    for y in range(h):
        dark = sum(1 for x in range(30, 140) if px[x, y] < 140)
        if dark >= 2:
            if not in_g:
                s = y
                in_g = True
            e = y
        elif in_g:
            if 6 <= e - s <= 40:
                centers.append((s + e) // 2)
            in_g = False
    if len(centers) != 10:
        raise RuntimeError(f"OCR 网格行数不是 10（{len(centers)}），放弃以免认错")
    cols = [60, 450, 840, 1230, 1610]
    names = []
    for ci, x0 in enumerate(cols):
        for cy in centers:
            cell = im.crop((x0 + 110, cy - 26, min(w - 2, x0 + 370), cy + 26))
            cell = cell.resize((cell.width * 3, cell.height * 3), Image.Resampling.LANCZOS)
            fd, tmp = tempfile.mkstemp(suffix=".png")
            os.close(fd)
            try:
                cell.save(tmp)
                r = subprocess.run(
                    ["tesseract", tmp, "stdout", "--psm", "7", "-l", "eng"],
                    capture_output=True, text=True, timeout=20,
                )
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            text = " ".join((r.stdout or "").split())
            text = re.sub(r"^[^A-Za-z0-9\u4e00-\u9fff]+", "", text).strip(" .|")
            names.append(text)
    if len(names) != 50 or any(len(n) < 2 for n in names):
        raise RuntimeError("OCR 没有得到 50 个可读名称")
    return names


def build_boards(charts, pngs, links, article_url):
    boards = []
    used_known = True
    for key in ("web", "mobile", "spend"):
        if key not in charts or key not in pngs:
            raise RuntimeError(f"页面上没有找到{key}榜单图")
        digest = hashlib.sha256(pngs[key]).hexdigest()
        names = KNOWN_CHARTS.get(digest)
        how = "sha256-verified chart transcription"
        if not names:
            used_known = False
            log(f"{key} 图 SHA-256 {digest[:12]}… 不在已核对列表，尝试 OCR")
            names = ocr_names(pngs[key])
            # OCR 结果必须能在链接目录里对上绝大多数，否则视为不可信
            matched = sum(1 for n in names if pick_link(n, key, links))
            if matched < 40:
                raise RuntimeError(f"{key} OCR 仅 {matched}/50 能对上页面链接目录，放弃以免写入错误名次")
            how = "tesseract ocr + link-directory check"
        meta = BOARD_META[key]
        boards.append({
            "key": key,
            "name": meta["name"],
            "title": meta["title"],
            "order": meta["order"],
            "chartUrl": charts[key]["url"],
            "chartAlt": charts[key]["alt"],
            "chartSha256": digest,
            "extract": how,
            "metric": meta["metric"],
            "note": meta["note"],
            "entries": entries_from_names(names, key, links, article_url),
        })
    return boards, used_known


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--max-age", type=int, default=0,
                    help="上次成功抓取距今不足该秒数时跳过（默认 0 = 总是抓取）。每周更新用 604800")
    ap.add_argument("--url", default="", help="指定榜单文章 URL，跳过期次探测")
    args = ap.parse_args()

    prev = read_json(OUT)
    if args.max_age and prev and prev.get("fetchedAt"):
        try:
            age = (now_local() - dt.datetime.fromisoformat(prev["fetchedAt"])).total_seconds()
            if 0 <= age < args.max_age and prev.get("boards"):
                log(f"上次成功抓取于 {prev['fetchedAt']}（{int(age)}s 前），未超过 --max-age {args.max_age}s，跳过")
                return 0
        except Exception:  # noqa: BLE001
            pass
    elif args.max_age and not (prev and prev.get("boards")):
        log("没有可用的旧数据，忽略 --max-age，开始抓取")

    fetched_at = now_local()
    try:
        url, html = discover(args.url.strip() or None)
        meta = parse_meta(url, html)
        links = parse_links(html)
        if len(links) < 30:
            raise RuntimeError(f"文末链接目录过少（{len(links)}），页面结构可能变了")
        charts = parse_charts(html)
        log("榜单图：" + ", ".join(f"{k}={charts[k]['url'].rsplit('/', 1)[-1]}" for k in charts))
        pngs = {}
        for key, info in charts.items():
            blob, _ = http_get(info["url"], accept="image/png,image/*")
            if len(blob) < 5000:
                raise RuntimeError(f"{key} 图片过小（{len(blob)} bytes）")
            pngs[key] = blob
            log(f"{key} {len(blob)} bytes sha256={hashlib.sha256(blob).hexdigest()[:16]}")
        boards, known = build_boards(charts, pngs, links, meta["url"])
        for b in boards:
            homes = sum(1 for e in b["entries"] if e.get("homepage"))
            log(f"{b['name']} {len(b['entries'])} 条，其中 {homes} 条匹配到文末官网")
        data = {
            "schemaVersion": 1,
            "fetchedAt": fetched_at.isoformat(),
            "timezone": "Asia/Shanghai",
            "edition": {
                "number": meta["edition"],
                "title": meta["title"],
                "url": meta["url"],
                "publishedAt": meta["publishedAt"],
                "author": meta["author"],
                "publisher": "Andreessen Horowitz (a16z)",
            },
            "source": {
                "name": "a16z Top 100 Gen AI Consumer Apps",
                "url": meta["url"],
                "method": (
                    "下载官方榜单图，SHA-256 命中已核对转写后采用；"
                    "官网仅从同一篇文章文末 Links 目录按名称匹配；"
                    "图表未给出的数值保持 null"
                    + ("" if known else "；本次有榜单图哈希未命中，已用 OCR 并要求对上链接目录")
                ),
            },
            "linksDirectoryCount": len(links),
            "boards": boards,
        }
        write_json_atomic(OUT, data)
        write_json_atomic(os.path.join(HIST_DIR, fetched_at.date().isoformat() + ".json"), data)
        summary = ", ".join(f"{b['name']}{len(b['entries'])}" for b in boards)
        msg = f"成功：第 {meta['edition']} 期 {summary}"
        write_status(True, msg, fetched_at.isoformat())
        print(f"[a16z-apps] data/a16z-apps.json 已更新 @ {fetched_at.isoformat()}：{msg}")
        return 0
    except Exception as e:  # noqa: BLE001
        log(f"抓取失败，保留旧数据：{e}")
        write_status(False, f"失败，保留旧数据：{e}", (prev or {}).get("fetchedAt"))
        return 1


if __name__ == "__main__":
    sys.exit(main())
