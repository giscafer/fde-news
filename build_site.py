#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FDE 日报 → 静态网页站点生成器

把 reports/*.md 转换为自包含的静态站点：
  public/index.html              # 单页应用：默认「过去48小时热点」+ 今日日报入口；左侧目录树
  public/reports/<date>.html     # 每日独立早报页（供直接分享）
  public/weekly.html             # 周报索引（最新在上）
  public/weekly/<YYYY-Www>.html  # 单期周报
  public/monthly.html            # 月报索引（最新在上）
  public/monthly/<YYYY-MM>.html  # 单期月报

用法: python3 build_site.py
依赖: Python 标准库（无第三方依赖）
"""

import os
import re
import glob
import shutil
import calendar
import json
import hashlib
import html as html_lib
import datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.abspath(__file__))
REPORTS_DIR = os.path.join(ROOT, "reports")
PUBLIC_DIR = os.path.join(ROOT, "public")
REPORTS_PUB = os.path.join(PUBLIC_DIR, "reports")
WEEKLY_DIR = os.path.join(REPORTS_DIR, "weekly")
MONTHLY_DIR = os.path.join(REPORTS_DIR, "monthly")
WEEKLY_PUB = os.path.join(PUBLIC_DIR, "weekly")
MONTHLY_PUB = os.path.join(PUBLIC_DIR, "monthly")
ARCHIVE_DAILY_DIR = os.path.join(ROOT, "archive", "daily")
ARCHIVE_MONTHLY_DIR = os.path.join(ROOT, "archive", "monthly")

# 保留规则（滚动窗口，按 Asia/Shanghai 当天）：
#   每日早报：只发布最近 1 个日历月，即日期 >= 今天减 1 个月（含当天对应日）
#   月度汇总：发布最近 6 个日历月，即月份 >= 今天所在月往前推 6 个月
#   周报：不做保留清理
DAILY_RETENTION_MONTHS = 1
MONTHLY_RETENTION_MONTHS = 6

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
WEEK_KEY_RE = re.compile(r"^(\d{4})-W(\d{2})$")
MONTH_KEY_RE = re.compile(r"^(\d{4})-(\d{2})$")
URL_RE = re.compile(r"https?://[^\s)｜><`]+")

# 章节名 → 强调色 class（样式统一用单一 accent，保留 class 便于 TOC 锚点）
SECTION_ACCENT = [
    (re.compile(r"AI\s*Agent|Agent\s*动态"), "accent-agent"),
    (re.compile(r"大模型|模型版本"), "accent-llm"),
    (re.compile(r"Ontology|Palantir"), "accent-ontology"),
    (re.compile(r"Harness"), "accent-harness"),
    (re.compile(r"论文|arXiv"), "accent-paper"),
    (re.compile(r"GitHub|Trending|开源项目"), "accent-github"),
    (re.compile(r"工具|工程实践"), "accent-tools"),
    (re.compile(r"风险|安全"), "accent-risk"),
    (re.compile(r"AI\s*制药|制药|药物发现|Drug\s*Discovery"), "accent-pharma"),
    (re.compile(r"投融资|融资|并购"), "accent-funding"),
    (re.compile(r"AI\s*办公|AI-Native|人机混合|混合\s*IM"), "accent-tools"),
    (re.compile(r"本期头条|总述|趋势"), "accent-hl"),
    (re.compile(r"要点"), "accent-hl"),
]


def section_class(name: str) -> str:
    for pat, cls in SECTION_ACCENT:
        if pat.search(name):
            return cls
    return "accent-default"


def clean_url(u: str) -> str:
    return u.rstrip(">。，；、）)")


def inline(text: str) -> str:
    """行内格式：**粗体** -> <strong>；[文本](url) 与裸 URL -> 可点击链接。"""
    text = html_lib.escape(text, quote=False)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    holders = []

    def _hold_md(m):
        holders.append((m.group(1), m.group(2)))
        return f"\x00MDL{len(holders) - 1}\x00"

    text = re.sub(
        r"\[([^\]]+)\]\(((?:https?://|/|\./|\.\./)[^)\s]+)\)",
        _hold_md,
        text,
    )
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = URL_RE.sub(
        lambda m: (
            f'<a href="{clean_url(m.group(0))}" target="_blank" rel="noopener">'
            f"{clean_url(m.group(0))}</a>"
        ),
        text,
    )
    for i, (label, url) in enumerate(holders):
        label_html = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", label)
        href = html_lib.escape(url, quote=True)
        tgt = ' target="_blank" rel="noopener"' if re.match(r"https?://", url) else ""
        text = text.replace(f"\x00MDL{i}\x00", f'<a href="{href}"{tgt}>{label_html}</a>')
    return text


def parse_list(body):
    items = []
    cur = None
    for raw in body:
        s = raw.rstrip()
        if s.startswith("- "):
            if cur:
                items.append(cur)
            cur = {"head": s[2:].strip(), "subs": []}
        elif re.match(r"^\s+-\s+", s):
            if cur is not None:
                cur["subs"].append(re.sub(r"^\s+-\s+", "", s))
        elif cur is not None and s.strip():
            if s.strip() in ("---", "***", "___"):
                break
            if s.strip().startswith("*本早报") or s.strip().startswith("*本报告"):
                break
            cur["subs"].append(s.strip())
    if cur:
        items.append(cur)
    return items


def parse_section_payload(body):
    """Split a section body into lead paragraphs, an optional table, and list items."""
    lead, table, list_lines = [], [], []
    mode = "lead"
    for raw in body:
        st = raw.strip()
        if not st:
            continue
        if st.startswith("|"):
            mode = "table"
            cells = [c.strip() for c in st.strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                continue
            if table:
                ncols = len(table[0])
                if ncols and len(cells) > ncols:
                    cells = cells[: ncols - 1] + [" | ".join(cells[ncols - 1 :])]
            table.append(cells)
        elif raw.startswith("- ") or (mode == "list" and re.match(r"^\s+-\s+", raw)):
            mode = "list"
            list_lines.append(raw.rstrip())
        elif mode == "list":
            list_lines.append(raw.rstrip())
        else:
            lead.append(st)
    items = parse_list(list_lines) if list_lines else []
    return lead, table, items


def parse_report(md: str):
    lines = md.splitlines()
    title = next((l[2:].strip() for l in lines if l.startswith("# ")), "FDE 日报")
    # 产品名统一展示：历史报告仍可能是「Agent 开发早报」
    display_title = title
    if title.startswith("Agent 开发早报"):
        display_title = title.replace("Agent 开发早报", "FDE 日报", 1)
    date = DATE_RE.search(title)
    date = date.group(0) if date else ""

    # 标题下的 blockquote 编辑说明
    editor_note = []
    for l in lines:
        if l.startswith("# "):
            continue
        if l.startswith(">"):
            editor_note.append(l.lstrip("> ").strip())
            continue
        if l.strip() == "" or l.strip() == "---":
            if editor_note:
                continue
            continue
        if l.startswith("## "):
            break
        break

    parts = []
    cur_name, buf = None, []
    for l in lines:
        if l.startswith("## "):
            if cur_name is not None:
                parts.append((cur_name, buf))
            cur_name = l[3:].strip()
            buf = []
        else:
            if cur_name is not None:
                buf.append(l)
    if cur_name is not None:
        parts.append((cur_name, buf))

    def trim_section_body(body):
        """Drop trailing markdown hr / site footer so they never become list items."""
        cleaned = []
        for l in body:
            s = l.strip()
            if s == "---" or s == "***" or s == "___":
                break
            if s.startswith("*本早报") or s.startswith("*本报告"):
                break
            cleaned.append(l)
        # also drop trailing blank lines
        while cleaned and not cleaned[-1].strip():
            cleaned.pop()
        return cleaned

    preface = parse_preface(lines)

    sections, highlights = [], []
    for name, body in parts:
        body = trim_section_body(body)
        if "要点" in name:
            highlights = parse_list(body)
            continue
        lead, table, items = parse_section_payload(body) if any(b.strip() for b in body) else ([], [], [])
        sections.append({"name": name, "items": items, "lead": lead, "table": table})

    return {
        "title": display_title,
        "date": date,
        "editor_note": editor_note,
        "sections": sections,
        "highlights": highlights,
        "preface": preface,
    }


def parse_preface(lines):
    """解析标题与第一个 ## 之间的 ### 小节（固定关注状态板表格、相对昨日列表等）。"""
    blocks, cur = [], None
    for l in lines:
        if l.startswith("## "):
            break
        if l.startswith("### "):
            cur = {"title": l[4:].strip(), "table": [], "list": [], "text": []}
            blocks.append(cur)
            continue
        if cur is None:
            continue
        st = l.strip()
        if not st or st in ("---", "***", "___"):
            continue
        if st.startswith("|"):
            cells = [c.strip() for c in st.strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                continue
            # Header sets column count; later rows merge surplus (stray | in cells)
            # back into the last column so version ranges cannot invent columns.
            if cur["table"]:
                ncols = len(cur["table"][0])
                if ncols and len(cells) > ncols:
                    head, tail = cells[: ncols - 1], cells[ncols - 1 :]
                    cells = head + [" | ".join(tail)]
            cur["table"].append(cells)
        elif st.startswith("- "):
            cur["list"].append(st[2:].strip())
        else:
            cur["text"].append(st)
    return [b for b in blocks if b["table"] or b["list"] or b["text"]]


def domain_of(u: str) -> str:
    try:
        host = urlparse(u).netloc.lower()
    except ValueError:
        return u
    return host[4:] if host.startswith("www.") else (host or u)


def parse_impact(text: str):
    m = re.search(r"影响面[：:]\s*(高|中|低)", text)
    return m.group(1) if m else ""


def render_item(it, anchor="", date="", copy_path=None, daily_prefix=""):
    head = it["head"]
    m = re.match(r"\*\*(.+?)\*\*\s*—\s*(.*)", head)
    if m:
        t = m.group(1)
        meta = m.group(2)
    else:
        t = re.sub(r"\*\*", "", head)
        meta = ""

    summary, sources = [], []
    impact, insight, action = "", "", ""
    daily_refs = []
    for sub in it["subs"]:
        s = sub.strip()
        if s.startswith("原文") or s.startswith("链接"):
            urls = URL_RE.findall(s)
            sources = [clean_url(u) for u in urls]
        elif re.match(r"^(见日报|日报)[：:]", s):
            rest = re.sub(r"^(见日报|日报)[：:]\s*", "", s)
            daily_refs = DATE_RE.findall(rest)
        elif s.startswith("影响面"):
            impact = parse_impact(s) or s.split("：", 1)[-1].split(":", 1)[-1].strip()
        elif s.startswith("启示") or s.startswith("对 FDE") or s.startswith("对FDE"):
            insight = re.sub(r"^(启示|对\s*FDE/?落地工程师的启示)[：:]\s*", "", s)
        elif s.startswith("可动手"):
            action = re.sub(r"^可动手[：:]\s*", "", s)
            action = re.sub(r"^[（(]可选[）)]\s*", "", action)
        else:
            summary.append(s)

    chips = []
    if meta:
        parts = re.split(r"\s*[·•|｜]\s*", meta)
        for p in parts:
            p = p.strip()
            if p:
                chips.append(p)
    if impact:
        chips.append(("impact", impact))

    imp_key = {"高": "high", "中": "mid", "低": "low"}.get(impact, "none")
    id_attr = f' id="{anchor}"' if anchor else ""
    html = [f'<article class="item impact-{imp_key}"{id_attr} data-impact="{imp_key}">']
    html.append(f'<h3 class="item-title">{inline(t)}</h3>')
    if chips:
        chip_html = []
        for c in chips:
            if isinstance(c, tuple) and c[0] == "impact":
                lvl = c[1]
                cls = {"高": "chip-high", "中": "chip-mid", "低": "chip-low"}.get(lvl, "chip")
                chip_html.append(f'<span class="chip {cls}">影响面 · {html_lib.escape(lvl)}</span>')
            else:
                chip_html.append(f'<span class="chip">{inline(str(c))}</span>')
        html.append(f'<div class="item-meta">{"".join(chip_html)}</div>')
    if summary:
        html.append('<div class="item-summary">')
        for s in summary:
            html.append(f"<p>{inline(s)}</p>")
        html.append("</div>")
    if insight:
        html.append(f'<div class="item-insight"><span class="label">启示</span>{inline(insight)}</div>')
    if action:
        html.append(f'<div class="item-action"><span class="label">可动手</span>{inline(action)}</div>')
    copy_attr = f'data-copy-anchor="{anchor}" ' if anchor else 'data-copy-anchor="" '
    if copy_path:
        copy_attr += f'data-copy-path="{html_lib.escape(copy_path, quote=True)}" '
    elif date:
        copy_attr += f'data-copy-date="{html_lib.escape(date, quote=True)}" '
    copy_btn = (
        f'<button type="button" class="copy-btn" {copy_attr}'
        f'title="复制本条链接" aria-label="复制本条链接">🔗 复制链接</button>'
        if (anchor and (copy_path or date)) else ""
    )
    src_bits = []
    if sources:
        links = "".join(
            f'<a class="src-link" href="{html_lib.escape(u)}" target="_blank" rel="noopener" '
            f'title="{html_lib.escape(u)}">{html_lib.escape(domain_of(u))} ↗</a>'
            for u in sources
        )
        src_bits.append(f'<span class="src-label">原文</span>{links}')
    if daily_refs:
        dlinks = "".join(
            (
                f'<a class="src-link" href="{html_lib.escape(daily_prefix)}reports/{d}.html">{html_lib.escape(d)}</a>'
                if _daily_link_available(d)
                else f'<span class="src-plain" title="该日报已超出站点保留期（最近一个月），页面未发布">{html_lib.escape(d)}</span>'
            )
            for d in daily_refs
        )
        src_bits.append(f'<span class="src-label">见日报</span>{dlinks}')
    if src_bits or copy_btn:
        html.append(f'<div class="item-src">{"".join(src_bits)}{copy_btn}</div>')
    html.append("</article>")
    return "\n".join(html)


def render_highlights(highlights):
    if not highlights:
        return ""
    parts = ['<section class="section highlights accent-hl" id="sec-hl">']
    parts.append('<h2 class="section-title kicker-title"><span class="sec-name">今日要点速览</span></h2>')
    parts.append('<ul class="hl-list">')
    for it in highlights:
        head = it["head"]
        if re.search(r"Top\s*3|必读", head) and it["subs"]:
            parts.append(f'<li class="hl-top"><div class="hl-head">{inline(head)}</div><ol class="top3">')
            for n, sub in enumerate(it["subs"], 1):
                parts.append(f'<li><span class="top3-num">{n}</span><span class="top3-text">{inline(sub)}</span></li>')
            parts.append("</ol></li>")
            continue
        parts.append(f'<li><div class="hl-head">{inline(head)}</div>')
        if it["subs"]:
            parts.append("<ul>")
            for s in it["subs"]:
                parts.append(f"<li>{inline(s)}</li>")
            parts.append("</ul>")
        parts.append("</li>")
    parts.append("</ul></section>")
    return "\n".join(parts)


WEEKDAYS = "一二三四五六日"


def _weekday(date: str) -> str:
    try:
        d = datetime.date.fromisoformat(date)
    except ValueError:
        return ""
    return "星期" + WEEKDAYS[d.weekday()]


def _plain_len(html: str) -> int:
    txt = re.sub(r"<[^>]+>", "", html)
    txt = html_lib.unescape(txt)
    return len(re.sub(r"\s+", "", txt))


def _section_title_html(name: str) -> str:
    m = re.match(r"^(\d+)[.、．]\s*(.+)$", name)
    if m:
        return f'<span class="sec-num">{int(m.group(1)):02d}</span><span class="sec-name">{inline(m.group(2))}</span>'
    return f'<span class="sec-name">{inline(name)}</span>'


# Only these status-board columns become 有新/无新 pills.
# 备注 / 窗口初 / 窗口末 must not, even if the cell starts with 无新/有新.
_STATUS_COL_HEADERS = {"本期", "变化"}


def _render_status_badge(cell: str) -> str:
    """Short 有新/无新 pill; any leftover parenthesis stays wrapping text in-cell."""
    m = re.match(r"^(有新|无新)(.*)$", cell)
    if not m:
        return inline(cell)
    kind, rest = m.group(1), m.group(2)
    cls = "st-new" if kind == "有新" else "st-none"
    html = f'<span class="st {cls}">{html_lib.escape(kind)}</span>'
    rest = rest.strip()
    if rest:
        html += f' <span class="st-detail">{inline(rest)}</span>'
    return html


def _render_table_html(table):
    """Render a markdown table (list of row cell lists) using the status-board styles."""
    if not table:
        return ""
    header, rows = table[0], table[1:]
    ncols = len(header)
    cls = f"board board-cols-{ncols}" if ncols else "board"
    out = [f'<div class="board-wrap"><table class="{cls}"><thead><tr>']
    out.extend(f"<th>{inline(h)}</th>" for h in header)
    out.append("</tr></thead><tbody>")
    for r in rows:
        out.append("<tr>")
        if len(header) and len(r) > len(header):
            head, tail = r[: len(header) - 1], r[len(header) - 1 :]
            r = head + [" | ".join(tail)]
        elif len(header) and len(r) < len(header):
            r = list(r) + [""] * (len(header) - len(r))
        for i, cell in enumerate(r):
            lab = html_lib.escape(header[i]) if i < len(header) else ""
            header_text = header[i] if i < len(header) else ""
            if header_text in _STATUS_COL_HEADERS:
                val = _render_status_badge(cell)
            else:
                val = inline(cell)
            out.append(f'<td data-label="{lab}">{val}</td>')
        out.append("</tr>")
    out.append("</tbody></table></div>")
    return "\n".join(out)


def render_preface(blocks):
    if not blocks:
        return ""
    out = ['<section class="section brief" id="sec-brief">']
    for blk in blocks:
        out.append(f'<h2 class="kicker">{inline(blk["title"])}</h2>')
        if blk["table"]:
            # Shared renderer so daily / weekly / monthly boards stay in sync.
            out.append(_render_table_html(blk["table"]))
        if blk["list"]:
            out.append('<ul class="brief-list">')
            out.extend(f"<li>{inline(x)}</li>" for x in blk["list"])
            out.append("</ul>")
        for t in blk["text"]:
            out.append(f'<p class="brief-text">{inline(t)}</p>')
    out.append("</section>")
    return "\n".join(out)


def _issue_href(date: str, mode: str) -> str:
    # spa（首页内嵌）也用真实链接：JS 正常时由首页脚本拦截点击就地切换；JS 失效时直接跳轻量页
    return f"reports/{date}.html" if mode == "spa" else f"{date}.html"


def _spa_attr(date: str, mode: str) -> str:
    return f' data-spa-date="{date}"' if mode == "spa" else ""


def render_issue_nav(report, mode, prev_date, next_date, where="top"):
    date = report["date"]
    parts = [f'<nav class="issue-nav issue-nav-{where}" aria-label="期数切换">']
    if prev_date:
        parts.append(
            f'<a class="issue-btn" data-nav="prev" href="{_issue_href(prev_date, mode)}"{_spa_attr(prev_date, mode)} '
            f'title="上一期 {prev_date}（← 键）"><span class="issue-dir">← 上一期</span>'
            f'<span class="issue-date">{prev_date}</span></a>'
        )
    else:
        parts.append('<span class="issue-btn disabled"><span class="issue-dir">← 上一期</span><span class="issue-date">已是最早</span></span>')
    if where == "top":
        if mode == "page":
            parts.append(f'<a class="issue-mini" href="../index.html#{date}">全部归档</a>')
        lb_href = "../leaderboard.html" if mode == "page" else "leaderboard.html"
        apps_href = "../apps.html" if mode == "page" else "apps.html"
        weekly_href = "../weekly.html" if mode == "page" else "weekly.html"
        monthly_href = "../monthly.html" if mode == "page" else "monthly.html"
        parts.append(f'<a class="issue-mini" href="{weekly_href}" title="站内页：FDE 周报">▦ 周报</a>')
        parts.append(f'<a class="issue-mini" href="{monthly_href}" title="站内页：FDE 月报">▦ 月报</a>')
        parts.append(f'<a class="issue-mini issue-lb" href="{lb_href}" title="站内页：大模型排行榜（数据来自 AI HOT）">▤ 模型排行榜</a>')
        parts.append(f'<a class="issue-mini issue-lb" href="{apps_href}" title="站内页：a16z AI 应用百强排行榜">▣ AI应用百强排行榜</a>')
        parts.append(
            f'<button type="button" class="issue-mini copy-btn" data-copy-date="{date}" data-copy-anchor="" '
            f'title="复制本期链接">🔗 复制本期链接</button>'
        )
    if next_date:
        parts.append(
            f'<a class="issue-btn issue-next" data-nav="next" href="{_issue_href(next_date, mode)}"{_spa_attr(next_date, mode)} '
            f'title="下一期 {next_date}（→ 键）"><span class="issue-dir">下一期 →</span>'
            f'<span class="issue-date">{next_date}</span></a>'
        )
    else:
        parts.append('<span class="issue-btn issue-next disabled"><span class="issue-dir">下一期 →</span><span class="issue-date">已是最新</span></span>')
    parts.append("</nav>")
    return "".join(parts)


def render_report_inner(report, mode="spa", prev_date=None, next_date=None):
    date = report["date"]
    sections_html = []
    nav = [
        '<nav class="toc" id="secToc" aria-label="章节目录">',
        '<button type="button" class="toc-toggle" id="tocToggle" aria-expanded="false" aria-controls="tocPanel">目录</button>',
        '<div class="toc-panel" id="tocPanel">',
        '<div class="toc-panel-head"><span class="toc-label">章节目录</span>',
        '<button type="button" class="toc-panel-close" id="tocClose" aria-label="收起目录">✕</button></div>',
    ]
    if report.get("highlights"):
        nav.append('<a href="#sec-hl" class="toc-link accent-hl">今日要点速览</a>')
    if report.get("preface"):
        nav.append('<a href="#sec-brief" class="toc-link accent-hl">状态板 · 相对昨日</a>')

    n_items, active_secs = 0, 0
    imp = {"high": 0, "mid": 0, "low": 0}
    domains = set()
    for idx, sec in enumerate(report["sections"], 1):
        anchor = f"sec-{idx}"
        cls = section_class(sec["name"])
        block = [f'<section id="{anchor}" class="section {cls}">']
        block.append(f'<h2 class="section-title">{_section_title_html(sec["name"])}</h2>')
        for para in sec.get("lead") or []:
            block.append(f'<p class="sec-lead">{inline(para)}</p>')
        if sec.get("table"):
            block.append(_render_table_html(sec["table"]))
        count = 0
        if not sec["items"]:
            if not sec.get("lead") and not sec.get("table"):
                block.append('<p class="empty">今日无重大更新</p>')
        else:
            only_empty = (
                len(sec["items"]) == 1
                and not sec["items"][0]["subs"]
                and "无重大" in sec["items"][0]["head"]
            )
            if only_empty:
                block.append(f'<p class="empty">{inline(sec["items"][0]["head"])}</p>')
            else:
                for j, it in enumerate(sec["items"], 1):
                    html_item = render_item(it, anchor=f"i-{idx}-{j}", date=date)
                    block.append(html_item)
                    count += 1
                    m = re.search(r'data-impact="(high|mid|low)"', html_item)
                    if m:
                        imp[m.group(1)] += 1
                    for u in re.findall(r'class="src-link" href="([^"]+)"', html_item):
                        domains.add(domain_of(html_lib.unescape(u)))
        n_items += count
        if count:
            active_secs += 1
        cnt_html = f'<span class="toc-count">{count}</span>' if count else ""
        nav.append(f'<a href="#{anchor}" class="toc-link {cls}">{inline(sec["name"])}{cnt_html}</a>')
        block.append("</section>")
        sections_html.append("\n".join(block))
    nav.append("</div></nav>")

    note_html = ""
    if report.get("editor_note"):
        lines = "<br>".join(inline(l) for l in report["editor_note"] if l)
        note_html = (
            f'<details class="editor-note">'
            f'<summary><span class="note-badge">本期编辑说明</span>'
            f'<span class="note-hint">数据窗口 · 来源优先级 · 抓取时间</span></summary>'
            f'<div class="note-body">{lines}</div></details>'
        )

    highlights_html = render_highlights(report["highlights"])
    preface_html = render_preface(report.get("preface"))
    body_len = _plain_len("".join(sections_html) + highlights_html + preface_html)
    minutes = max(1, -(-body_len // 500))

    stats = [f'<span class="stat"><b>{n_items}</b>条精选</span>']
    if any(imp.values()):
        stats.append(f'<span class="stat"><b>{imp["high"]}</b>条高影响</span>')
    stats.append(f'<span class="stat"><b>{active_secs}</b>个栏目有更新</span>')
    if domains:
        stats.append(f'<span class="stat"><b>{len(domains)}</b>个来源域名</span>')
    stats.append(f'<span class="stat stat-read">约 {minutes} 分钟读完</span>')
    stats_html = f'<div class="stats-strip">{"".join(stats)}</div>'

    filter_html = ""
    if any(imp.values()):
        btns = [f'<button type="button" class="f-btn active" data-impact-filter="all" aria-pressed="true">全部 <b>{n_items}</b></button>']
        for key, lab in (("high", "高"), ("mid", "中"), ("low", "低")):
            if imp[key]:
                btns.append(
                    f'<button type="button" class="f-btn f-{key}" data-impact-filter="{key}" aria-pressed="false">'
                    f'<i class="dot"></i>{lab} <b>{imp[key]}</b></button>'
                )
        filter_html = (
            '<div class="filter-bar" role="toolbar" aria-label="按影响面筛选">'
            '<span class="filter-label">影响面筛选</span>' + "".join(btns) +
            '<span class="filter-meta" aria-live="polite"></span></div>'
        )

    wd = _weekday(date)
    header = (
        f'<header class="hero">'
        f'<div class="brand-row">'
        f'<span class="brand-name">FDE 日报</span>'
        f'<span class="brand-tag">Agent 开发</span></div>'
        f'<h1>{inline(report["title"])}</h1>'
        f'<div class="date-row"><time datetime="{date}">{date}</time>'
        + (f'<span class="meta-sep">·</span><span>{wd}</span>' if wd else "")
        + f'<span class="meta-sep">·</span>'
        f'<span class="meta-tz">Asia/Shanghai</span></div>'
        f"</header>"
    )
    footer = (
        '<footer class="foot">本日报由自动化任务生成，仅供技术追踪参考。<br>'
        '作者 <a href="https://github.com/giscafer" target="_blank" rel="noopener">@giscafer</a>'
        " · 产品名 FDE 日报</footer>"
    )

    return "\n".join(
        [
            header,
            stats_html,
            render_issue_nav(report, mode, prev_date, next_date, "top"),
            "\n".join(nav),
            highlights_html,
            preface_html,
            note_html,
            filter_html,
            "\n".join(sections_html),
            render_issue_nav(report, mode, prev_date, next_date, "bottom"),
            footer,
        ]
    )


CSS = r"""
/* Palette / type tokens aligned with aihot.news (light #faf9f6 paper, ink #202a30, accent #176b75; dark #13191c / #12ccd8) */
:root{
  --font-sans:system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","HarmonyOS Sans SC","Microsoft YaHei",sans-serif;
  --font-mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Monaco,Consolas,"Liberation Mono",monospace;
  --bg:#faf9f6;
  --page:#fcfbf9;
  --bg-sunk:#f3f3ef;
  --bg-muted:#e9ede9;
  --card:#ffffff;
  --sidebar:#fdfdfb;
  --ink:#202a30;
  --ink-2:#303c42;
  --ink-3:#59656b;
  --muted:#657176;
  --line:#dfe4e1;
  --line-strong:#d1d9d5;
  --line-soft:#e9ede9;
  --accent:#176b75;
  --accent-ink:#145f68;
  --title:#202a30;
  --accent-soft:rgba(23,107,117,.08);
  --accent-muted:rgba(23,107,117,.16);
  --chip-bg:#f3f3ef;
  --code-bg:#f6f7f4;
  --hot:#b3402a;--hot-soft:rgba(179,64,42,.08);
  --amber:#7c5a24;--amber-soft:rgba(184,135,58,.12);
  --ok:#2a6e51;--ok-soft:rgba(47,125,92,.10);
  --low:#59656b;--low-soft:#eef1ed;
  --shadow-card:0 1px 2px rgba(32,42,48,.024);
  --shadow-card-hover:0 3px 12px rgba(32,42,48,.055);
  --selection:rgba(23,107,117,.16);
  --radius:10px;
  --radius-control:8px;
  --radius-mark:5px;
  --sidebar-w:260px;
  --content-max:60%;
  /* 旧内核（Chrome<69）不支持 env()：先给 0px，支持时再覆盖，避免 calc(var(--safe-*)) 整条失效 */
  --safe-top:0px;
  --safe-bottom:0px;
  --safe-left:0px;
  --safe-right:0px;
}
@supports (padding-top: env(safe-area-inset-top)){
  :root{
    --safe-top:env(safe-area-inset-top,0px);
    --safe-bottom:env(safe-area-inset-bottom,0px);
    --safe-left:env(safe-area-inset-left,0px);
    --safe-right:env(safe-area-inset-right,0px);
  }
}
@media (prefers-color-scheme: dark){
  :root:not([data-theme="light"]){
    --bg:#13191c;--page:#13191c;--bg-sunk:#182024;--bg-muted:#202a2f;
    --card:#1a2226;--sidebar:#161e21;
    --ink:#e7eceb;--ink-2:#d2dada;--ink-3:#a5b0b3;--muted:#89979d;
    --line:rgba(255,255,255,.08);--line-strong:rgba(255,255,255,.12);--line-soft:rgba(255,255,255,.06);
    --accent:#12ccd8;--accent-ink:#2ce2e8;--title:#e7eceb;
    --accent-soft:rgba(18,204,216,.12);--accent-muted:rgba(18,204,216,.2);
    --chip-bg:#202a2f;--code-bg:#10151c;
    --hot:#d86a52;--hot-soft:rgba(216,106,82,.14);
    --amber:#d3b26a;--amber-soft:rgba(211,178,106,.14);
    --ok:#7fd1ad;--ok-soft:rgba(95,199,154,.14);
    --low:#a5b0b3;--low-soft:rgba(255,255,255,.06);
    --shadow-card:none;--shadow-card-hover:none;--selection:rgba(18,204,216,.22);
  }
}
:root[data-theme="dark"]{
  --bg:#13191c;--page:#13191c;--bg-sunk:#182024;--bg-muted:#202a2f;
  --card:#1a2226;--sidebar:#161e21;
  --ink:#e7eceb;--ink-2:#d2dada;--ink-3:#a5b0b3;--muted:#89979d;
  --line:rgba(255,255,255,.08);--line-strong:rgba(255,255,255,.12);--line-soft:rgba(255,255,255,.06);
  --accent:#12ccd8;--accent-ink:#2ce2e8;--title:#e7eceb;
  --accent-soft:rgba(18,204,216,.12);--accent-muted:rgba(18,204,216,.2);
  --chip-bg:#202a2f;--code-bg:#10151c;
  --hot:#d86a52;--hot-soft:rgba(216,106,82,.14);
  --amber:#d3b26a;--amber-soft:rgba(211,178,106,.14);
  --ok:#7fd1ad;--ok-soft:rgba(95,199,154,.14);
  --low:#a5b0b3;--low-soft:rgba(255,255,255,.06);
  --shadow-card:none;--shadow-card-hover:none;--selection:rgba(18,204,216,.22);
}
*{box-sizing:border-box;}
html{-webkit-text-size-adjust:100%;scroll-behavior:smooth;}
body{
  margin:0;
  font-family:var(--font-sans);
  background:var(--page);color:var(--ink);line-height:1.75;
  font-size:15px;
  -webkit-font-smoothing:antialiased;-moz-osx-font-smoothing:grayscale;text-rendering:optimizeLegibility;
  padding-top:var(--safe-top);
  padding-bottom:var(--safe-bottom);
}
a{overflow-wrap:anywhere;word-break:break-word;color:var(--accent);text-decoration:none;}
a:hover{text-decoration:underline;}
strong{font-weight:600;color:var(--ink);}

/* reading progress — thin 2px accent */
#progress{
  position:fixed;top:0;left:0;height:2px;width:0;z-index:100;
  background:var(--accent);
  transition:width .08s linear;
}

.wrap{max-width:720px;margin:0 auto;padding:28px 20px calc(64px + var(--safe-bottom));}
.content .wrap{max-width:none;margin:0;padding:32px 40px calc(72px + var(--safe-bottom));}
.content .wrap > *{width:100%;max-width:none;margin-left:auto;margin-right:auto;}
.content .wrap > .toc,
.content .wrap > .hero{width:100%;max-width:none;margin-left:auto;margin-right:auto;}

/* hero — calm editorial, no gradient */
.hero{
  position:relative;
  padding:8px 0 20px;
  margin-bottom:8px;
  border-top:2px solid var(--accent);
  background:transparent;
  color:var(--ink);
  box-shadow:none;
}
.hero h1{
  margin:10px 0 8px;
  font-size:22px;font-weight:650;letter-spacing:-.02em;line-height:1.35;
  color:var(--title);
}
.brand-row{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:4px;}
.brand-name{font-size:13px;font-weight:600;color:var(--muted);letter-spacing:.02em;}
.brand-tag{
  font-size:11px;padding:2px 8px;border-radius:999px;
  color:var(--muted);background:transparent;
  border:1px solid var(--line);
}
.date-row{
  display:flex;align-items:center;gap:8px;
  font-size:13px;color:var(--muted);
}
.meta-sep{opacity:.5;}
.meta-tz{color:var(--muted);}

.editor-note{
  background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  padding:16px 18px;margin:0 0 28px;
}
.note-badge{
  display:inline-block;font-size:11px;font-weight:600;letter-spacing:.03em;
  color:var(--accent);background:var(--accent-soft);
  padding:2px 8px;border-radius:4px;margin-bottom:10px;
}
.note-body{color:var(--muted);font-size:13.5px;line-height:1.7;}

/* Section TOC — right rail (chapters: AI Agent / 大模型 / …) */
.toc{
  position:fixed;z-index:45;
  top:calc(64px + var(--safe-top));
  right:calc(12px + var(--safe-right));
  width:auto;margin:0;padding:0;border:none;background:transparent;
  font-size:13px;box-shadow:none;
}
.toc-toggle{
  display:none;align-items:center;justify-content:center;
  width:44px;height:44px;border-radius:12px;border:1px solid var(--line);
  background:var(--card);color:var(--ink);font-size:12px;font-weight:600;
  cursor:pointer;-webkit-tap-highlight-color:transparent;
}
.toc-panel{
  width:210px;max-height:calc(100vh - 96px);max-height:calc(100dvh - 96px);overflow-y:auto;
  background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  padding:10px 8px 12px;-webkit-overflow-scrolling:touch;
}
.toc-panel-head{
  display:flex;align-items:center;justify-content:space-between;
  gap:8px;padding:2px 6px 10px;border-bottom:1px solid var(--line);margin-bottom:8px;
}
.toc-label{color:var(--muted);font-weight:600;font-size:12px;letter-spacing:.02em;}
.toc-panel-close{
  display:none;border:none;background:transparent;color:var(--muted);
  width:28px;height:28px;border-radius:6px;cursor:pointer;line-height:28px;font-size:14px;
}
.toc-panel-close:hover{color:var(--ink);background:var(--chip-bg);}
.toc-link{
  display:block;color:var(--muted)!important;text-decoration:none!important;
  padding:7px 10px;margin:2px 0;border-radius:6px;background:transparent;
  border-right:2px solid transparent;line-height:1.35;
}
.toc-link:hover{color:var(--accent)!important;background:var(--chip-bg);text-decoration:none!important;}
.toc-link.active{
  color:var(--accent)!important;background:var(--accent-soft);
  border-right-color:var(--accent);font-weight:550;
}
.toc-backdrop{
  position:fixed;top:0;right:0;bottom:0;left:0;background:rgba(0,0,0,.28);z-index:44;
}

.section{margin-bottom:40px;}
.section-title{
  font-size:16.5px;font-weight:650;padding-left:12px;margin:0 0 18px;
  border-left:3px solid var(--accent);
  letter-spacing:-.01em;line-height:1.4;
  color:var(--title);
}

.item{
  background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  padding:20px 22px;margin-bottom:14px;box-shadow:none;
  transition:border-color .15s;
}
.item:hover{border-color:var(--line-strong);border-color:color-mix(in srgb, var(--accent) 35%, var(--line));}
.item-title{margin:0 0 10px;font-size:15.5px;font-weight:600;color:var(--title);line-height:1.45;}
.item-title strong{color:inherit;}
.item-meta{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px;}
.chip{
  display:inline-flex;align-items:center;gap:4px;
  font-size:11.5px;color:var(--muted);background:var(--chip-bg);
  border:1px solid transparent;border-radius:999px;padding:2px 9px;
}
.chip-high,.chip-mid,.chip-low{
  color:var(--accent);background:var(--accent-soft);border-color:transparent;
}
.item-summary p{margin:8px 0;font-size:14.5px;color:var(--ink);line-height:1.8;}
.item-insight,.item-action{
  margin-top:12px;font-size:13.5px;padding:10px 12px;border-radius:8px;
  background:var(--chip-bg);border:none;line-height:1.7;color:var(--ink);
}
.item-insight .label,.item-action .label{
  display:inline-block;font-size:11px;font-weight:600;margin-right:8px;
  color:var(--accent);background:var(--accent-soft);padding:1px 7px;border-radius:4px;
}
.item-action .label{color:var(--accent);background:var(--accent-soft);}
.item-src{margin-top:12px;font-size:12.5px;color:var(--muted);}
.item-src a{color:var(--accent);}
.empty{color:var(--muted);font-size:14px;padding:8px 0;}

/* highlights — same card language, accent left border only */
.highlights{
  background:var(--card);
  border:1px solid var(--line);
  border-left:3px solid var(--accent);
  border-radius:var(--radius);padding:20px 22px;margin-bottom:40px;
}
.highlights .section-title{border-left:none;padding-left:0;margin-bottom:14px;}
.hl-list{margin:0;padding-left:0;list-style:none;}
.hl-list > li{margin:12px 0;font-size:14.5px;line-height:1.75;}
.hl-head{font-weight:600;color:var(--title);}
.hl-list ul{margin:6px 0 0;padding-left:18px;}
.hl-list ul li{margin:4px 0;font-size:14px;color:var(--ink);line-height:1.75;}

footer.foot{
  margin-top:48px;padding-top:20px;border-top:1px solid var(--line);
  color:var(--muted);font-size:12.5px;text-align:center;line-height:1.7;
}
footer.foot a{color:var(--accent);}

#toTop{
  position:fixed;right:calc(18px + var(--safe-right));bottom:calc(22px + var(--safe-bottom));
  width:40px;height:40px;border:1px solid var(--line);border-radius:10px;
  background:var(--card);color:var(--muted);font-size:16px;cursor:pointer;
  box-shadow:none;opacity:0;visibility:hidden;
  transition:opacity .2s,transform .15s,color .15s,border-color .15s;z-index:50;
  -webkit-tap-highlight-color:transparent;
}
#toTop.show{opacity:1;visibility:visible;}
#toTop:hover{color:var(--accent);border-color:var(--accent);}
#toTop:active{transform:scale(.94);}

.theme-btn,.menu-fab{
  position:fixed;z-index:60;width:40px;height:40px;border:none;border-radius:10px;
  background:var(--card);color:var(--muted);border:1px solid var(--line);
  font-size:16px;cursor:pointer;box-shadow:none;
  -webkit-tap-highlight-color:transparent;
}
.theme-btn:hover,.menu-fab:hover{color:var(--ink);border-color:var(--muted);}
.theme-btn{top:calc(12px + var(--safe-top));right:calc(12px + var(--safe-right));}
.menu-fab{
  top:calc(12px + var(--safe-top));left:calc(12px + var(--safe-left));right:auto;
  background:var(--card);color:var(--ink);display:none;line-height:40px;font-size:18px;
}
.backdrop{position:fixed;top:0;right:0;bottom:0;left:0;background:rgba(0,0,0,.28);z-index:35;opacity:0;visibility:hidden;
  transition:opacity .2s;display:none;}
.sidebar{
  position:fixed;left:0;right:auto;top:0;height:100vh;height:100dvh;width:var(--sidebar-w);
  background:var(--card);border-right:1px solid var(--line);border-left:none;
  transform:translateX(-100%);transition:transform .25s ease;
  z-index:40;overflow-y:auto;padding:18px 14px calc(24px + var(--safe-bottom));
  -webkit-overflow-scrolling:touch;
}
body.nav-open .sidebar{transform:translateX(0);}
.side-head{display:flex;align-items:center;justify-content:space-between;margin:2px 6px 10px;gap:8px;}
.side-brand{display:flex;align-items:center;gap:10px;}
.side-logo{
  width:32px;height:32px;border-radius:8px;flex:none;
  background:var(--accent-soft);
  color:var(--accent);display:flex;align-items:center;justify-content:center;
  font-weight:700;font-size:11px;letter-spacing:.04em;
  border:1px solid var(--accent-muted);
}
.side-titles h1{font-size:15px;margin:0;line-height:1.25;font-weight:650;}
.side-titles .muted{font-size:11.5px;color:var(--muted);margin-top:2px;}
.menu-close{
  border:none;background:transparent;color:var(--muted);width:28px;height:28px;
  border-radius:6px;font-size:14px;cursor:pointer;flex:none;line-height:28px;
}
.menu-close:hover{color:var(--ink);background:var(--chip-bg);}
.coverage{display:flex;flex-wrap:wrap;gap:8px;margin:4px 6px 16px;}
.cov-chip{
  font-size:10.5px;padding:3px 8px;border-radius:999px;
  background:transparent;border:1px solid var(--line);color:var(--muted);
}
.ext-links{margin:2px 6px 18px;}
.ext-link{
  display:inline;text-align:left;padding:0!important;border-radius:0!important;
  background:transparent!important;color:var(--muted)!important;
  font-weight:500;font-size:13px;text-decoration:none!important;border:none!important;
}
.ext-link:hover{color:var(--accent)!important;text-decoration:underline!important;}
.ext-sep{color:var(--muted);margin:0 6px;font-size:13px;}
.search-box{margin:4px 6px 12px;}
.search-input{
  width:100%;box-sizing:border-box;border:1px solid var(--line);border-radius:8px;
  background:var(--bg);color:var(--ink);padding:8px 10px;font-size:13px;outline:none;
}
.search-input:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft);}
.search-meta{font-size:11.5px;color:var(--muted);margin:6px 2px 0;}
.search-results{margin:0 2px 12px;max-height:42vh;overflow:auto;}
.search-hit{
  display:block;width:100%;text-align:left;border:1px solid var(--line);border-radius:8px;
  background:var(--card);color:var(--ink);padding:8px 10px;margin:0 0 8px;cursor:pointer;
  font:inherit;
}
.search-hit:hover{border-color:var(--accent);border-color:color-mix(in srgb, var(--accent) 40%, var(--line));}
.search-hit-date{font-size:12px;font-weight:650;color:var(--title);margin-bottom:4px;}
.search-hit-snip{font-size:12px;color:var(--muted);line-height:1.5;}
.search-hit mark,.wrap mark{
  background:var(--accent-soft);color:var(--title);padding:0 2px;border-radius:3px;
}
.tree-date.search-match{color:var(--accent);font-weight:550;}
.tree-date.search-dim{opacity:.35;}
.tree-year-group{margin:10px 0 4px;}
.tree-year,.tree-month{
  display:flex;align-items:center;gap:6px;width:100%;
  border:none;background:transparent;cursor:pointer;text-align:left;
  font:inherit;padding:6px 8px;border-radius:6px;color:var(--ink);
}
.tree-year{font-weight:650;font-size:12.5px;margin:0;}
.tree-month{font-size:11.5px;color:var(--muted);margin:2px 0;letter-spacing:.3px;}
.tree-year:hover,.tree-month:hover{background:var(--chip-bg);}
.tree-caret{
  display:inline-block;width:10px;font-size:10px;color:var(--muted);
  transition:transform .15s;transform:rotate(-90deg);flex:none;
}
.tree-year-group.open > .tree-year .tree-caret,
.tree-month-group.open > .tree-month .tree-caret{transform:rotate(0deg);}
.tree-year-body,.tree-month-body{display:none;padding-left:4px;}
.tree-year-group.open > .tree-year-body,
.tree-month-group.open > .tree-month-body{display:block;}
.tree-date{
  display:block;font-size:13px;padding:7px 10px;margin:2px 0;border-radius:6px;
  color:var(--muted);text-decoration:none;cursor:pointer;transition:background .12s,color .12s;
  border-left:2px solid transparent;
}
.tree-date:hover{background:var(--chip-bg);color:var(--ink);text-decoration:none;}
.tree-date.active{
  background:var(--accent-soft);color:var(--accent);font-weight:550;
  border-left-color:var(--accent);
}
.content{margin-left:0;margin-right:0;transition:margin-left .25s ease;min-height:100vh;min-height:100dvh;}
.empty-state{
  text-align:center;padding:80px 24px;color:var(--muted);
  background:var(--card);border:1px dashed var(--line);border-radius:var(--radius);margin-top:24px;
}
.empty-state h2{color:var(--ink);margin:0 0 8px;font-size:18px;font-weight:600;}

/* ===== aihot-aligned typography & components (2026-10-01 web) ===== */
::selection{background:var(--selection);}
code{font-family:var(--font-mono);font-size:.86em;background:var(--code-bg);border:1px solid var(--line-soft);
  border-radius:var(--radius-mark);padding:.08em .35em;color:var(--ink);overflow-wrap:anywhere;}
.sidebar{background:var(--sidebar);}
.hero{border-top:none;padding:6px 0 14px;}
.hero h1{font-size:30px;font-weight:900;letter-spacing:-.03em;line-height:1.2;color:var(--ink);margin:12px 0 10px;}
.brand-name{color:var(--accent);font-weight:600;letter-spacing:.3em;font-size:12px;}
.brand-tag{letter-spacing:.05em;}
.date-row{color:var(--ink-3);}
.stats-strip{display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 26px;
  border-top:1px solid var(--line-strong);border-bottom:1px solid var(--line-strong);padding:12px 2px;margin:4px 0 14px;}
.stat{display:inline-flex;align-items:baseline;gap:6px;font-size:12px;color:var(--muted);white-space:nowrap;}
.stat b{font-size:22px;font-weight:700;letter-spacing:-.02em;line-height:1;color:var(--ink);font-variant-numeric:tabular-nums;}
.stat-read{margin-left:auto;}
.issue-nav{display:flex;align-items:stretch;gap:8px;flex-wrap:wrap;margin:0 0 26px;}
.issue-btn{display:inline-flex;flex-direction:column;gap:1px;min-width:118px;padding:7px 12px;
  border:1px solid var(--line);border-radius:var(--radius-control);background:var(--card);
  color:var(--ink)!important;text-decoration:none!important;box-shadow:var(--shadow-card);line-height:1.35;}
.issue-btn:hover{border-color:var(--accent);box-shadow:var(--shadow-card-hover);}
.issue-btn .issue-dir{font-size:11.5px;color:var(--muted);}
.issue-btn .issue-date{font-size:13.5px;font-weight:600;font-variant-numeric:tabular-nums;}
.issue-btn.disabled{opacity:.45;box-shadow:none;}
.issue-next{margin-left:auto;text-align:right;}
.issue-mini{display:inline-flex;align-items:center;gap:4px;padding:0 12px;font:inherit;font-size:12.5px;
  border:1px solid var(--line);border-radius:var(--radius-control);background:transparent;color:var(--ink-3)!important;
  cursor:pointer;text-decoration:none!important;}
.issue-mini:hover{color:var(--accent)!important;border-color:var(--accent);}
.issue-nav-bottom{margin:36px 0 0;}
.issue-nav-bottom .issue-btn{flex:1;min-width:0;padding:12px 16px;}
.issue-nav-bottom .issue-btn .issue-date{font-size:15px;}

/* kicker labels (— 今日看点 style) */
.kicker,.highlights .section-title.kicker-title{display:flex;align-items:center;gap:10px;font-size:12px!important;font-weight:600;
  letter-spacing:.3em;color:var(--accent)!important;margin:0 0 12px!important;border:none!important;padding:0!important;}
.kicker::before,.highlights .section-title.kicker-title::before{content:"";width:24px;height:2px;border-radius:2px;background:var(--accent);flex:none;}
.highlights{border-left:1px solid var(--line);box-shadow:var(--shadow-card);}
.hl-head{color:var(--ink);font-weight:650;}
.hl-list > li.hl-top{margin-top:4px;}
.hl-list > li:not(.hl-top) > .hl-head,.hl-list > li:not(.hl-top) > .hl-head strong{font-weight:400;}
.top3{list-style:none;margin:6px 0 4px;padding:0;}
.top3 li{display:flex;gap:14px;padding:12px 0;border-bottom:1px solid var(--line);font-size:15px;font-weight:600;line-height:1.6;color:var(--ink);}
.top3 li:last-child{border-bottom:none;}
.top3-num{flex:none;width:22px;font-size:26px;font-weight:900;line-height:.95;letter-spacing:-.03em;color:var(--accent);font-variant-numeric:tabular-nums;}
.top3-text strong{font-weight:700;}

/* status board + 相对昨日 */
.brief{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:20px 22px;box-shadow:var(--shadow-card);}
.brief .kicker + .board-wrap,.brief .kicker + .brief-list{margin-top:0;}
.brief-list + .kicker,.board-wrap + .kicker{margin-top:22px!important;}
.board-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch;max-width:100%;}
.board{width:100%;max-width:100%;border-collapse:collapse;table-layout:fixed;font-size:13.5px;line-height:1.6;}
.board th{background:var(--bg-sunk);color:var(--ink-3);font-weight:600;font-size:12px;text-align:left;padding:8px 10px;border-bottom:1px solid var(--line-strong);white-space:nowrap;}
.board th:nth-child(1),.board td:nth-child(1){width:22%;}
.board th:nth-child(2),.board td:nth-child(2){width:18%;}
.board th:nth-child(3),.board td:nth-child(3){width:60%;}
/* Weekly/monthly status boards have 4 columns (关注项 / 窗口初 / 窗口末 / 变化).
   The 22/14/64 split above is for the 3-column daily board and must not apply here. */
.board.board-cols-4 th:nth-child(1),.board.board-cols-4 td:nth-child(1){width:18%;}
.board.board-cols-4 th:nth-child(2),.board.board-cols-4 td:nth-child(2){width:30%;}
.board.board-cols-4 th:nth-child(3),.board.board-cols-4 td:nth-child(3){width:30%;}
.board.board-cols-4 th:nth-child(4),.board.board-cols-4 td:nth-child(4){width:22%;}
.board td{padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top;color:var(--ink-2);overflow-wrap:anywhere;word-break:break-word;min-width:0;}
.board tr:last-child td{border-bottom:none;}
.board td:first-child{color:var(--ink);font-weight:600;white-space:normal;}
/* Short 有新/无新 pills stay on one line. Leftover detail (.st-detail) may
   wrap inside the cell; max-width keeps a long leftover from painting over 备注. */
.st{display:inline-block;font-size:11.5px;font-weight:600;border-radius:var(--radius-mark);padding:1px 8px;white-space:nowrap;max-width:100%;box-sizing:border-box;}
.st-detail{display:inline;overflow-wrap:anywhere;word-break:break-word;}
.st-new{color:var(--ok);background:var(--ok-soft);}
.st-none{color:var(--muted);background:var(--chip-bg);}
.brief-list{margin:0;padding-left:1.3em;}
.brief-list li{margin:5px 0;font-size:14.5px;line-height:1.75;color:var(--ink-2);}
.brief-list li::marker{color:var(--muted);}
.brief-text{font-size:14px;color:var(--ink-3);margin:6px 0;}

/* editor note: collapsed details */
details.editor-note{padding:12px 18px;}
details.editor-note summary{cursor:pointer;list-style:none;display:flex;align-items:center;gap:10px;flex-wrap:wrap;}
details.editor-note summary::-webkit-details-marker{display:none;}
details.editor-note summary::after{content:"展开";margin-left:auto;font-size:12px;color:var(--muted);}
details.editor-note[open] summary::after{content:"收起";}
details.editor-note .note-badge{margin-bottom:0;}
details.editor-note .note-hint{font-size:12px;color:var(--muted);}
details.editor-note[open] .note-body{margin-top:10px;}

/* section headings: 01 + bold title */
.section-title{display:flex;align-items:baseline;gap:12px;border-left:none;padding:0 0 10px;margin:0 0 18px;
  border-bottom:1px solid var(--line-strong);font-size:22px;font-weight:900;letter-spacing:-.02em;line-height:1.25;color:var(--ink);}
.sec-num{font-size:24px;font-weight:900;letter-spacing:-.03em;line-height:1;color:var(--accent);font-variant-numeric:tabular-nums;}
.section{scroll-margin-top:24px;}

/* item cards */
.item{border-color:var(--line);box-shadow:var(--shadow-card);transition:border-color .15s,box-shadow .15s;scroll-margin-top:24px;position:relative;}
.item:hover{border-color:var(--line-strong);box-shadow:var(--shadow-card-hover);}
.item.impact-high{box-shadow:inset 3px 0 0 var(--hot),var(--shadow-card);}
.item.impact-high:hover{box-shadow:inset 3px 0 0 var(--hot),var(--shadow-card-hover);}
.item:target{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft);}
.item-title{font-size:18px;font-weight:700;letter-spacing:-.01em;line-height:1.5;color:var(--ink);text-wrap:pretty;}
.item-summary p{font-size:15px;line-height:1.85;color:var(--ink-2);}
.item-insight,.item-action{background:var(--bg-sunk);color:var(--ink-2);font-size:14px;line-height:1.75;}
.item-insight .label,.item-action .label{border-radius:var(--radius-mark);}
.chip{color:var(--ink-3);background:var(--chip-bg);border-radius:var(--radius-mark);font-size:12px;}
.chip-high{color:var(--hot);background:var(--hot-soft);font-weight:600;}
.chip-mid{color:var(--amber);background:var(--amber-soft);font-weight:600;}
.chip-low{color:var(--low);background:var(--low-soft);font-weight:600;}
.item-src{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;margin-top:14px;font-size:12.5px;color:var(--muted);}
.src-label{color:var(--muted);}
.src-link{display:inline-flex;align-items:center;max-width:100%;padding:2px 9px;border:1px solid var(--line);border-radius:999px;
  color:var(--ink-3)!important;background:transparent;font-size:12px;text-decoration:none!important;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.src-link:hover{color:var(--accent)!important;border-color:var(--accent);}
.src-plain{display:inline-flex;align-items:center;padding:2px 9px;border:1px dashed var(--line);border-radius:999px;
  color:var(--muted);font-size:12px;white-space:nowrap;cursor:default;}
.copy-btn{font:inherit;cursor:pointer;-webkit-tap-highlight-color:transparent;}
.item-src .copy-btn{margin-left:auto;border:none;background:transparent;color:var(--muted);font-size:12px;padding:2px 6px;border-radius:var(--radius-mark);}
.item-src .copy-btn:hover{color:var(--accent);background:var(--accent-soft);}

/* impact filter bar */
.filter-bar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:0 0 26px;padding:10px 0;
  border-bottom:1px solid var(--line);background:var(--page);z-index:20;}
.filter-label{font-size:12px;font-weight:600;letter-spacing:.2em;color:var(--muted);margin-right:4px;}
.f-btn{display:inline-flex;align-items:center;gap:6px;font:inherit;font-size:12.5px;padding:4px 12px;cursor:pointer;
  border:1px solid var(--line);border-radius:999px;background:var(--card);color:var(--ink-2);}
.f-btn b{font-weight:600;color:var(--muted);font-variant-numeric:tabular-nums;}
.f-btn:hover{border-color:var(--line-strong);}
.f-btn.active{border-color:var(--accent);background:var(--accent-soft);color:var(--accent);}
.f-btn.active b{color:var(--accent);}
.f-btn .dot{width:7px;height:7px;border-radius:50%;display:inline-block;}
.f-high .dot{background:var(--hot);} .f-mid .dot{background:var(--amber);} .f-low .dot{background:var(--low);}
.filter-meta{font-size:12px;color:var(--muted);margin-left:auto;}
.section.filtered-out{display:none;}
.toc-link.filtered-out{opacity:.35;}
.toc-count{float:right;margin-left:6px;font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums;}
.toc-link.active .toc-count{color:var(--accent);}
.toc-panel{box-shadow:var(--shadow-card);}

.toast{position:fixed;left:50%;bottom:calc(28px + var(--safe-bottom));transform:translateX(-50%) translateY(8px);
  background:var(--ink);color:var(--page);font-size:13px;padding:8px 14px;border-radius:var(--radius-control);
  opacity:0;pointer-events:none;transition:opacity .18s,transform .18s;z-index:120;max-width:90vw;overflow-wrap:anywhere;}
.toast.show{opacity:1;transform:translateX(-50%) translateY(0);}


@media(min-width:761px){
  .filter-bar{position:sticky;top:0;}
  /* Archive sidebar (dates) on LEFT, expanded by default */
  body.nav-open .content{margin-left:var(--sidebar-w);}
  body:not(.nav-open) .menu-fab{display:block;}
  body:not(.nav-open) .content .wrap{padding-top:64px;}
  /* Section TOC: fixed overlay on RIGHT — does NOT reserve layout width */
  .toc{
    display:block;position:fixed;z-index:45;
    top:calc(64px + var(--safe-top));
    right:calc(12px + var(--safe-right));
  }
  .toc-toggle{
    display:none;width:44px;height:44px;border-radius:12px;
  }
  .toc:not(.open) .toc-toggle{display:flex;}
  .toc.open .toc-panel{display:block;}
  .toc:not(.open) .toc-panel{display:none;}
  .toc.open .toc-panel-close{display:inline-block;}
  .toc-backdrop{display:none!important;}
  /* PC: reading column at least 60% wide, centered — no right padding for TOC */
  .wrap{max-width:none;width:60%;}
  .content .wrap{width:auto;max-width:none;}
  .content .wrap > *:not(.toc),
  .content .wrap > .hero{width:60%;max-width:none;margin-left:auto;margin-right:auto;}
  .content .wrap > .toc{width:auto;max-width:none;margin:0;}
}
@media(max-width:760px){
  .menu-fab{display:block;}
  body.nav-open .backdrop{display:block;opacity:1;visibility:visible;}
  body.nav-open .menu-fab{display:none;}
  .wrap{max-width:none;width:100%;padding:28px calc(12px + var(--safe-left)) calc(56px + var(--safe-bottom)) calc(12px + var(--safe-right));}
  .content .wrap{max-width:none;width:100%;padding:64px calc(12px + var(--safe-left)) calc(56px + var(--safe-bottom)) calc(12px + var(--safe-right));}
  .content .wrap > *:not(.toc),
  .content .wrap > .hero{width:100%;max-width:none;margin-left:0;margin-right:0;}
  .content .wrap > .toc{width:auto;margin:0;}
  /* Section TOC: collapsed on the right by default; tap outside to close */
  .toc{top:auto;bottom:calc(78px + var(--safe-bottom));right:calc(12px + var(--safe-right));}
  .toc-toggle{display:flex;}
  .toc:not(.open) .toc-panel{display:none;}
  .toc.open .toc-panel{
    display:block;position:fixed;top:0;right:0;bottom:0;
    width:72vw;max-width:240px;max-height:none;border-radius:0;
    border-left:1px solid var(--line);padding:16px 12px calc(24px + var(--safe-bottom));
    z-index:46;
  }
  .toc.open .toc-panel-close{display:inline-block;}
  .toc.open .toc-toggle{display:none;}
  .hero{padding:6px 0 16px;}
  .hero h1{font-size:20px;}
  .section-title{font-size:15.5px;}
  .item{padding:16px 14px;}
  .item-title{font-size:15px;}
  .theme-btn{width:38px;height:38px;font-size:15px;}
  #toTop{width:38px;height:38px;font-size:15px;}
}
@media(max-width:760px){
  .hero h1{font-size:24px;}
  .stats-strip{gap:6px 18px;}
  .stat b{font-size:19px;}
  .stat-read{margin-left:0;}
  .issue-btn{min-width:0;flex:1 1 calc(50% - 4px);}
  .issue-btn .issue-date{white-space:nowrap;}
  .issue-mini{order:3;flex:1 1 calc(50% - 4px);justify-content:center;min-height:34px;}
  .section-title{font-size:19px;}
  .sec-num{font-size:20px;}
  .item-title{font-size:16.5px;}
  .item-summary p{font-size:14.5px;}
  .brief{padding:16px 14px;}
  .board thead{display:none;}
  .board,.board tbody,.board tr{display:block;width:100%;max-width:100%;}
  /* Column width rules (.board td:nth-child(N){width:22%/14%/64%}) are more specific
     than a bare .board td{width:100%}. Re-state nth-child so stacked cards are full width. */
  .board th,.board td,.board th:nth-child(n),.board td:nth-child(n),
  .board.board-cols-4 th:nth-child(n),.board.board-cols-4 td:nth-child(n){
    display:block;width:100%;max-width:100%;box-sizing:border-box;
  }
  .board tr{padding:10px 0;border-bottom:1px solid var(--line);}
  .board tr:last-child{border-bottom:none;}
  .board td{border:none;padding:2px 0;}
  .board td:first-child{white-space:normal;}
  .board td:not(:first-child)::before{content:attr(data-label) "：";color:var(--muted);font-size:12px;font-weight:600;}
  .filter-meta{flex-basis:100%;margin-left:0;}
}
/* Narrow desktop: the reading column is 60% of the viewport, so a 4-column
   period board still squeezes names at 761–1100px. Stack those boards as
   labeled cards; the 3-column daily board keeps its table layout from 761px. */
@media(max-width:1100px){
  .board.board-cols-4 thead{display:none;}
  .board.board-cols-4,.board.board-cols-4 tbody,.board.board-cols-4 tr{display:block;width:100%;max-width:100%;}
  .board.board-cols-4 th:nth-child(n),.board.board-cols-4 td:nth-child(n){
    display:block;width:100%;max-width:100%;box-sizing:border-box;
  }
  .board.board-cols-4 tr{padding:10px 0;border-bottom:1px solid var(--line);}
  .board.board-cols-4 tr:last-child{border-bottom:none;}
  .board.board-cols-4 td{border:none;padding:2px 0;}
  .board.board-cols-4 td:first-child{white-space:normal;}
  .board.board-cols-4 td:not(:first-child)::before{content:attr(data-label) "：";color:var(--muted);font-size:12px;font-weight:600;}
}

/* ===== 首页：今日日报入口 + 过去 48 小时热点 ===== */
.home-view{padding-bottom:28px;}
.home-today{margin:0 0 22px;}
.today-card{
  display:block;background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  padding:18px 20px 16px;box-shadow:var(--shadow-card);text-decoration:none!important;color:inherit!important;
  transition:box-shadow .15s,border-color .15s,transform .15s;position:relative;overflow:hidden;
}
.today-card::before{content:"";position:absolute;left:0;top:0;bottom:0;width:4px;background:var(--accent);}
.today-card:hover{border-color:var(--accent);box-shadow:var(--shadow-card-hover);transform:translateY(-1px);}
.today-card-top{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px 12px;margin:0 0 8px;}
.today-label{font-size:12px;font-weight:700;letter-spacing:.04em;color:var(--accent);text-transform:none;}
.today-date{font-size:22px;font-weight:900;letter-spacing:-.02em;color:var(--ink);line-height:1.2;}
.today-meta{font-size:13px;color:var(--muted);margin:0 0 10px;}
.today-top3{margin:0;padding:0;list-style:none;}
.today-top3 li{display:flex;gap:8px;font-size:13.5px;line-height:1.55;color:var(--ink-2);padding:4px 0;}
.today-top3 .tn{flex:none;width:18px;height:18px;border-radius:50%;background:var(--accent-soft);color:var(--accent);
  font-size:11px;font-weight:700;display:inline-flex;align-items:center;justify-content:center;margin-top:2px;}
.today-go{display:inline-flex;align-items:center;gap:4px;margin-top:12px;font-size:14px;font-weight:700;color:var(--accent)!important;}
.today-empty{padding:16px 18px;border:1px dashed var(--line);border-radius:var(--radius);color:var(--muted);font-size:13.5px;}
.sec-lead{margin:0 0 14px;font-size:15px;color:var(--ink-2);line-height:1.75;}
.home-digests{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:12px 0 8px;}
.digest-card{display:block;background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  padding:14px 16px;text-decoration:none!important;color:inherit!important;box-shadow:var(--shadow-card);}
.digest-card:hover{border-color:var(--accent);box-shadow:var(--shadow-card-hover);}
.digest-card .digest-kicker{font-size:11px;font-weight:650;letter-spacing:.06em;color:var(--accent);margin:0 0 4px;}
.digest-card b{display:block;font-size:15px;font-weight:700;color:var(--title);line-height:1.4;}
.digest-card small{display:block;margin-top:6px;color:var(--muted);font-size:12.5px;line-height:1.5;}
.digest-index{display:flex;flex-direction:column;gap:12px;margin:8px 0 24px;}
.digest-index .digest-card small{-webkit-line-clamp:3;display:-webkit-box;-webkit-box-orient:vertical;overflow:hidden;}

.home-hot-head{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:8px;margin:0 0 4px;}
.home-hot-meta{font-size:12.5px;color:var(--muted);margin:0 0 14px;}
.hot-list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:10px;}
.hot-item{
  display:grid;grid-template-columns:40px 1fr;gap:10px 12px;background:var(--card);border:1px solid var(--line);
  border-radius:var(--radius);padding:14px 16px;box-shadow:var(--shadow-card);
}
.hot-item:hover{border-color:var(--line-strong);box-shadow:var(--shadow-card-hover);}
.hot-rank{font-size:22px;font-weight:900;letter-spacing:-.03em;color:var(--ink);font-variant-numeric:tabular-nums;line-height:1;}
.hot-item.top3 .hot-rank{color:var(--accent);}
.hot-body{min-width:0;}
.hot-title{margin:0 0 6px;font-size:16px;font-weight:700;line-height:1.35;color:var(--ink);}
.hot-title a{color:inherit!important;text-decoration:none!important;}
.hot-title a:hover{color:var(--accent)!important;}
.hot-summary{margin:0 0 8px;font-size:13.5px;line-height:1.65;color:var(--ink-2);
  display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;}
.hot-meta{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;font-size:12px;color:var(--muted);}
.hot-heat{font-variant-numeric:tabular-nums;font-weight:600;color:var(--ink-3);}
.hot-trend{font-weight:600;}
.hot-trend.up{color:var(--ok);} .hot-trend.down{color:var(--hot);} .hot-trend.flat{color:var(--muted);}
.hot-badge{font-size:11px;font-weight:600;padding:1px 7px;border-radius:999px;background:var(--accent-soft);color:var(--accent);}
.hot-more{font-size:12.5px;color:var(--accent)!important;font-weight:600;white-space:nowrap;}
.hot-note{font-size:12.5px;color:var(--muted);margin:12px 0 0;}
.hot-empty{padding:20px;text-align:center;color:var(--muted);font-size:13.5px;border:1px dashed var(--line);border-radius:var(--radius);}
@media(max-width:760px){
  .today-date{font-size:18px;}
  .home-digests{grid-template-columns:1fr;}
  .hot-item{grid-template-columns:32px 1fr;padding:12px 12px;}
  .hot-rank{font-size:18px;}
  .hot-title{font-size:15px;}
}
.int-link.home-link{font-weight:700;}

/* 侧栏浏览入口：热点 / 周报 / 月报 / 模型排行榜 / AI应用百强 / AI HOT 日报，同一套卡片 */
.side-nav{margin:0 6px 14px;display:flex;flex-direction:column;gap:6px;}
.side-nav-label{font-size:11px;font-weight:650;letter-spacing:.08em;color:var(--muted);padding:2px 2px 0;}
.nav-card{display:flex;align-items:center;gap:8px;padding:8px 10px;border:1px solid var(--line);border-radius:var(--radius-control);
  background:var(--card);color:var(--ink)!important;text-decoration:none!important;box-shadow:var(--shadow-card);}
.nav-card:hover{border-color:var(--accent);color:var(--accent)!important;}
.nav-ico{width:22px;height:22px;border-radius:6px;display:inline-flex;align-items:center;justify-content:center;
  background:var(--accent-soft);color:var(--accent);font-size:12px;flex:none;}
.nav-txt{display:flex;flex-direction:column;min-width:0;line-height:1.25;}
.nav-txt b{font-size:13px;font-weight:650;color:inherit;}
.nav-txt small{font-size:11px;font-weight:500;color:var(--muted);}
.nav-card-ext .nav-ico{background:transparent;border:1px dashed var(--line);color:var(--ink-3);}
.issue-lb{font-weight:600;}
/* SPA 按需加载状态（2026-10-06 钉钉兼容改造） */
#view.view-loading{opacity:.5;transition:opacity .15s;}
.view-msg{font-size:12.5px;color:var(--muted);margin:0 0 12px;}
"""

# 放在 <head>：安全存储 / matchMedia 包装 + 旧内核 polyfill + 提前应用主题（避免闪烁）。
# 钉钉等 WebView 里访问 localStorage 可能直接抛 SecurityError，所有存储访问都必须经由 __fdeStore。
HEAD_JS = r"""
(function(){
  var w=window, mem={};
  function ls(){ try{ var s=w.localStorage; if(s){ s.getItem('__fde'); } return s||null; }catch(e){ return null; } }
  w.__fdeStore={
    get:function(k){ try{ var s=ls(); if(s){ var v=s.getItem(k); return v==null?(mem[k]==null?null:mem[k]):v; } }catch(e){} return mem[k]==null?null:mem[k]; },
    set:function(k,v){ mem[k]=v; try{ var s=ls(); if(s) s.setItem(k,v); }catch(e){} }
  };
  w.__fdeDark=function(){ try{ return !!(w.matchMedia && w.matchMedia('(prefers-color-scheme: dark)').matches); }catch(e){ return false; } };
  try{
    if(w.NodeList && !NodeList.prototype.forEach){ NodeList.prototype.forEach=Array.prototype.forEach; }
    var EP=w.Element && Element.prototype;
    if(EP){
      if(!EP.matches){ EP.matches=EP.msMatchesSelector||EP.webkitMatchesSelector; }
      if(!EP.closest){ EP.closest=function(sel){ var el=this; while(el && el.nodeType===1){ if(el.matches(sel)) return el; el=el.parentElement||el.parentNode; } return null; }; }
      if(!EP.remove){ EP.remove=function(){ if(this.parentNode) this.parentNode.removeChild(this); }; }
    }
  }catch(e){}
  try{ var t=w.__fdeStore.get('fde-theme'); if(t==='light'||t==='dark'){ document.documentElement.setAttribute('data-theme', t); } }catch(e){}
})();
"""

THEME_JS = r"""
(function(){
  var root=document.documentElement;
  var KEY='fde-theme';
  var store=window.__fdeStore||{get:function(){return null;},set:function(){}};
  var isDark=window.__fdeDark||function(){ return false; };
  function apply(t){
    if(t==='light'||t==='dark'){ root.setAttribute('data-theme', t); }
    else { root.removeAttribute('data-theme'); }
    var btn=document.getElementById('themeToggle');
    if(btn){
      var cur=root.getAttribute('data-theme');
      if(!cur){ cur=isDark()?'dark':'light'; }
      btn.textContent=cur==='dark'?'\u2600\ufe0f':'\ud83c\udf19';
      btn.title=cur==='dark'?'切换浅色':'切换深色';
    }
  }
  apply(store.get(KEY)||'');
  var btn=document.getElementById('themeToggle');
  if(btn){
    btn.addEventListener('click', function(){
      var cur=root.getAttribute('data-theme');
      if(!cur){ cur=isDark()?'dark':'light'; }
      var next=cur==='dark'?'light':'dark';
      store.set(KEY, next);
      apply(next);
    });
  }
})();
"""

PROGRESS_JS = r"""
(function(){
  var bar=document.getElementById('progress');
  if(!bar) return;
  function tick(){
    var el=document.documentElement;
    var max=el.scrollHeight - el.clientHeight;
    var y=window.pageYOffset||el.scrollTop||0;
    var p=max>0 ? (y/max)*100 : 0;
    bar.style.width=p+'%';
  }
  window.addEventListener('scroll', tick, {passive:true});
  window.addEventListener('resize', tick, {passive:true});
  tick();
})();
"""

TOTOP_JS = r"""
(function(){
  var b=document.getElementById('toTop');
  if(!b) return;
  function onScroll(){ b.classList.toggle('show', (window.pageYOffset||document.documentElement.scrollTop||0)>300); }
  window.addEventListener('scroll', onScroll, {passive:true});
  b.addEventListener('click', function(){ try{ window.scrollTo({top:0,behavior:'smooth'}); }catch(e){ window.scrollTo(0,0); } });
  onScroll();
})();
"""

TOC_JS = r"""
(function(){
  function removeBackdrop(){
    var bd=document.getElementById('tocBackdrop');
    if(bd) bd.remove();
  }
  function closeToc(toc){
    if(!toc) return;
    toc.classList.remove('open');
    var t=toc.querySelector('#tocToggle')||toc.querySelector('.toc-toggle');
    if(t) t.setAttribute('aria-expanded','false');
    removeBackdrop();
  }
  function openToc(toc){
    if(!toc) return;
    toc.classList.add('open');
    var t=toc.querySelector('#tocToggle')||toc.querySelector('.toc-toggle');
    if(t) t.setAttribute('aria-expanded','true');
    // Mobile only: dim the rest of the page; tap outside closes
    if(window.innerWidth<=760){
      removeBackdrop();
      var bd=document.createElement('div');
      bd.id='tocBackdrop';
      bd.className='toc-backdrop';
      bd.addEventListener('click', function(){ closeToc(toc); });
      document.body.appendChild(bd);
    } else {
      removeBackdrop();
    }
  }
  function syncDefault(toc){
    if(!toc) return;
    if(window.innerWidth>760){
      // PC: expanded by default, no backdrop
      openToc(toc);
      removeBackdrop();
    } else {
      closeToc(toc);
    }
  }
  function bindToc(scope){
    var root=scope||document;
    var toc=root.querySelector ? root.querySelector('#secToc') : null;
    if(!toc) toc=document.getElementById('secToc');
    if(!toc) return null;
    if(toc.dataset.bound==='1'){
      syncDefault(toc);
      return toc;
    }
    toc.dataset.bound='1';
    var toggle=toc.querySelector('#tocToggle')||toc.querySelector('.toc-toggle');
    var closeBtn=toc.querySelector('#tocClose')||toc.querySelector('.toc-panel-close');
    if(toggle){
      toggle.addEventListener('click', function(e){
        e.preventDefault();
        e.stopPropagation();
        if(toc.classList.contains('open')) closeToc(toc); else openToc(toc);
      });
    }
    if(closeBtn){
      closeBtn.addEventListener('click', function(e){
        e.preventDefault();
        e.stopPropagation();
        closeToc(toc);
      });
    }
    toc.querySelectorAll('.toc-link').forEach(function(a){
      a.addEventListener('click', function(e){
        /* 目录必须滚到「当前这期」的章节。首页 hash 是 #YYYY-MM-DD，
           若让 <a href="#sec-N"> 改掉 hash，INDEX_JS 会把非日期当成离开日报并回到热点首页。 */
        if(e && e.preventDefault) e.preventDefault();
        if(window.innerWidth<=760) closeToc(toc);
        var href=a.getAttribute('href')||'';
        var id=href.charAt(0)==='#' ? href.slice(1) : href;
        if(!id) return;
        var el=document.getElementById(id);
        if(!el) return;
        var cur=(location.hash||'');
        if(cur.charAt(0)==='#') cur=cur.slice(1);
        var spa=/^\d{4}-\d{2}-\d{2}$/.test(cur) || !!document.getElementById('fdeMeta');
        if(!spa){
          try{
            if(window.history && history.replaceState) history.replaceState(null,'','#'+id);
            else location.hash=id;
          }catch(err){}
        }
        try{ el.scrollIntoView({block:'start', behavior:'smooth'}); }
        catch(err2){
          try{ el.scrollIntoView(true); }
          catch(err3){
            var top=0, n=el;
            while(n){ top+=(n.offsetTop||0); n=n.offsetParent; }
            try{ window.scrollTo(0, top>16 ? top-16 : 0); }catch(err4){}
          }
        }
      });
    });
    var links=[].slice.call(toc.querySelectorAll('.toc-link'));
    function spy(){
      var mid=(window.pageYOffset||document.documentElement.scrollTop||0) + 120;
      var current=null;
      links.forEach(function(a){
        var id=(a.getAttribute('href')||'').slice(1);
        var el=document.getElementById(id);
        if(el && el.offsetTop<=mid) current=a;
      });
      links.forEach(function(a){ a.classList.toggle('active', a===current); });
    }
    window.addEventListener('scroll', spy, {passive:true});
    spy();
    syncDefault(toc);
    return toc;
  }
  window.initSecToc=bindToc;
  if(document.readyState==='loading'){
    document.addEventListener('DOMContentLoaded', function(){ bindToc(document); });
  } else { bindToc(document); }
  window.addEventListener('resize', function(){
    clearTimeout(window.__tocResizeT);
    window.__tocResizeT=setTimeout(function(){
      var toc=document.getElementById('secToc');
      if(toc) syncDefault(toc);
    }, 120);
  });
})();
"""

ENHANCE_JS = r"""
(function(){
  var SITE='https://fde-news.surge.sh';
  function base(){ return /^https?:$/.test(location.protocol) ? location.origin : SITE; }
  function toast(msg){
    var t=document.getElementById('fdeToast');
    if(!t){ t=document.createElement('div'); t.id='fdeToast'; t.className='toast'; t.setAttribute('role','status'); document.body.appendChild(t); }
    t.textContent=msg; t.classList.add('show');
    clearTimeout(t._h); t._h=setTimeout(function(){ t.classList.remove('show'); }, 1800);
  }
  function fallbackCopy(text){
    var ta=document.createElement('textarea'); ta.value=text; ta.setAttribute('readonly','');
    ta.style.position='fixed'; ta.style.top='-1000px'; ta.style.opacity='0';
    document.body.appendChild(ta); ta.select(); var ok=false;
    try{ ok=document.execCommand('copy'); }catch(e){}
    ta.remove(); return ok;
  }
  function copyText(text, cb){
    var done=false;
    function fin(ok){ if(done) return; done=true; try{ cb(ok); }catch(e){} }
    try{
      if(navigator.clipboard && navigator.clipboard.writeText && window.isSecureContext){
        navigator.clipboard.writeText(text).then(function(){ fin(true); }, function(){ fin(fallbackCopy(text)); });
        return;
      }
    }catch(e){}
    fin(fallbackCopy(text));
  }
  function applyFilter(root, lvl){
    root.querySelectorAll('[data-impact-filter]').forEach(function(b){
      var on=b.getAttribute('data-impact-filter')===lvl;
      b.classList.toggle('active', on); b.setAttribute('aria-pressed', on?'true':'false');
    });
    var shown=0;
    root.querySelectorAll('article.item').forEach(function(a){
      var ok=(lvl==='all' || a.getAttribute('data-impact')===lvl);
      a.hidden=!ok; if(ok) shown++;
    });
    root.querySelectorAll('section.section[id^="sec-"]').forEach(function(sec){
      if(sec.id==='sec-hl' || sec.id==='sec-brief') return;
      var hide=false;
      if(lvl!=='all'){ hide=!sec.querySelector('article.item:not([hidden])'); }
      sec.classList.toggle('filtered-out', hide);
      var link=document.querySelector('.toc-link[href="#'+sec.id+'"]');
      if(link) link.classList.toggle('filtered-out', hide);
    });
    var meta=root.querySelector('.filter-meta');
    if(meta) meta.textContent = lvl==='all' ? '' : ('显示 '+shown+' 条 · 再点「全部」恢复');
  }
  document.addEventListener('click', function(e){
    var t=e.target;
    if(!t || !t.closest) return;
    var f=t.closest('[data-impact-filter]');
    if(f){
      e.preventDefault();
      var root=f.closest('.wrap')||document;
      applyFilter(root, f.getAttribute('data-impact-filter'));
      var bar=root.querySelector('.filter-bar');
      if(bar && bar.getBoundingClientRect().top<0){ try{ bar.scrollIntoView({block:'start'}); }catch(err){ bar.scrollIntoView(true); } }
      return;
    }
    var c=t.closest('[data-copy-path], [data-copy-date]');
    if(c){
      e.preventDefault();
      var anc=c.getAttribute('data-copy-anchor')||'';
      var path=c.getAttribute('data-copy-path');
      var url;
      if(path){ url=base()+'/'+String(path).replace(/^\/+/, '')+(anc?('#'+anc):''); }
      else { url=base()+'/reports/'+c.getAttribute('data-copy-date')+'.html'+(anc?('#'+anc):''); }
      copyText(url, function(ok){ toast(ok ? '已复制链接' : ('复制失败，请手动复制：'+url)); });
    }
  });
  document.addEventListener('keydown', function(e){
    if(e.altKey||e.ctrlKey||e.metaKey||e.shiftKey) return;
    var el=e.target||{}; var tag=(el.tagName||'').toUpperCase();
    if(tag==='INPUT'||tag==='TEXTAREA'||tag==='SELECT'||el.isContentEditable) return;
    if(e.key!=='ArrowLeft' && e.key!=='ArrowRight') return;
    var a=document.querySelector('.issue-nav-top [data-nav="'+(e.key==='ArrowLeft'?'prev':'next')+'"]');
    if(a){ e.preventDefault(); a.click(); }
  });
})();
"""


def _js_guard(js: str) -> str:
    """每个功能块独立 <script> + try/catch：一块语法/运行出错不连累其它块。"""
    return ("<script>\ntry{\n" + js.strip() + "\n}catch(e){try{console.error('[fde] block failed', e);}catch(_e){}}\n</script>")


def _js_blocks(*blocks) -> str:
    return "\n".join(_js_guard(b) for b in blocks)


# 桌面端首屏就展开左侧栏（避免 SSR 内容先按窄屏排版再跳动）
NAV_BOOT_JS = "try{ if((window.innerWidth||document.documentElement.clientWidth)>760){ document.body.className+=' nav-open'; } }catch(e){}"


PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>__TITLE__</title>
<style>__CSS__</style>
<script>__HEAD_JS__</script>
</head>
<body>
<div id="progress" aria-hidden="true"></div>
<button class="theme-btn" id="themeToggle" type="button" aria-label="切换主题">🌙</button>
<div class="wrap">
__INNER__
</div>
<button id="toTop" title="回到顶部" aria-label="回到顶部">↑</button>
__SCRIPTS__
</body>
</html>
"""


def render_report_html(report, prev_date=None, next_date=None):
    return (
        PAGE_TEMPLATE.replace("__TITLE__", html_lib.escape(report["title"]))
        .replace("__CSS__", CSS)
        .replace("__HEAD_JS__", HEAD_JS)
        .replace("__SCRIPTS__", _js_blocks(THEME_JS, PROGRESS_JS, TOTOP_JS, TOC_JS, ENHANCE_JS))
        .replace("__INNER__", render_report_inner(report, "page", prev_date, next_date))
    )


COVERAGE_CHIPS = [
    "AI Agent",
    "大模型",
    "Ontology",
    "Harness",
    "论文",
    "GitHub",
    "工具实践",
    "风险安全",
    "AI制药",
    "投融资",
]


# 首页（2026-10-07 热点首页 + 2026-10-06 钉钉兼容加固保留）：
# - 默认 #view 直出「过去 48 小时热点」+ 醒目「今日日报」入口；不再默认填入最新一期全文；
# - 归档树直出；点日期或今日入口才加载当期（SPA）；JS 失效时链接仍跳轻量页；
# - 历史期 data/r/<date>.html 按需 XHR，失败降级跳轻量页；搜索索引首次搜索才加载；
# - 全部 ES5 语法，各功能块独立 <script> + try/catch；localStorage try/catch 不回退。
INDEX_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>FDE 日报</title>
<style>__CSS__</style>
<script>__HEAD_JS__</script>
</head>
<body>
<script>__NAV_BOOT_JS__</script>
<div id="progress" aria-hidden="true"></div>
<button class="theme-btn" id="themeToggle" type="button" aria-label="切换主题">🌙</button>
<button class="menu-fab" id="menuOpen" aria-label="打开菜单">☰</button>
<div class="backdrop" id="backdrop"></div>
<div class="app">
  <aside class="sidebar" id="sidebar">
    <div class="side-head">
      <div class="side-brand">
        <div class="side-logo">FDE</div>
        <div class="side-titles">
          <h1>FDE 日报</h1>
          <div class="muted">Agent 开发 · 每日精选</div>
        </div>
      </div>
      <button class="menu-close" id="menuClose" aria-label="收起菜单">✕</button>
    </div>
    <div class="coverage">__CHIPS__</div>
    <nav class="side-nav" aria-label="站内页面">
      <div class="side-nav-label">浏览</div>
      <a class="nav-card" href="./" data-spa-home="1"><span class="nav-ico">◎</span><span class="nav-txt"><b>过去 48 小时热点</b><small>首页</small></span></a>
      <a class="nav-card" href="weekly.html"><span class="nav-ico">▦</span><span class="nav-txt"><b>FDE 周报</b><small>站内 · 一周综述</small></span></a>
      <a class="nav-card" href="monthly.html"><span class="nav-ico">▦</span><span class="nav-txt"><b>FDE 月报</b><small>站内 · 月度汇总</small></span></a>
      <a class="nav-card" href="leaderboard.html"><span class="nav-ico">▤</span><span class="nav-txt"><b>模型排行榜</b><small>站内</small></span></a>
      <a class="nav-card" href="apps.html"><span class="nav-ico">▣</span><span class="nav-txt"><b>AI应用百强排行榜</b><small>站内 · a16z</small></span></a>
      <a class="nav-card nav-card-ext" href="https://aihot.news/daily" target="_blank" rel="noopener"><span class="nav-ico">↗</span><span class="nav-txt"><b>AI HOT 日报</b><small>外链</small></span></a>
    </nav>
    <div class="search-box">
      <input class="search-input" id="siteSearch" type="search" placeholder="搜索关键词…" autocomplete="off" enterkeyhint="search" />
      <div class="search-meta" id="searchMeta"></div>
    </div>
    <div class="search-results" id="searchResults" hidden></div>
    <div id="tree">__TREE__</div>
  </aside>
  <main class="content"><div class="wrap" id="view">__VIEW__</div></main>
</div>
<button id="toTop" title="回到顶部" aria-label="回到顶部">↑</button>
<script id="fdeMeta" type="application/json">__META__</script>
__SCRIPTS__
</body>
</html>
"""

INDEX_JS = r"""
(function(){
  var META={};
  try{ META=JSON.parse(document.getElementById('fdeMeta').textContent)||{}; }catch(e){ META={}; }
  var ORDER=META.order||[];
  var LATEST=META.latest||ORDER[0]||'';
  var VERS=META.v||{};
  var CACHE={};
  var reqSeq=0;
  var view=document.getElementById('view');
  var HOME_HTML=view ? view.innerHTML : '';
  function $(id){ return document.getElementById(id); }
  function isDate(d){ return !!d && ORDER.indexOf(d)>=0; }
  function each(list, fn){ for(var i=0;i<list.length;i++){ fn(list[i], i); } }
  function xhrGet(url, ok, fail, timeout){
    var done=false, x=null;
    function bad(msg){ if(done) return; done=true; try{ fail(msg); }catch(e){} }
    try{
      x=new XMLHttpRequest();
      x.open('GET', url, true);
      x.onreadystatechange=function(){
        if(x.readyState!==4 || done) return;
        if((x.status>=200 && x.status<300) || (x.status===0 && x.responseText)){ done=true; ok(x.responseText); }
        else { bad('HTTP '+x.status); }
      };
      x.onerror=function(){ bad('network'); };
      x.send(null);
    }catch(e){ bad(String(e)); return; }
    setTimeout(function(){ if(!done){ try{ x.abort(); }catch(e){} bad('timeout'); } }, timeout||15000);
  }
  function escapeRegExp(str){
    var special='.*+?^${}()|[]'+String.fromCharCode(92), out='';
    str=String(str);
    for(var i=0;i<str.length;i++){ var ch=str.charAt(i); out+=(special.indexOf(ch)>=0 ? (String.fromCharCode(92)+ch) : ch); }
    return out;
  }
  function escHtml(t){ return String(t).replace(/[&<>"]/g, function(c){ return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]; }); }
  function highlightView(q){
    if(!q || !view || !document.createTreeWalker) return;
    var walker=document.createTreeWalker(view, 4 /* SHOW_TEXT */, null, false);
    var nodes=[], ql=q.toLowerCase();
    while(walker.nextNode()){
      var n=walker.currentNode;
      if(!n.nodeValue || !n.nodeValue.replace(/\s+/g,'')) continue;
      var tag=(n.parentNode && n.parentNode.tagName)||'';
      if(tag==='SCRIPT'||tag==='STYLE'||tag==='MARK') continue;
      if(n.nodeValue.toLowerCase().indexOf(ql)>=0) nodes.push(n);
    }
    var re=new RegExp(escapeRegExp(q),'ig');
    each(nodes, function(n){
      var wrap=document.createElement('span');
      wrap.innerHTML=escHtml(n.nodeValue).replace(new RegExp(escapeRegExp(escHtml(q)),'ig'), function(m){ return '<mark>'+m+'</mark>'; });
      n.parentNode.replaceChild(wrap, n);
    });
    var first=view.querySelector('mark');
    if(first){ try{ first.scrollIntoView({block:'center',behavior:'smooth'}); }catch(e){ first.scrollIntoView(true); } }
  }
  function markActive(d){
    each(document.querySelectorAll('.tree-date'), function(el){
      var on=!!d && el.getAttribute('data-date')===d;
      if(on){ el.classList.add('active'); } else { el.classList.remove('active'); }
    });
  }
  function afterRender(d, q){
    markActive(d);
    try{ if(window.innerWidth<=760){ document.body.classList.remove('nav-open'); } }catch(e){}
    try{ if(window.initSecToc){ window.initSecToc(view); } }catch(e){}
    try{ window.scrollTo(0,0); }catch(e){}
    try{ if(location.hash!=='#'+d && window.history && history.replaceState){ history.replaceState(null,'','#'+d); } }catch(e){}
    if(q){ setTimeout(function(){ try{ highlightView(q); }catch(e){} }, 30); }
  }
  function showHome(){
    if(!view) return;
    view.classList.remove('view-loading'); view.removeAttribute('aria-busy');
    view.innerHTML=HOME_HTML;
    markActive(null);
    try{ if(window.innerWidth<=760){ document.body.classList.remove('nav-open'); } }catch(e){}
    try{ window.scrollTo(0,0); }catch(e){}
    try{
      if(location.hash && window.history && history.replaceState){
        history.replaceState(null,'', location.pathname + location.search);
      }
    }catch(e){}
  }
  function loadIssue(d, ok, fail){
    if(CACHE[d]!=null){ ok(CACHE[d]); return; }
    var v=VERS[d]||'';
    xhrGet('data/r/'+d+'.html'+(v?('?v='+v):''), function(t){
      if(!t || t.indexOf('class="hero"')<0){ fail('bad fragment'); return; }
      CACHE[d]=t; ok(t);
    }, fail, 15000);
  }
  function show(d, q){
    if(!view) return;
    if(!isDate(d)){
      if(!ORDER.length){ view.innerHTML='<div class="empty-state"><h2>暂无日报</h2><p>reports/ 为空或尚未生成。模板与样式已就绪，下次真实抓取后即可预览。</p></div>'; }
      else { showHome(); }
      return;
    }
    var seq=++reqSeq;
    if(CACHE[d]==null){ view.classList.add('view-loading'); view.setAttribute('aria-busy','true'); }
    loadIssue(d, function(html){
      if(seq!==reqSeq) return;
      view.classList.remove('view-loading'); view.removeAttribute('aria-busy');
      view.innerHTML=html;
      afterRender(d, q);
    }, function(){
      if(seq!==reqSeq) return;
      view.classList.remove('view-loading'); view.removeAttribute('aria-busy');
      location.href='reports/'+d+'.html';   /* 降级：直接打开该期轻量页 */
    });
  }
  window.show=show;
  window.showHome=showHome;

  /* 期数链接 / 归档树 / 首页入口：真实 href 指向轻量页或首页，这里拦截成就地切换 */
  document.addEventListener('click', function(e){
    if(e.defaultPrevented || (e.button && e.button!==0) || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var t=e.target; if(!t || !t.closest) return;
    var home=t.closest('a[data-spa-home]');
    if(home){ e.preventDefault(); showHome(); return; }
    var a=t.closest('a[data-spa-date]');
    if(a){
      var d=a.getAttribute('data-spa-date');
      if(isDate(d)){ e.preventDefault(); show(d); }
      return;
    }
    var y=t.closest('.tree-year');
    if(y && y.parentNode){ e.preventDefault(); y.parentNode.classList.toggle('open'); return; }
    var m=t.closest('.tree-month');
    if(m && m.parentNode){ e.preventDefault(); m.parentNode.classList.toggle('open'); return; }
    var hit=t.closest('.search-hit');
    if(hit){ e.preventDefault(); show(hit.getAttribute('data-date'), hit.getAttribute('data-q')||''); }
  });
  window.addEventListener('hashchange', function(){
    var h=(location.hash||'').slice(1);
    if(isDate(h)){ show(h); return; }
    /* #sec-* 是当前日报的章节锚点，不是期号。不要因此卸载正文、退回热点首页。 */
    if(h.indexOf('sec-')===0){
      var sec=document.getElementById(h);
      if(sec){
        try{ sec.scrollIntoView({block:'start', behavior:'smooth'}); }
        catch(e){ try{ sec.scrollIntoView(true); }catch(e2){} }
      }
      return;
    }
    showHome();
  });
  var h0=(location.hash||'').slice(1);
  if(isDate(h0)){ show(h0); }
  else { markActive(null); }

  /* 搜索：首次输入时才加载 data/search.json */
  var SI=null, siLoading=false, siWait=[];
  function setMeta(t){ var m=$('searchMeta'); if(m) m.textContent=t; }
  function withIndex(cb){
    if(SI){ cb(); return; }
    siWait.push(cb);
    if(siLoading) return;
    siLoading=true; setMeta('正在加载搜索索引…');
    xhrGet('data/search.json'+(META.sv?('?v='+META.sv):''), function(t){
      var arr=null; try{ arr=JSON.parse(t); }catch(e){ arr=null; }
      siLoading=false;
      if(!arr || !arr.length){ siWait=[]; setMeta('搜索索引加载失败，请稍后重试'); return; }
      SI=[]; each(arr, function(r){ SI.push({date:r[0], text:r[1]||'', lower:(r[1]||'').toLowerCase()}); });
      var w=siWait; siWait=[]; each(w, function(f){ try{ f(); }catch(e){} });
    }, function(){ siLoading=false; siWait=[]; setMeta('搜索索引加载失败，请稍后重试'); }, 25000);
  }
  function makeSnippet(text, q){
    var i=text.toLowerCase().indexOf(q.toLowerCase());
    if(i<0) return escHtml(text.slice(0,90))+(text.length>90?'…':'');
    var a=Math.max(0,i-36), b=Math.min(text.length,i+q.length+48);
    var snip=escHtml((a>0?'…':'')+text.slice(a,b)+(b<text.length?'…':''));
    try{ snip=snip.replace(new RegExp(escapeRegExp(escHtml(q)),'ig'), function(mm){ return '<mark>'+mm+'</mark>'; }); }catch(e){}
    return snip;
  }
  function clearSearch(){
    setMeta('');
    var box=$('searchResults'); if(box){ box.hidden=true; box.innerHTML=''; }
    each(document.querySelectorAll('.tree-date'), function(el){ el.classList.remove('search-match'); el.classList.remove('search-dim'); });
  }
  function runSearch(q){
    q=(q||'').replace(/^\s+|\s+$/g,'');
    if(!q){ clearSearch(); return; }
    withIndex(function(){
      var input=$('siteSearch'); if(input && input.value.replace(/^\s+|\s+$/g,'')!==q) return;
      var ql=q.toLowerCase(), hits=[], hitSet={};
      each(SI, function(it){ if(it.lower.indexOf(ql)>=0){ hits.push(it); hitSet[it.date]=true; } });
      each(document.querySelectorAll('.tree-date'), function(el){
        var on=!!hitSet[el.getAttribute('data-date')];
        el.classList.toggle('search-match', on); el.classList.toggle('search-dim', !on);
      });
      each(document.querySelectorAll('.tree-month-group'), function(mg){ if(mg.querySelector('.tree-date.search-match')) mg.classList.add('open'); });
      each(document.querySelectorAll('.tree-year-group'), function(yg){ if(yg.querySelector('.tree-date.search-match')) yg.classList.add('open'); });
      setMeta(hits.length?('找到 '+hits.length+' 期'):'无匹配结果');
      var box=$('searchResults'); if(!box) return;
      box.hidden=false;
      if(!hits.length){ box.innerHTML='<div class="search-meta">试试更短的词，如 Jev、MCP、Harness</div>'; return; }
      var html=[];
      each(hits.slice(0,30), function(hh){
        html.push('<button type="button" class="search-hit" data-date="'+hh.date+'" data-q="'+escHtml(q)+'">'
          +'<div class="search-hit-date">'+hh.date+'</div>'
          +'<div class="search-hit-snip">'+makeSnippet(hh.text,q)+'</div></button>');
      });
      box.innerHTML=html.join('');
    });
  }
  var input=$('siteSearch');
  if(input){
    var timer=null;
    input.addEventListener('focus', function(){ withIndex(function(){ if(!input.value) setMeta(''); }); });
    input.addEventListener('input', function(){
      clearTimeout(timer);
      var q=input.value;
      timer=setTimeout(function(){ runSearch(q); }, 160);
    });
    input.addEventListener('keydown', function(e){
      if(e.key==='Escape' || e.keyCode===27){ input.value=''; runSearch(''); input.blur(); }
      if(e.key==='Enter' || e.keyCode===13){
        e.preventDefault();
        var first=document.querySelector('.search-hit');
        if(first){ show(first.getAttribute('data-date'), input.value.replace(/^\s+|\s+$/g,'')); }
      }
    });
  }
})();
"""

NAV_JS = r"""
(function(){
  /* Left archive sidebar: open on desktop, closed on mobile */
  function syncNavForViewport(){
    if(window.innerWidth > 760){ document.body.classList.add('nav-open'); }
    else { document.body.classList.remove('nav-open'); }
  }
  syncNavForViewport();
  function openNav(){ document.body.classList.add('nav-open'); }
  function closeNav(){ document.body.classList.remove('nav-open'); }
  var mo=document.getElementById('menuOpen');
  var mc=document.getElementById('menuClose');
  var bd=document.getElementById('backdrop');
  if(mo){ mo.addEventListener('click', openNav); }
  if(mc){ mc.addEventListener('click', closeNav); }
  if(bd){ bd.addEventListener('click', closeNav); }
  document.addEventListener('keydown', function(e){ if(e.key==='Escape' || e.keyCode===27){ closeNav(); } });
  window.addEventListener('resize', function(){
    clearTimeout(window.__navResizeT);
    window.__navResizeT=setTimeout(syncNavForViewport, 120);
  });
})();
"""


_BLOCK_END_RE = re.compile(r"</(p|li|h[1-6]|div|td|th|tr|article|section|header|footer|nav|summary|details|ol|ul|table)>|<br\s*/?>", re.I)


def _html_to_text(fragment: str) -> str:
    """近似 textContent：块级结束处补空格，其余标签去掉，合并空白（供搜索索引/摘要）。"""
    t = _BLOCK_END_RE.sub(" ", fragment)
    t = re.sub(r"<[^>]+>", "", t)
    t = html_lib.unescape(t)
    return re.sub(r"[\x00-\x20\u00a0\u3000]+", " ", t).strip()


def _short_hash(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()[:10]


def render_tree_html(dates_desc):
    if not dates_desc:
        return '<div class="sub" style="margin:8px;color:var(--muted);font-size:13px;">暂无归档，等待下一期日报。</div>'
    latest = dates_desc[0]
    years = {}
    for d in dates_desc:
        y, m, _ = d.split("-")
        years.setdefault(y, {}).setdefault(m, []).append(d)
    out = []
    for y in sorted(years, reverse=True):
        y_open = " open" if y == latest[:4] else ""
        out.append(f'<div class="tree-year-group{y_open}" data-year="{y}">'
                   f'<button type="button" class="tree-year"><span class="tree-caret">\u25BE</span><span>{y} 年</span></button>'
                   '<div class="tree-year-body">')
        for m in sorted(years[y], reverse=True):
            m_open = " open" if f"{y}-{m}" == latest[:7] else ""
            out.append(f'<div class="tree-month-group{m_open}" data-ym="{y}-{m}">'
                       f'<button type="button" class="tree-month"><span class="tree-caret">\u25BE</span><span>{m} 月</span></button>'
                       '<div class="tree-month-body">')
            for d in sorted(years[y][m], reverse=True):
                # 首页默认热点视图，不预高亮最新期；进入某期后由 JS markActive
                out.append(f'<a class="tree-date" href="reports/{d}.html" data-date="{d}" data-spa-date="{d}">{d}</a>')
            out.append("</div></div>")
        out.append("</div></div>")
    return "".join(out)



# ===================== 首页热点（数据：data/hot.json，由 fetch_hot.py 抓取） =====================
HOT_DATA = os.path.join(ROOT, "data", "hot.json")
HOT_STATUS = os.path.join(ROOT, "data", "hot_status.json")
HOT_DISPLAY_N = 10


def _load_hot_data():
    try:
        with open(HOT_DATA, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("entries"), list):
            return data
    except Exception:  # noqa: BLE001
        pass
    return None


def _top3_from_report(report):
    """从要点速览里抽出必读 Top3 文案（最多 3 条）。"""
    out = []
    for it in report.get("highlights") or []:
        head = it.get("head") or ""
        if re.search(r"Top\s*3|必读", head) and it.get("subs"):
            for s in it["subs"][:3]:
                t = re.sub(r"\*\*(.+?)\*\*", r"\1", s).strip()
                if t:
                    out.append(t)
            break
    return out


def _clip_text(s, n=160):
    s = re.sub(r"\s+", " ", (s or "").strip())
    if len(s) <= n:
        return s
    return s[: n - 1].rstrip() + "…"


def _fmt_heat(v):
    if isinstance(v, (int, float)):
        if v >= 100:
            return str(int(round(v)))
        return f"{v:.1f}".rstrip("0").rstrip(".")
    return ""


def _fmt_trend(trend, pct):
    if not trend:
        return "", ""
    label = {"up": "上升", "down": "下降", "flat": "持平"}.get(trend, trend)
    cls = trend if trend in ("up", "down", "flat") else "flat"
    if isinstance(pct, (int, float)):
        sign = "+" if pct > 0 else ""
        label = f"{label} {sign}{pct:.1f}%".replace("+-", "-")
    return cls, label


def _digest_overview(rep, n=160):
    for blk in rep.get("preface") or []:
        if "总述" in (blk.get("title") or ""):
            text = " ".join(blk.get("text") or [])
            return _clip_text(text, n) if text else ""
    return ""


def _digest_headline(rep):
    for sec in rep.get("sections") or []:
        if "头条" in (sec.get("name") or ""):
            items = sec.get("items") or []
            if items:
                head = items[0].get("head") or ""
                m = re.match(r"\*\*(.+?)\*\*", head)
                return m.group(1) if m else re.sub(r"\*\*", "", head)
    return ""


def _count_digest_items(rep):
    n = 0
    for sec in rep.get("sections") or []:
        for it in sec.get("items") or []:
            head = it.get("head") or ""
            if "无重大" in head and not it.get("subs"):
                continue
            n += 1
    return n


def render_home_view(reports, weeklies=None, monthlies=None):
    """首页默认视图：醒目今日日报入口 + 周报/月报入口 + 过去约 48 小时热点列表（不展示来源站名）。"""
    parts = ['<div class="home-view">']

    # —— 今日 / 最新日报入口 ——
    parts.append('<section class="home-today" aria-label="最新日报">')
    parts.append('<div class="kicker">最新日报</div>')
    if reports:
        latest = max(reports, key=lambda r: r["date"])
        date = latest["date"]
        n_items = sum(len(s["items"]) for s in latest.get("sections") or [])
        wd = _weekday(date)
        top3 = _top3_from_report(latest)
        meta_bits = []
        if n_items:
            meta_bits.append(f"{n_items} 条精选")
        if wd:
            meta_bits.append(wd)
        meta = " · ".join(meta_bits) if meta_bits else "点击阅读完整日报"
        parts.append(
            f'<a class="today-card" href="reports/{date}.html" data-spa-date="{date}">'
            f'<div class="today-card-top"><span class="today-label">今日日报</span>'
            f'<span class="today-date">{html_lib.escape(date)}</span></div>'
            f'<div class="today-meta">{html_lib.escape(meta)}</div>'
        )
        if top3:
            parts.append('<ol class="today-top3">')
            for i, t in enumerate(top3, 1):
                parts.append(
                    f'<li><span class="tn">{i}</span><span>{inline(_clip_text(t, 120))}</span></li>'
                )
            parts.append("</ol>")
        parts.append('<span class="today-go">阅读本期 →</span></a>')
    else:
        parts.append('<div class="today-empty">暂无日报，等待下一期生成。</div>')
    parts.append("</section>")

    # —— 最新周报 / 月报入口（静态链接，不进入日报 SPA） ——
    weeklies = weeklies or []
    monthlies = monthlies or []
    if weeklies or monthlies:
        parts.append('<section class="home-digests" aria-label="周报与月报">')
        if weeklies:
            w = weeklies[0]
            key = w["key"]
            hl = _digest_headline(w) or w.get("period") or key
            parts.append(
                f'<a class="digest-card" href="weekly/{html_lib.escape(key)}.html">'
                f'<div class="digest-kicker">最新周报</div>'
                f"<b>{inline(w.get('title') or ('FDE 周报 ' + key))}</b>"
                f"<small>{inline(_clip_text(hl, 80))}</small></a>"
            )
        if monthlies:
            mrep = monthlies[0]
            key = mrep["key"]
            hl = _digest_headline(mrep) or mrep.get("period") or key
            parts.append(
                f'<a class="digest-card" href="monthly/{html_lib.escape(key)}.html">'
                f'<div class="digest-kicker">最新月报</div>'
                f"<b>{inline(mrep.get('title') or ('FDE 月报 ' + key))}</b>"
                f"<small>{inline(_clip_text(hl, 80))}</small></a>"
            )
        parts.append("</section>")

    # —— 热点列表 ——
    hot = _load_hot_data()
    parts.append('<section class="home-hot" aria-label="过去 48 小时热点">')
    parts.append('<div class="home-hot-head">')
    parts.append('<h2 class="section-title kicker-title" style="margin:0"><span class="sec-name">过去 48 小时热点</span></h2>')
    parts.append("</div>")

    if not hot or not hot.get("entries"):
        parts.append('<div class="hot-empty">热点数据暂未就绪，稍后再看；早报入口仍可用。</div>')
        parts.append("</section></div>")
        return "\n".join(parts)

    wh = hot.get("windowHours") or 48
    total = len(hot["entries"])
    show_n = min(HOT_DISPLAY_N, total)
    entries = hot["entries"][:show_n]
    updated = hot.get("computedAtLocal") or hot.get("fetchedAt") or ""
    # 展示用短时间
    updated_short = updated
    if isinstance(updated, str) and "T" in updated:
        updated_short = updated.replace("T", " ").split("+")[0][:16]
    meta_line = f"近 {wh} 小时 · 更新于 {html_lib.escape(updated_short)}"
    if total > HOT_DISPLAY_N:
        meta_line += f" · 展示最热 {show_n} / {total} 条"
    elif total < HOT_DISPLAY_N:
        meta_line += f" · 共 {total} 条（不足 {HOT_DISPLAY_N}，全部展示）"
    else:
        meta_line += f" · 共 {total} 条"
    parts.append(f'<p class="home-hot-meta">{meta_line}</p>')
    parts.append('<ol class="hot-list">')
    for e in entries:
        rank = e.get("rank")
        title = e.get("title") or ""
        summary = e.get("summary") or e.get("latest") or ""
        url = e.get("url") or ""
        heat = _fmt_heat(e.get("heat"))
        tcls, tlab = _fmt_trend(e.get("trend"), e.get("trendPct"))
        top_cls = " top3" if isinstance(rank, int) and rank <= 3 else ""
        parts.append(f'<li class="hot-item{top_cls}">')
        parts.append(f'<div class="hot-rank">{rank if rank is not None else "·"}</div>')
        parts.append('<div class="hot-body">')
        if url:
            parts.append(
                f'<h3 class="hot-title"><a href="{html_lib.escape(url)}" target="_blank" rel="noopener">'
                f"{inline(title)}</a></h3>"
            )
        else:
            parts.append(f'<h3 class="hot-title">{inline(title)}</h3>')
        if summary:
            parts.append(f'<p class="hot-summary">{inline(_clip_text(summary, 180))}</p>')
        parts.append('<div class="hot-meta">')
        if heat:
            parts.append(f'<span class="hot-heat">热度 {html_lib.escape(heat)}</span>')
        if tlab:
            parts.append(f'<span class="hot-trend {html_lib.escape(tcls)}">{html_lib.escape(tlab)}</span>')
        for b in (e.get("badges") or [])[:2]:
            if b:
                parts.append(f'<span class="hot-badge">{html_lib.escape(str(b))}</span>')
        sc = e.get("sourceCount")
        if isinstance(sc, int) and sc > 0:
            parts.append(f'<span>{sc} 家媒体跟进</span>')
        if url:
            parts.append(
                f'<a class="hot-more" href="{html_lib.escape(url)}" target="_blank" rel="noopener">详情 ↗</a>'
            )
        parts.append("</div></div></li>")
    parts.append("</ol>")
    if total < HOT_DISPLAY_N:
        parts.append(
            f'<p class="hot-note">当前源站共返回 {total} 条，已全部展示'
            f"（目标约 {HOT_DISPLAY_N} 条）。</p>"
        )
    parts.append("</section></div>")
    return "\n".join(parts)


def render_index_html(reports, weeklies=None, monthlies=None):
    """返回 (index.html 文本, {相对 public/ 的路径: 内容})。"""
    ordered = sorted(reports, key=lambda r: r["date"])
    frags = {}
    for i, r in enumerate(ordered):
        prev_d = ordered[i - 1]["date"] if i > 0 else None
        next_d = ordered[i + 1]["date"] if i + 1 < len(ordered) else None
        frags[r["date"]] = render_report_inner(r, "spa", prev_d, next_d)
    dates_desc = sorted(frags, reverse=True)
    latest = dates_desc[0] if dates_desc else ""
    extra = {f"data/r/{d}.html": h for d, h in frags.items()}
    search = [[d, _html_to_text(frags[d])] for d in dates_desc]
    search_json = json.dumps(search, ensure_ascii=False, separators=(",", ":"))
    extra["data/search.json"] = search_json
    meta = {
        "order": dates_desc,
        "latest": latest,
        "v": {d: _short_hash(h) for d, h in frags.items()},
        "sv": _short_hash(search_json),
    }
    meta_json = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    # 默认视图 = 热点首页 + 今日日报入口（不再服务端直出最新一期全文）
    view = render_home_view(reports, weeklies, monthlies)
    chips = "".join(f'<span class="cov-chip">{html_lib.escape(c)}</span>' for c in COVERAGE_CHIPS)
    html = (
        INDEX_TEMPLATE.replace("__CSS__", CSS)
        .replace("__HEAD_JS__", HEAD_JS)
        .replace("__NAV_BOOT_JS__", NAV_BOOT_JS)
        .replace("__CHIPS__", chips)
        .replace("__TREE__", render_tree_html(dates_desc))
        .replace("__META__", meta_json)
        .replace("__SCRIPTS__", _js_blocks(THEME_JS, PROGRESS_JS, TOTOP_JS, TOC_JS, ENHANCE_JS, NAV_JS, INDEX_JS))
        .replace("__VIEW__", view)
    )
    return html, extra


# ===================== 模型排行榜（数据：data/leaderboard.json，由 fetch_leaderboard.py 抓取） =====================
# build 阶段只读本地 JSON，绝不联网；无数据/数据损坏时输出空状态页，不影响其余页面构建。
LB_DATA = os.path.join(ROOT, "data", "leaderboard.json")
LB_HIST_DIR = os.path.join(ROOT, "data", "leaderboard")
LB_STATUS = os.path.join(ROOT, "data", "leaderboard_status.json")

# 原始评测机构主页（仅收录确认的官方站点；其余只显示名称）
LB_OPERATOR_LINKS = {
    "Artificial Analysis": "https://artificialanalysis.ai/",
    "LMArena": "https://lmarena.ai/leaderboard",
    "LiveBench": "https://livebench.ai/",
    "Epoch AI": "https://epoch.ai/benchmarks",
    "EQ-Bench": "https://eqbench.com/",
    "Vals AI": "https://www.vals.ai/",
}

LB_CSS = r"""
/* ===== leaderboard page ===== */
.lb-page .wrap{padding-top:56px;}
@media(min-width:761px){ .lb-page .wrap{width:92%;max-width:1120px;} }
.lb-fresh{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;font-size:13px;color:var(--ink-3);}
.lb-fresh b{font-weight:600;color:var(--ink);font-variant-numeric:tabular-nums;}
.lb-warn{display:inline-block;font-size:12px;font-weight:600;color:var(--amber);background:var(--amber-soft);border-radius:var(--radius-mark);padding:2px 8px;}
.lb-tabs{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 14px;}
.lb-tab{font:inherit;font-size:14px;font-weight:600;padding:6px 16px;cursor:pointer;border:1px solid var(--line);border-radius:999px;background:var(--card);color:var(--ink-2);}
.lb-tab:hover{border-color:var(--line-strong);}
.lb-tab.active{border-color:var(--accent);background:var(--accent-soft);color:var(--accent);}
.lb-desc{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:14px 18px;margin:0 0 14px;box-shadow:var(--shadow-card);}
.lb-desc p{margin:0;font-size:14.5px;color:var(--ink-2);line-height:1.7;}
.lb-desc .lb-howto{margin-top:6px;font-size:13px;color:var(--muted);}
.lb-desc .lb-meta{margin-top:8px;display:flex;flex-wrap:wrap;gap:6px;}
.lb-toolbar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:0 0 12px;}
.lb-toolbar .search-input{flex:1 1 220px;max-width:320px;}
.lb-sort{font:inherit;font-size:12.5px;padding:6px 8px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink-2);}
.lb-count{font-size:12px;color:var(--muted);margin-left:auto;}
.lb-table-wrap{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);overflow-x:auto;-webkit-overflow-scrolling:touch;box-shadow:var(--shadow-card);}
.lb-table{width:100%;border-collapse:collapse;font-size:13.5px;line-height:1.5;}
.lb-table th{position:sticky;top:0;background:var(--bg-sunk);color:var(--ink-3);font-weight:600;font-size:12px;text-align:left;padding:9px 10px;border-bottom:1px solid var(--line-strong);white-space:nowrap;}
.lb-table th[data-sort]{cursor:pointer;user-select:none;}
.lb-table th[data-sort]:hover{color:var(--accent);}
.lb-table th .th-sub{display:block;font-weight:400;font-size:10.5px;color:var(--muted);}
.lb-table th.sorted{color:var(--accent);}
.lb-table th .arr{font-size:10px;margin-left:3px;opacity:.7;}
.lb-table td{padding:10px;border-bottom:1px solid var(--line);vertical-align:middle;color:var(--ink-2);}
.lb-table tr:last-child td{border-bottom:none;}
.lb-table tbody tr:hover td{background:var(--accent-soft);}
.lb-table .num{font-variant-numeric:tabular-nums;white-space:nowrap;text-align:right;}
.lb-table th.num{text-align:right;}
.c-rank{width:64px;white-space:nowrap;}
.rk{font-size:20px;font-weight:900;letter-spacing:-.03em;color:var(--ink);font-variant-numeric:tabular-nums;}
tr.top3 .rk{color:var(--accent);}
.dl{display:inline-block;font-size:11px;font-weight:600;margin-left:4px;vertical-align:3px;}
.dl-up{color:var(--ok);} .dl-down{color:var(--hot);} .dl-same{color:var(--muted);font-weight:400;}
.dl-new{color:var(--accent);background:var(--accent-soft);border-radius:4px;padding:0 4px;}
.m-name{font-weight:650;color:var(--ink)!important;font-size:14.5px;}
.m-name:hover{color:var(--accent)!important;}
.m-sub{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;margin-top:2px;font-size:12px;color:var(--muted);}
.m-badge{font-size:11px;border:1px solid var(--line);border-radius:999px;padding:0 7px;color:var(--ink-3)!important;line-height:18px;}
a.m-badge:hover{color:var(--accent)!important;border-color:var(--accent);text-decoration:none;}
.ev{white-space:nowrap;}
.ev b{font-weight:600;color:var(--ink);font-variant-numeric:tabular-nums;}
.cf{display:inline-flex;align-items:center;gap:5px;font-size:11.5px;color:var(--muted);margin-left:6px;cursor:help;}
.cf i{width:6px;height:6px;border-radius:50%;display:inline-block;}
.cf-HIGH i{background:var(--ok);} .cf-MEDIUM i{background:var(--accent);} .cf-LOW i{background:var(--amber);}
.price{white-space:nowrap;}
.price a{color:inherit!important;}
.sc{display:flex;align-items:center;justify-content:flex-end;gap:8px;}
.sc b{font-size:16px;font-weight:800;color:var(--ink);font-variant-numeric:tabular-nums;min-width:38px;text-align:right;}
.sc .bar{width:64px;height:4px;border-radius:2px;background:var(--bg-muted);overflow:hidden;}
.sc .bar i{display:block;height:100%;background:var(--accent);border-radius:2px;}
.lb-empty{padding:28px;text-align:center;color:var(--muted);}
.lb-notes{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin:22px 0 0;}
.lb-note{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:16px 18px;box-shadow:var(--shadow-card);}
.lb-note ul{margin:0;padding-left:1.2em;}
.lb-note li{font-size:13.5px;color:var(--ink-2);line-height:1.75;margin:3px 0;}
.lb-src-groups{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px;margin-top:4px;}
.lb-src-group{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:14px 16px;box-shadow:var(--shadow-card);}
.lb-src-group h3{margin:0 0 2px;font-size:14.5px;font-weight:700;color:var(--ink);}
.lb-src-group .blurb{font-size:12px;color:var(--muted);margin-bottom:8px;line-height:1.55;}
.lb-src{display:flex;justify-content:space-between;gap:8px;font-size:12.5px;padding:4px 0;border-top:1px dashed var(--line);color:var(--ink-2);}
.lb-src span.op{color:var(--muted);font-size:11.5px;}
.lb-src b{font-weight:600;color:var(--accent);font-variant-numeric:tabular-nums;white-space:nowrap;}
.lb-src-more{font-size:11.5px;color:var(--muted);margin-top:6px;}
.lb-section{margin-top:34px;}
@media(max-width:760px){
  .lb-page .wrap{padding-top:64px;}
  .lb-notes{grid-template-columns:1fr;}
  .lb-toolbar .search-input{max-width:none;flex-basis:100%;}
  .lb-count{margin-left:0;flex-basis:100%;}
  .lb-tab{padding:5px 13px;font-size:13.5px;}
  .lb-table-wrap{background:transparent;border:none;box-shadow:none;overflow:visible;}
  .lb-table thead{display:none;}
  .lb-table,.lb-table tbody{display:block;width:100%;}
  .lb-table tr{display:grid;grid-template-columns:repeat(6,1fr);gap:6px 8px;align-items:center;
    background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:12px 14px;margin:0 0 10px;}
  .lb-table tbody tr:hover td{background:transparent;}
  .lb-table td{display:block;border:none;padding:0;text-align:left!important;}
  .lb-table td.c-rank{grid-row:1;grid-column:1;width:auto;}
  .lb-table td.c-model{grid-row:1;grid-column:2 / span 4;}
  .lb-table td.c-score{grid-row:1;grid-column:6;}
  .lb-fresh{flex-direction:column;align-items:flex-start;gap:2px;}
  .lb-fresh .meta-sep{display:none;}
  .lb-table td.c-date,.lb-table td.c-ev{grid-column:span 3;font-size:12.5px;}
  .lb-table td.c-cached,.lb-table td.c-in,.lb-table td.c-out{grid-column:span 2;font-size:12.5px;}
  .lb-table td[data-label]::before{content:attr(data-label);display:block;font-size:10.5px;color:var(--muted);line-height:1.4;}
  .sc{flex-direction:column;align-items:flex-end;gap:3px;}
  .sc .bar{width:44px;}
  .rk{font-size:22px;}
  .dl{display:block;margin:0;vertical-align:0;}
}
"""

LB_JS = r"""
(function(){
  var el=document.getElementById('lbData'); if(!el) return;
  var D; try{ D=JSON.parse(el.textContent); }catch(e){ return; }
  var boards=D.boards||[]; if(!boards.length) return;
  var state={board:boards[0].key, filter:'all', q:'', sort:'rank', dir:1};
  var h=(location.hash||'').slice(1);
  if(boards.some(function(b){return b.key===h;})) state.board=h;
  function $(id){ return document.getElementById(id); }
  function esc(s){ return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];}); }
  function cur(){ for(var i=0;i<boards.length;i++){ if(boards[i].key===state.board) return boards[i]; } return boards[0]; }
  function fmtCny(v){
    if(v==null||isNaN(v)) return '—';
    var s = v>=0.1 ? String(Math.round(v*100+1e-9)/100) : String(parseFloat(Number(v).toPrecision(3)));
    return '¥'+s;
  }
  function priceTitle(p, which){
    if(!p) return '';
    var sym=p.currency==='USD'?'$':(p.currency==='CNY'?'¥':(p.currency+' '));
    var raw=p[which]; var t=[];
    if(raw!=null) t.push('官方报价 '+sym+raw+' / 百万 Token');
    if(p.currency && p.currency!=='CNY' && D.fx) t.push('按 '+D.fx.asOf+' '+(D.fx.sourceName||'')+' 汇率 '+D.fx.rate+' 折算');
    if(p.verifiedOn) t.push('核对于 '+p.verifiedOn);
    if(p.note) t.push(p.note);
    return t.join(' · ');
  }
  function rows(){
    var b=cur(), list;
    if(state.filter==='all'){ list=b.entries.slice(); }
    else{
      var seen={}; list=[];
      b.entries.concat(b.filterEntries||[]).forEach(function(e){
        if(seen[e.model.slug]) return; seen[e.model.slug]=1;
        var a=e.access||{};
        if(state.filter==='domestic' ? a.domestic : !!a.weightsUrl) list.push(e);
      });
      list.sort(function(x,y){return x.rank-y.rank;}); list=list.slice(0,30);
    }
    var q=state.q.trim().toLowerCase();
    if(q){ list=list.filter(function(e){ var m=e.model; return (m.name+' '+(m.provider||'')+' '+m.slug).toLowerCase().indexOf(q)>=0; }); }
    var k=state.sort, dir=state.dir;
    function val(e){
      var p=e.price||{};
      switch(k){
        case 'released': return e.model.releasedAt||'';
        case 'evidence': return e.sourceCount==null?-1:e.sourceCount;
        case 'cached': return p.cachedCny==null?Infinity*dir:p.cachedCny;
        case 'input': return p.inputCny==null?Infinity*dir:p.inputCny;
        case 'output': return p.outputCny==null?Infinity*dir:p.outputCny;
        case 'score': return e.score==null?-1:e.score;
        case 'delta': return e.delta==null?-999:e.delta;
        default: return e.rank;
      }
    }
    list.sort(function(a,b){ var x=val(a), y=val(b); if(x<y) return -dir; if(x>y) return dir; return a.rank-b.rank; });
    return list;
  }
  function deltaHtml(e){
    if(!D.baseline) return '';
    if(e.isNew) return '<span class="dl dl-new" title="相对 '+esc(D.baseline)+' 快照新进本榜">NEW</span>';
    if(e.delta==null) return '';
    if(e.delta>0) return '<span class="dl dl-up" title="相对 '+esc(D.baseline)+' 上升 '+e.delta+' 名">↑'+e.delta+'</span>';
    if(e.delta<0) return '<span class="dl dl-down" title="相对 '+esc(D.baseline)+' 下降 '+(-e.delta)+' 名">↓'+(-e.delta)+'</span>';
    return '<span class="dl dl-same" title="与 '+esc(D.baseline)+' 持平">–</span>';
  }
  function rowHtml(e){
    var m=e.model, p=e.price||{}, a=e.access||{}, st=e.stability||{};
    var badges='';
    if(a.weightsUrl) badges+='<a class="m-badge" href="'+esc(a.weightsUrl)+'" target="_blank" rel="noopener">开源权重 ↗</a>';
    if(a.domestic) badges+='<span class="m-badge">国产</span>';
    var cfTitle='';
    if(st.from!=null && st.to!=null){
      cfTitle='名次浮动范围：'+(st.from===st.to?('第 '+st.from+' 名'):(st.from+'—'+st.to+' 名'))+'（'+(st.scenarios||'?')+' 个对照情景'+(st.unavailable?('，'+st.unavailable+' 个情景证据不足'):'')+'；不是置信区间）';
    }
    var pr=function(cls,lab,key,raw){
      var v=fmtCny(p[key]); var t=priceTitle(p,raw);
      var inner=(p.officialUrl&&p[key]!=null)?'<a href="'+esc(p.officialUrl)+'" target="_blank" rel="noopener" title="'+esc(t)+'">'+v+'</a>':'<span title="'+esc(t)+'">'+v+'</span>';
      return '<td class="num price '+cls+'" data-label="'+lab+'">'+inner+'</td>';
    };
    var score=e.score==null?'—':Number(e.score).toFixed(1);
    var w=e.score==null?0:Math.max(0,Math.min(100,e.score));
    return '<tr class="'+(e.rank<=3?'top3':'')+'">'
      +'<td class="c-rank"><span class="rk">'+(e.rank<10&&e.rank>=0?'0':'')+e.rank+'</span>'+deltaHtml(e)+'</td>'
      +'<td class="c-model"><a class="m-name" href="'+esc(e.detailUrl)+'" target="_blank" rel="noopener" title="在 AI HOT 查看详情">'+esc(m.name)+'</a>'
      +'<div class="m-sub"><span>'+esc(m.provider||'')+'</span>'+badges+'</div></td>'
      +'<td class="num c-date" data-label="上线日期">'+esc(m.releasedAt||'—')+'</td>'
      +'<td class="c-ev" data-label="评测证据"><span class="ev"><b>'+(e.sourceCount==null?'—':e.sourceCount)+'</b> 项评测</span>'
      +'<span class="cf cf-'+esc(e.confidence)+'" title="'+esc(cfTitle)+'"><i></i>'+esc(e.confidenceLabel||'')+'</span></td>'
      +pr('c-cached','缓存价格 /百万','cachedCny','cached')
      +pr('c-in','输入价格 /百万','inputCny','input')
      +pr('c-out','输出价格 /百万','outputCny','output')
      +'<td class="num c-score"><div class="sc"><b>'+score+'</b><span class="bar"><i style="width:'+w+'%"></i></span></div></td>'
      +'</tr>';
  }
  function render(){
    var b=cur();
    document.querySelectorAll('.lb-tab').forEach(function(t){ var on=t.getAttribute('data-board')===b.key; t.classList.toggle('active',on); t.setAttribute('aria-selected',on?'true':'false'); });
    document.querySelectorAll('[data-lb-filter]').forEach(function(t){ var on=t.getAttribute('data-lb-filter')===state.filter; t.classList.toggle('active',on); t.setAttribute('aria-pressed',on?'true':'false'); });
    var meta=[];
    if(b.sourceCount!=null) meta.push('<span class="chip">'+b.sourceCount+' 项评测</span>');
    if(b.operatorCount!=null) meta.push('<span class="chip">'+b.operatorCount+' 家机构</span>');
    if(b.modelCount!=null) meta.push('<span class="chip">'+b.modelCount+' 个模型参评</span>');
    if(b.stale) meta.push('<span class="lb-warn">本榜本次抓取失败，沿用 '+esc((b.fetchedAt||'').slice(0,16).replace('T',' '))+' 的数据</span>');
    $('lbDesc').innerHTML='<p>'+esc(b.description||'')+'</p>'+(b.howToRead?'<p class="lb-howto">'+esc(b.howToRead)+'</p>':'')
      +'<div class="lb-meta">'+meta.join('')+'<a class="chip" href="'+esc(b.url)+'" target="_blank" rel="noopener">AI HOT 原榜 ↗</a></div>';
    var list=rows();
    $('lbBody').innerHTML=list.length?list.map(rowHtml).join(''):'<tr><td colspan="8" class="lb-empty">没有匹配的模型</td></tr>';
    var total=state.filter==='all'?b.entries.length:null;
    $('lbCount').textContent='显示 '+list.length+' 个模型'+(state.filter==='all'?'（'+b.name+'榜 Top '+total+'）':'（筛选后保留原榜名次）');
    document.querySelectorAll('.lb-table th[data-sort]').forEach(function(th){
      var on=th.getAttribute('data-sort')===state.sort; th.classList.toggle('sorted',on);
      var ar=th.querySelector('.arr'); if(ar) ar.textContent=on?(state.dir>0?'▲':'▼'):'';
    });
    var sel=$('lbSort'); if(sel) sel.value=state.sort+':'+state.dir;
  }
  document.addEventListener('click',function(ev){
    var t=ev.target; if(!t||!t.closest) return;
    var tab=t.closest('.lb-tab');
    if(tab){ state.board=tab.getAttribute('data-board'); try{ history.replaceState(null,'','#'+state.board); }catch(e2){} render(); return; }
    var f=t.closest('[data-lb-filter]');
    if(f){ state.filter=f.getAttribute('data-lb-filter'); render(); return; }
    var th=t.closest('th[data-sort]');
    if(th){
      var k=th.getAttribute('data-sort');
      if(state.sort===k){ state.dir=-state.dir; }
      else { state.sort=k; state.dir=(k==='score'||k==='evidence'||k==='released'||k==='delta')?-1:1; }
      render();
    }
  });
  var q=$('lbSearch'); if(q){ q.addEventListener('input',function(){ state.q=q.value; render(); }); q.addEventListener('keydown',function(e){ if(e.key==='Escape'){ q.value=''; state.q=''; render(); } }); }
  var sel=$('lbSort'); if(sel){ sel.addEventListener('change',function(){ var p=sel.value.split(':'); state.sort=p[0]; state.dir=parseInt(p[1],10)||1; render(); }); }
  window.addEventListener('hashchange',function(){ var h=(location.hash||'').slice(1); if(boards.some(function(b){return b.key===h;})){ state.board=h; render(); } });
  render();
})();
"""

LB_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>模型排行榜 · FDE 日报</title>
<meta name="description" content="大模型排行榜（数据来自 AI HOT 排行榜，每日随 FDE 日报更新）">
<style>__CSS__</style>
<script>__HEAD_JS__</script>
</head>
<body class="lb-page">
<div id="progress" aria-hidden="true"></div>
<button class="theme-btn" id="themeToggle" type="button" aria-label="切换主题">🌙</button>
<div class="wrap">
__INNER__
</div>
<button id="toTop" title="回到顶部" aria-label="回到顶部">↑</button>
<script id="lbData" type="application/json">__DATA__</script>
__SCRIPTS__
</body>
</html>
"""


def _lb_read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return None


def _lb_fmt_time(iso):
    """'2026-10-01T11:58:45+08:00' → '2026-10-01 11:58'（数据里已是 Asia/Shanghai）。"""
    if not iso:
        return "未知"
    return iso[:16].replace("T", " ")


def _lb_baseline(data):
    """取早于本次抓取日期的最近一份历史快照，用于计算排名变化；没有就返回 (None, None)。"""
    cur_day = (data.get("fetchedAt") or "")[:10]
    snaps = sorted(glob.glob(os.path.join(LB_HIST_DIR, "*.json")))
    for f in reversed(snaps):
        day = os.path.basename(f)[:-5]
        if DATE_RE.fullmatch(day) and day < cur_day:
            snap = _lb_read(f)
            if snap and snap.get("boards"):
                return day, snap
    return None, None


def render_leaderboard_html(latest_date=None):
    data = _lb_read(LB_DATA)
    status = _lb_read(LB_STATUS) or {}
    ok = bool(data and data.get("boards"))
    home_nav = (
        '<nav class="issue-nav" aria-label="站内导航">'
        '<a class="issue-btn" href="index.html"><span class="issue-dir">← 返回首页</span><span class="issue-date">FDE 日报</span></a>'
        + (f'<a class="issue-btn" href="reports/{latest_date}.html"><span class="issue-dir">最新一期日报</span>'
           f'<span class="issue-date">{latest_date}</span></a>' if latest_date else "")
        + '<a class="issue-mini" href="weekly.html">▦ 周报</a>'
        + '<a class="issue-mini" href="monthly.html">▦ 月报</a>'
        + '<a class="issue-mini issue-lb" href="apps.html">▣ AI应用百强排行榜</a>'
        + '<a class="issue-mini" href="https://aihot.news/leaderboard" target="_blank" rel="noopener">AI HOT 原榜 ↗</a>'
        "</nav>"
    )
    header_top = (
        '<header class="hero"><div class="brand-row"><span class="brand-name">FDE 日报</span>'
        '<span class="brand-tag">模型排行榜</span></div><h1>大模型排行榜</h1>'
    )
    if not ok:
        inner = (
            header_top + '<div class="lb-fresh">暂无排行榜数据</div></header>' + home_nav
            + '<div class="empty-state"><h2>排行榜数据尚未抓取</h2><p>运行 <code>python3 fetch_leaderboard.py</code> 后重新构建即可显示。'
            '也可直接查看 <a href="https://aihot.news/leaderboard" target="_blank" rel="noopener">AI HOT 排行榜 ↗</a>。</p></div>'
            + _lb_footer(None)
        )
        payload = {"boards": []}
    else:
        base_day, base = _lb_baseline(data)
        base_maps = {}
        if base:
            for b in base.get("boards", []):
                mp = {}
                for e in (b.get("entries") or []) + (b.get("filterEntries") or []):
                    slug = (e.get("model") or {}).get("slug")
                    if slug and slug not in mp:
                        mp[slug] = e.get("rank")
                base_maps[b.get("key")] = mp
        boards = []
        for b in data["boards"]:
            mp = base_maps.get(b.get("key"))

            def enrich(e, mp=mp):
                e = dict(e)
                slug = (e.get("model") or {}).get("slug")
                if mp is not None:
                    if slug in mp and isinstance(mp[slug], int) and isinstance(e.get("rank"), int):
                        e["delta"] = mp[slug] - e["rank"]
                    elif slug not in mp:
                        e["isNew"] = True
                return e

            nb = {k: b.get(k) for k in ("key", "name", "description", "howToRead", "sourceCount",
                                        "operatorCount", "modelCount", "url", "stale", "fetchedAt")}
            nb["entries"] = [enrich(e) for e in b.get("entries") or []]
            nb["filterEntries"] = [enrich(e) for e in b.get("filterEntries") or []]
            boards.append(nb)
        run = data.get("run") or {}
        payload = {"boards": boards, "fx": run.get("fx"), "baseline": base_day}

        fetched = _lb_fmt_time(data.get("fetchedAt"))
        fresh = [f'<span>数据更新于 <b>{fetched}</b>（Asia/Shanghai）</span>']
        if run.get("generatedAtLocal"):
            fresh.append(f'<span class="meta-sep">·</span><span>AI HOT 本轮计算 <b>{_lb_fmt_time(run["generatedAtLocal"])}</b></span>')
        if run.get("methodologyVersion"):
            fresh.append(f'<span class="meta-sep">·</span><span>方法版本 {html_lib.escape(run["methodologyVersion"])}</span>')
        last_try, last_ok = status.get("lastAttemptAt"), status.get("ok")
        if last_try and last_ok is False and last_try > (data.get("fetchedAt") or ""):
            fresh.append(f'<span class="lb-warn">最近一次抓取（{_lb_fmt_time(last_try)}）失败，以下为上次成功数据</span>')
        elif any(b.get("stale") for b in boards):
            fresh.append('<span class="lb-warn">部分榜单本次抓取失败，沿用上次数据</span>')

        ov = boards[0]
        stats = []
        if ov.get("sourceCount") is not None:
            stats.append(f'<span class="stat"><b>{ov["sourceCount"]}</b>项评测</span>')
        if ov.get("operatorCount") is not None:
            stats.append(f'<span class="stat"><b>{ov["operatorCount"]}</b>家机构</span>')
        if ov.get("modelCount") is not None:
            stats.append(f'<span class="stat"><b>{ov["modelCount"]}</b>个模型参评</span>')
        stats.append(f'<span class="stat"><b>{len(boards)}</b>个榜单</span>')
        base_txt = (f"排名变化对比 {base_day} 快照" if base_day else "排名变化：暂无更早快照，次日起显示 ↑↓")
        stats.append(f'<span class="stat stat-read">{base_txt}</span>')

        tabs = "".join(
            f'<button type="button" class="lb-tab{" active" if i == 0 else ""}" role="tab" aria-selected="{"true" if i == 0 else "false"}" '
            f'data-board="{html_lib.escape(b["key"])}">{html_lib.escape(b["name"] or b["key"])}</button>'
            for i, b in enumerate(boards)
        )
        toolbar = (
            '<div class="lb-toolbar">'
            '<button type="button" class="f-btn active" data-lb-filter="all">全部 Top 30</button>'
            '<button type="button" class="f-btn" data-lb-filter="domestic">国产模型</button>'
            '<button type="button" class="f-btn" data-lb-filter="open">开源模型</button>'
            '<input class="search-input" id="lbSearch" type="search" placeholder="搜索模型名 / 厂商…" autocomplete="off" enterkeyhint="search">'
            '<select class="lb-sort" id="lbSort" aria-label="排序">'
            '<option value="rank:1">按名次</option><option value="score:-1">共识指数 高→低</option>'
            '<option value="released:-1">上线日期 新→旧</option><option value="evidence:-1">评测数 多→少</option>'
            '<option value="input:1">输入价 低→高</option><option value="output:1">输出价 低→高</option>'
            '<option value="cached:1">缓存价 低→高</option>'
            + ('<option value="delta:-1">排名上升最多</option>' if base_day else "")
            + '</select><span class="lb-count" id="lbCount" aria-live="polite">'
            + html_lib.escape(f'显示 {len(boards[0]["entries"])} 个模型（{boards[0].get("name") or ""}榜 Top {len(boards[0]["entries"])}）')
            + '</span></div>'
        )
        table = (
            '<div class="lb-table-wrap"><table class="lb-table"><thead><tr>'
            '<th data-sort="rank" class="sorted">排名<span class="arr">▲</span></th>'
            '<th>模型</th>'
            '<th class="num" data-sort="released">上线日期<span class="arr"></span></th>'
            '<th data-sort="evidence">评测证据<span class="arr"></span></th>'
            '<th class="num" data-sort="cached">缓存价格<span class="arr"></span><span class="th-sub">¥ / 百万 Token</span></th>'
            '<th class="num" data-sort="input">输入价格<span class="arr"></span><span class="th-sub">¥ / 百万 Token</span></th>'
            '<th class="num" data-sort="output">输出价格<span class="arr"></span><span class="th-sub">¥ / 百万 Token</span></th>'
            '<th class="num" data-sort="score">共识指数<span class="arr"></span><span class="th-sub">0—100</span></th>'
            f'</tr></thead><tbody id="lbBody">{_lb_rows_html(boards[0], base_day, run.get("fx"))}</tbody></table></div>'
            '<noscript><p class="empty">当前显示综合榜（默认排序）；切换榜单、筛选和排序需要 JavaScript。也可直接查看 '
            '<a href="https://aihot.news/leaderboard">AI HOT 排行榜</a>。</p></noscript>'
        )
        fx = run.get("fx") or {}
        fx_line = (f'<li>美元报价按 {html_lib.escape(str(fx.get("asOf")))} {html_lib.escape(str(fx.get("sourceName") or ""))}'
                   f'汇率 {html_lib.escape(str(fx.get("rate")))} 折算成人民币；缓存价格指命中缓存后的输入价格。</li>') if fx else ""
        notes = (
            '<div class="lb-notes">'
            '<div class="lb-note"><div class="kicker">如何看这张榜</div><ul>'
            '<li>按多项公开评测的共同证据排名（AI HOT「共识指数」0—100）；<b>指数不是正确率</b>，分差不等于能力差距。</li>'
            '<li>缺测不记零分；不同模型参评覆盖不同，「评测证据」列为该模型参与的评测数。</li>'
            '<li>「证据敏感 / 持续积累 / 较充分」为 AI HOT 给出的证据充分度；悬停可看名次浮动范围。</li>'
            '<li>「国产 / 开源」筛选沿用 AI HOT 原榜名次与分数，每榜最多 30 个。</li>'
            '</ul></div>'
            '<div class="lb-note"><div class="kicker">关于价格</div><ul>'
            '<li>价格不参与排名；API 价格来自厂商官网，按每百万 Token 展示，点击价格可打开官方价格页。</li>'
            + fx_line +
            '<li>悬停价格可看官方原币报价与核对日期；「—」表示 AI HOT 未提供该项价格。</li>'
            '</ul></div></div>'
        )
        inner = (
            header_top + '<div class="lb-fresh">' + "".join(fresh) + '</div></header>'
            + f'<div class="stats-strip">{"".join(stats)}</div>'
            + home_nav
            + f'<div class="lb-tabs" role="tablist" aria-label="榜单切换">{tabs}</div>'
            + f'<div class="lb-desc" id="lbDesc">{_lb_desc_html(boards[0])}</div>'
            + toolbar + table + notes
            + _lb_sources_html(data.get("sources"))
            + _lb_footer(data)
        )
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    return (
        LB_TEMPLATE.replace("__CSS__", CSS + LB_CSS)
        .replace("__INNER__", inner)
        .replace("__DATA__", data_json)
        .replace("__HEAD_JS__", HEAD_JS)
        .replace("__SCRIPTS__", _js_blocks(THEME_JS, PROGRESS_JS, TOTOP_JS, LB_JS))
    ), ok


# ---- 排行榜默认榜服务端直出（与 LB_JS 的 rowHtml / render 输出保持一致；JS 正常时会再渲染一遍） ----
def _js_num(v):
    """近似 JS String(number)。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if f == int(f) and abs(f) < 1e15:
        return str(int(f))
    return repr(f)


def _lb_fmt_cny(v):
    if v is None or not isinstance(v, (int, float)) or v != v:
        return "—"
    if v >= 0.1:
        s = _js_num(round(v * 100 + 1e-9) / 100)
    else:
        s = _js_num(float(f"{float(v):.3g}"))
    return "¥" + s


def _lb_price_title(p, which, fx):
    if not p:
        return ""
    cur = p.get("currency")
    sym = "$" if cur == "USD" else ("¥" if cur == "CNY" else f"{cur} ")
    raw = p.get(which)
    t = []
    if raw is not None:
        t.append(f"官方报价 {sym}{_js_num(raw)} / 百万 Token")
    if cur and cur != "CNY" and fx:
        t.append(f"按 {fx.get('asOf')} {fx.get('sourceName') or ''} 汇率 {_js_num(fx.get('rate'))} 折算")
    if p.get("verifiedOn"):
        t.append(f"核对于 {p['verifiedOn']}")
    if p.get("note"):
        t.append(str(p["note"]))
    return " · ".join(t)


def _lb_delta_html(e, base_day):
    if not base_day:
        return ""
    esc = html_lib.escape
    if e.get("isNew"):
        return f'<span class="dl dl-new" title="相对 {esc(base_day)} 快照新进本榜">NEW</span>'
    d = e.get("delta")
    if d is None:
        return ""
    if d > 0:
        return f'<span class="dl dl-up" title="相对 {esc(base_day)} 上升 {d} 名">↑{d}</span>'
    if d < 0:
        return f'<span class="dl dl-down" title="相对 {esc(base_day)} 下降 {-d} 名">↓{-d}</span>'
    return f'<span class="dl dl-same" title="与 {esc(base_day)} 持平">–</span>'


def _lb_rows_html(board, base_day, fx=None):
    esc = lambda x: html_lib.escape("" if x is None else str(x), quote=True)  # noqa: E731
    entries = sorted(board.get("entries") or [], key=lambda e: (e.get("rank") if isinstance(e.get("rank"), int) else 9999))
    if not entries:
        return '<tr><td colspan="8" class="lb-empty">没有匹配的模型</td></tr>'
    out = []
    for e in entries:
        m, p, a, st = e.get("model") or {}, e.get("price") or {}, e.get("access") or {}, e.get("stability") or {}
        badges = ""
        if a.get("weightsUrl"):
            badges += f'<a class="m-badge" href="{esc(a["weightsUrl"])}" target="_blank" rel="noopener">开源权重 ↗</a>'
        if a.get("domestic"):
            badges += '<span class="m-badge">国产</span>'
        cf_title = ""
        if st.get("from") is not None and st.get("to") is not None:
            rng = f'第 {st["from"]} 名' if st["from"] == st["to"] else f'{st["from"]}—{st["to"]} 名'
            extra = f'，{st["unavailable"]} 个情景证据不足' if st.get("unavailable") else ""
            cf_title = f'名次浮动范围：{rng}（{st.get("scenarios") or "?"} 个对照情景{extra}；不是置信区间）'

        def pr(cls, lab, key, raw):
            v = _lb_fmt_cny(p.get(key))
            t = _lb_price_title(p, raw, fx)
            if p.get("officialUrl") and p.get(key) is not None:
                inner = f'<a href="{esc(p["officialUrl"])}" target="_blank" rel="noopener" title="{esc(t)}">{v}</a>'
            else:
                inner = f'<span title="{esc(t)}">{v}</span>'
            return f'<td class="num price {cls}" data-label="{lab}">{inner}</td>'

        score = e.get("score")
        score_s = "—" if score is None else f"{float(score):.1f}"
        w = 0 if score is None else max(0, min(100, float(score)))
        rank = e.get("rank")
        rank_s = (f"{rank:02d}" if isinstance(rank, int) and rank >= 0 else esc(rank))
        sc = e.get("sourceCount")
        out.append(
            f'<tr class="{"top3" if isinstance(rank, int) and rank <= 3 else ""}">'
            f'<td class="c-rank"><span class="rk">{rank_s}</span>{_lb_delta_html(e, base_day)}</td>'
            f'<td class="c-model"><a class="m-name" href="{esc(e.get("detailUrl"))}" target="_blank" rel="noopener" title="在 AI HOT 查看详情">{esc(m.get("name"))}</a>'
            f'<div class="m-sub"><span>{esc(m.get("provider") or "")}</span>{badges}</div></td>'
            f'<td class="num c-date" data-label="上线日期">{esc(m.get("releasedAt") or "—")}</td>'
            f'<td class="c-ev" data-label="评测证据"><span class="ev"><b>{"—" if sc is None else esc(sc)}</b> 项评测</span>'
            f'<span class="cf cf-{esc(e.get("confidence"))}" title="{esc(cf_title)}"><i></i>{esc(e.get("confidenceLabel") or "")}</span></td>'
            + pr("c-cached", "缓存价格 /百万", "cachedCny", "cached")
            + pr("c-in", "输入价格 /百万", "inputCny", "input")
            + pr("c-out", "输出价格 /百万", "outputCny", "output")
            + f'<td class="num c-score"><div class="sc"><b>{score_s}</b><span class="bar"><i style="width:{_js_num(w)}%"></i></span></div></td>'
            "</tr>"
        )
    return "".join(out)


def _lb_desc_html(b):
    esc = lambda x: html_lib.escape("" if x is None else str(x), quote=True)  # noqa: E731
    meta = []
    if b.get("sourceCount") is not None:
        meta.append(f'<span class="chip">{esc(b["sourceCount"])} 项评测</span>')
    if b.get("operatorCount") is not None:
        meta.append(f'<span class="chip">{esc(b["operatorCount"])} 家机构</span>')
    if b.get("modelCount") is not None:
        meta.append(f'<span class="chip">{esc(b["modelCount"])} 个模型参评</span>')
    if b.get("stale"):
        meta.append(f'<span class="lb-warn">本榜本次抓取失败，沿用 {esc((b.get("fetchedAt") or "")[:16].replace("T", " "))} 的数据</span>')
    return (
        f'<p>{esc(b.get("description") or "")}</p>'
        + (f'<p class="lb-howto">{esc(b["howToRead"])}</p>' if b.get("howToRead") else "")
        + f'<div class="lb-meta">{"".join(meta)}<a class="chip" href="{esc(b.get("url"))}" target="_blank" rel="noopener">AI HOT 原榜 ↗</a></div>'
    )


def _lb_sources_html(sources):
    if not sources or not sources.get("groups"):
        return ""
    cards = []
    for g in sources["groups"]:
        ranked = [s for s in g.get("sources") or [] if s.get("status") == "ranked"]
        others = len(g.get("sources") or []) - len(ranked)
        rows = "".join(
            f'<div class="lb-src"><span>{html_lib.escape(s.get("name") or "")}<br>'
            f'<span class="op">{html_lib.escape(s.get("operator") or "")}</span></span>'
            + (f'<b title="证据预算">{s["budget"] * 100:.3g}%</b>' if isinstance(s.get("budget"), (int, float)) else "")
            + "</div>"
            for s in ranked
        )
        if not rows:
            rows = '<div class="lb-src-more">本轮暂无参与排名的评测</div>'
        more = f'<div class="lb-src-more">另有 {others} 项观察中 / 交叉参考，不计入排名</div>' if others > 0 else ""
        cards.append(
            f'<div class="lb-src-group"><h3>{html_lib.escape(g.get("name") or "")}</h3>'
            f'<div class="blurb">{html_lib.escape(g.get("blurb") or "")}</div>{rows}{more}</div>'
        )
    head = (f'本轮参与排名 {sources.get("rankedCount")} 项 · 已审查 {sources.get("totalCount")} 项来源与专项'
            if sources.get("rankedCount") is not None else "")
    return (
        '<section class="lb-section" id="lb-sources"><div class="kicker">评测来源</div>'
        f'<p class="brief-text">{html_lib.escape(head)}（百分比为 AI HOT 设定的证据预算 / 票权份额）'
        f' · <a href="{html_lib.escape(sources.get("url") or "https://aihot.news/leaderboard/sources")}" target="_blank" rel="noopener">完整来源说明 ↗</a>'
        ' · <a href="https://aihot.news/leaderboard/rules" target="_blank" rel="noopener">排名怎么算 ↗</a></p>'
        f'<div class="lb-src-groups">{"".join(cards)}</div></section>'
    )


def _lb_footer(data):
    ops = []
    if data and data.get("sources"):
        for g in data["sources"].get("groups") or []:
            for s in g.get("sources") or []:
                op = s.get("operator")
                if s.get("status") == "ranked" and op and op not in ops:
                    ops.append(op)
    op_html = "、".join(
        (f'<a href="{LB_OPERATOR_LINKS[o]}" target="_blank" rel="noopener">{html_lib.escape(o)}</a>'
         if o in LB_OPERATOR_LINKS else html_lib.escape(o))
        for o in ops
    )
    return (
        '<footer class="foot">数据来源：<a href="https://aihot.news/leaderboard" target="_blank" rel="noopener">AI HOT 排行榜</a>'
        '（aihot.news/leaderboard，汇总多家公开评测）'
        + (f'<br>原始评测来源：{op_html}' if op_html else "")
        + '<br>本页每日随日报自动抓取，只展示实际抓到的数据；排名、指数与价格以 AI HOT 及各评测机构、厂商官网为准。'
        '<br><a href="index.html">← 返回 FDE 日报首页</a> · 作者 <a href="https://github.com/giscafer" target="_blank" rel="noopener">@giscafer</a>'
        " · 产品名 FDE 日报</footer>"
    )



# ===================== AI 应用百强（数据：data/a16z-apps.json，由 fetch_a16z_apps.py 抓取） =====================
# build 阶段只读本地 JSON，绝不联网；无数据时输出空状态页，不影响早报。
APPS_DATA = os.path.join(ROOT, "data", "a16z-apps.json")

APPS_CSS = r"""
.apps-page .c-home{white-space:nowrap;text-align:right;font-size:13px;}
.apps-page .c-home a{color:var(--accent)!important;font-weight:600;}
@media(max-width:760px){
  .apps-page .lb-table tr{grid-template-columns:46px 1fr auto;}
  .apps-page .lb-table td.c-rank{grid-column:1;grid-row:1;}
  .apps-page .lb-table td.c-model{grid-column:2;grid-row:1;}
  .apps-page .lb-table td.c-home{grid-column:3;grid-row:1;font-size:12.5px;}
  .apps-page .lb-table td.c-score{display:none;}
}
"""

APPS_JS = r"""
(function(){
  var el=document.getElementById('appsData'); if(!el) return;
  var D; try{ D=JSON.parse(el.textContent); }catch(e){ return; }
  var boards=D.boards||[]; if(!boards.length) return;
  boards.sort(function(a,b){ return (a.order||0)-(b.order||0); });
  var state={board:boards[0].key, q:''};
  var h=(location.hash||'').slice(1);
  var i;
  for(i=0;i<boards.length;i++){ if(boards[i].key===h) state.board=h; }
  function $(id){ return document.getElementById(id); }
  function esc(s){ return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];}); }
  function cur(){ var i; for(i=0;i<boards.length;i++){ if(boards[i].key===state.board) return boards[i]; } return boards[0]; }
  function rows(){
    var b=cur(), list=(b.entries||[]).slice();
    var q=state.q.replace(/^\s+|\s+$/g,'').toLowerCase();
    if(!q) return list;
    var out=[], i, e, blob;
    for(i=0;i<list.length;i++){
      e=list[i];
      blob=((e.name||'')+' '+(e.company||'')+' '+(e.chartName||'')+' '+(e.homepageLabel||'')+' '+(e.category||'')+' '+(e.homepage||'')).toLowerCase();
      if(blob.indexOf(q)>=0) out.push(e);
    }
    return out;
  }
  function rowHtml(e){
    var name=e.homepage
      ? '<a class="m-name" href="'+esc(e.homepage)+'" target="_blank" rel="noopener">'+esc(e.name)+'</a>'
      : '<span class="m-name">'+esc(e.name)+'</span>';
    var sub='';
    if(e.company) sub+='<span class="m-badge">'+esc(e.company)+'</span>';
    if(e.chartName && e.chartName!==e.name) sub+='<span>图上写法 '+esc(e.chartName)+'</span>';
    var home=e.homepage
      ? '<a href="'+esc(e.homepage)+'" target="_blank" rel="noopener">官网 ↗</a>'
      : '<span style="color:var(--muted)">官网未列出</span>';
    return '<tr class="'+(e.rank<=3?'top3':'')+'">'
      +'<td class="c-rank" data-label="排名"><span class="rk">'+(e.rank<10?'0':'')+e.rank+'</span></td>'
      +'<td class="c-model" data-label="应用">'+name+(sub?'<div class="m-sub">'+sub+'</div>':'')+'</td>'
      +'<td class="c-home" data-label="官网">'+home+'</td>'
      +'</tr>';
  }
  function render(){
    var b=cur(), i, html='';
    var tabs=$('appsTabs');
    if(tabs){
      for(i=0;i<boards.length;i++){
        var x=boards[i];
        html+='<button type="button" class="lb-tab'+(x.key===state.board?' active':'')+'" data-board="'+esc(x.key)+'">'+esc(x.name)+' '+((x.entries||[]).length)+'</button>';
      }
      tabs.innerHTML=html;
    }
    var desc=$('appsDesc');
    if(desc){
      var m=b.metric||{};
      var period=m.period?(' · '+m.period):'';
      desc.innerHTML='<p>'+esc(b.note||'')+'</p>'
        +'<p class="lb-howto">指标：'+esc(m.label||'名次')+'（'+esc(m.provider||'')+esc(period)+'）。'+esc(m.note||'')+'</p>';
    }
    var list=rows();
    var tb=$('appsBody');
    if(tb){
      if(!list.length) tb.innerHTML='<tr><td class="lb-empty" colspan="3">没有匹配的应用</td></tr>';
      else {
        html='';
        for(i=0;i<list.length;i++) html+=rowHtml(list[i]);
        tb.innerHTML=html;
      }
    }
    var c=$('appsCount');
    if(c) c.textContent='显示 '+list.length+' / '+((b.entries||[]).length);
  }
  document.addEventListener('click', function(ev){
    var t=ev.target; if(!t||!t.closest) return;
    var tab=t.closest('.lb-tab');
    if(!tab) return;
    state.board=tab.getAttribute('data-board');
    try{ history.replaceState(null,'','#'+state.board); }catch(e2){}
    render();
  });
  var q=$('appsSearch');
  if(q){
    q.addEventListener('input', function(){ state.q=q.value; render(); });
    q.addEventListener('keydown', function(e){
      if(e.key==='Escape' || e.keyCode===27){ q.value=''; state.q=''; render(); }
    });
  }
  window.addEventListener('hashchange', function(){
    var hh=(location.hash||'').slice(1), i;
    for(i=0;i<boards.length;i++){ if(boards[i].key===hh){ state.board=hh; render(); return; } }
  });
  render();
})();
"""




def _apps_boards_sorted(data):
    return sorted(data.get("boards") or [], key=lambda b: b.get("order") or 0)


def _apps_static_tabs(data):
    parts = []
    for i, b in enumerate(_apps_boards_sorted(data)):
        key = html_lib.escape(b.get("key") or "")
        name = html_lib.escape(b.get("name") or "")
        n = len(b.get("entries") or [])
        cls = "lb-tab active" if i == 0 else "lb-tab"
        parts.append(f'<button type="button" class="{cls}" data-board="{key}">{name} {n}</button>')
    return "".join(parts)


def _apps_static_desc(data):
    boards = _apps_boards_sorted(data)
    if not boards:
        return ""
    b = boards[0]
    m = b.get("metric") or {}
    period = f" · {m.get('period')}" if m.get("period") else ""
    return (
        f'<p>{html_lib.escape(b.get("note") or "")}</p>'
        f'<p class="lb-howto">指标：{html_lib.escape(m.get("label") or "")}'
        f'（{html_lib.escape(m.get("provider") or "")}{html_lib.escape(period)}）。'
        f'{html_lib.escape(m.get("note") or "")}</p>'
    )


def _apps_static_count(data):
    boards = _apps_boards_sorted(data)
    n = len((boards[0].get("entries") or [])) if boards else 0
    return f"显示 {n} / {n}"


def _apps_static_rows(data):
    """无脚本时仍能看到网页榜。JS 加载后会按当前榜重绘。"""
    boards = sorted(data.get("boards") or [], key=lambda b: b.get("order") or 0)
    if not boards:
        return ""
    rows = []
    for e in boards[0].get("entries") or []:
        rank = e.get("rank") or 0
        name = html_lib.escape(e.get("name") or "")
        href = e.get("homepage") or ""
        if href:
            name_html = f'<a class="m-name" href="{html_lib.escape(href)}" target="_blank" rel="noopener">{name}</a>'
            home = f'<a href="{html_lib.escape(href)}" target="_blank" rel="noopener">官网 ↗</a>'
        else:
            name_html = f'<span class="m-name">{name}</span>'
            home = '<span style="color:var(--muted)">官网未列出</span>'
        sub = ""
        if e.get("company"):
            sub += f'<span class="m-badge">{html_lib.escape(e["company"])}</span>'
        if e.get("chartName") and e.get("chartName") != e.get("name"):
            sub += f'<span>图上写法 {html_lib.escape(e["chartName"])}</span>'
        sub_html = f'<div class="m-sub">{sub}</div>' if sub else ""
        rk = f"{rank:02d}" if isinstance(rank, int) and rank < 10 else str(rank)
        cls = "top3" if isinstance(rank, int) and rank <= 3 else ""
        rows.append(
            f'<tr class="{cls}"><td class="c-rank" data-label="排名"><span class="rk">{rk}</span></td>'
            f'<td class="c-model" data-label="应用">{name_html}{sub_html}</td>'
            f'<td class="c-home" data-label="官网">{home}</td></tr>'
        )
    return "".join(rows)


def _apps_pub_label(iso):
    """文章 publishedAt（常带 Z 或偏移）转到北京时间再展示。"""
    if not iso:
        return ""
    try:
        t = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=datetime.timezone.utc)
        local = t.astimezone(datetime.timezone(datetime.timedelta(hours=8)))
        return local.strftime("%Y-%m-%d %H:%M") + "（北京时间）"
    except Exception:  # noqa: BLE001
        return iso[:16].replace("T", " ")


def render_apps_html(latest_date=None):
    data = _lb_read(APPS_DATA)
    ok = bool(data and data.get("boards"))
    edition = (data or {}).get("edition") or {}
    src_url = edition.get("url") or "https://a16z.com/100-gen-ai-apps-7/"
    title = edition.get("title") or "Top 100 Gen AI Consumer Apps"
    home_nav = (
        '<nav class="issue-nav" aria-label="站内导航">'
        '<a class="issue-btn" href="index.html"><span class="issue-dir">← 返回首页</span><span class="issue-date">FDE 日报</span></a>'
        + (f'<a class="issue-btn" href="reports/{latest_date}.html"><span class="issue-dir">最新一期日报</span>'
           f'<span class="issue-date">{latest_date}</span></a>' if latest_date else "")
        + '<a class="issue-mini" href="weekly.html">▦ 周报</a>'
        + '<a class="issue-mini" href="monthly.html">▦ 月报</a>'
        + '<a class="issue-mini issue-lb" href="leaderboard.html">▤ 模型排行榜</a>'
        + f'<a class="issue-mini" href="{html_lib.escape(src_url)}" target="_blank" rel="noopener">a16z 原文 ↗</a>'
        "</nav>"
    )
    header_top = (
        '<header class="hero"><div class="brand-row"><span class="brand-name">FDE 日报</span>'
        '<span class="brand-tag">AI应用百强排行榜</span></div><h1>AI应用百强排行榜</h1>'
    )
    if not ok:
        inner = (
            header_top + '<div class="lb-fresh">暂无榜单数据</div></header>' + home_nav
            + '<div class="empty-state"><h2>榜单尚未抓取</h2><p>运行 <code>python3 fetch_a16z_apps.py</code> 后重新构建即可显示。'
            f'也可直接查看 <a href="{html_lib.escape(src_url)}" target="_blank" rel="noopener">a16z 原文 ↗</a>。</p></div>'
            + '<footer class="foot">数据来源：<a href="https://a16z.com/100-gen-ai-apps-7/" target="_blank" rel="noopener">a16z Top 100 Gen AI Consumer Apps</a>'
            '<br><a href="index.html">← 返回 FDE 日报首页</a></footer>'
        )
        payload = {"boards": []}
    else:
        fetched = _lb_fmt_time(data.get("fetchedAt"))
        published = _apps_pub_label(edition.get("publishedAt"))
        ed_no = edition.get("number")
        ed_bit = f"第 {ed_no} 期" if ed_no else ""
        fresh = (
            f'<div class="lb-fresh"><span>榜单 {html_lib.escape(ed_bit)} · {html_lib.escape(title)}</span>'
            f'<span class="meta-sep"> · </span><span>原文发布 <b>{html_lib.escape(published or "—")}</b></span>'
            f'<span class="meta-sep"> · </span><span>本站抓取 <b>{html_lib.escape(fetched)}</b></span></div>'
        )
        author = edition.get("author") or ""
        inner = (
            header_top + fresh + "</header>" + home_nav
            + '<div class="lb-tabs" id="appsTabs">' + _apps_static_tabs(data) + '</div>'
            + '<div class="lb-desc" id="appsDesc">' + _apps_static_desc(data) + '</div>'
            + '<div class="lb-toolbar">'
            + '<input class="search-input" id="appsSearch" type="search" placeholder="搜索应用、公司或官网…" autocomplete="off" enterkeyhint="search">'
            + '<span class="lb-count" id="appsCount">' + _apps_static_count(data) + '</span></div>'
            + '<div class="lb-table-wrap"><table class="lb-table"><thead><tr>'
            + '<th class="c-rank">排名</th><th>应用</th><th class="c-home" id="appsCaption">官网</th>'
            + '</tr></thead><tbody id="appsBody">' + _apps_static_rows(data) + '</tbody></table></div>'
            + '<noscript><p class="view-msg">当前环境未启用 JavaScript，上面是网页榜的静态名次；筛选与切换榜单需要脚本。</p></noscript>'
            + '<section class="lb-notes"><div class="lb-note"><div class="kicker">怎么读</div><ul>'
            + "<li>三张榜各 50 名：网页按月独立访问，移动按月活跃，消费支出按观察到的美国消费者卡消费。</li>"
            + "<li>官方把名次画在图片里，没有公布具体访问量或金额。本页不补、不估算这些数字。</li>"
            + "<li>公司一栏只在榜单图直接印了公司字标时才有（目前是支出榜的 OpenAI、Anthropic）。其余不推测母公司。</li>"
            + "<li>官网来自原文文末 Links 目录；对不上的留空（例如网页榜 Magnific）。</li>"
            + "</ul></div><div class=\"lb-note\"><div class=\"kicker\">更新</div><ul>"
            + "<li>a16z 大约数月出一版。本站每周检查一次，距上次成功抓取不足 7 天则跳过。</li>"
            + "<li>支出榜脚注写明 Gemini 未入榜：其收入无法从 Google 整体消费收入里拆开。</li>"
            + (f"<li>撰稿：{html_lib.escape(author)} · Andreessen Horowitz。</li>" if author else "")
            + "</ul></div></section>"
        )
        # 页面脚本只需要榜单与条目，不把整份抓取元数据再嵌一遍
        payload = {
            "boards": [
                {
                    "key": b.get("key"),
                    "name": b.get("name"),
                    "order": b.get("order"),
                    "note": b.get("note"),
                    "metric": b.get("metric"),
                    "entries": [
                        {
                            "rank": e.get("rank"),
                            "name": e.get("name"),
                            "chartName": e.get("chartName"),
                            "company": e.get("company"),
                            "category": e.get("category"),
                            "homepage": e.get("homepage"),
                            "homepageLabel": e.get("homepageLabel"),
                        }
                        for e in (b.get("entries") or [])
                    ],
                }
                for b in data.get("boards") or []
            ]
        }
    footer = (
        '<footer class="foot">数据来自 <a href="' + html_lib.escape(src_url) + '" target="_blank" rel="noopener">a16z '
        + html_lib.escape(title) + "</a>"
        "（Andreessen Horowitz）。名次以原文图表为准；流量与金额原文未公布，本页不补。"
        '<br><a href="index.html">← 返回 FDE 日报首页</a>'
        ' · <a href="leaderboard.html">模型排行榜</a>'
        " · 产品名 FDE 日报</footer>"
    )
    if ok:
        inner = inner + footer
    blob = json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")
    page = (
        LB_TEMPLATE.replace("模型排行榜 · FDE 日报", "AI应用百强排行榜 · FDE 日报")
        .replace(
            "大模型排行榜（数据来自 AI HOT 排行榜，每日随 FDE 日报更新）",
            "a16z Top 100 Gen AI Consumer Apps，每周核对一次",
        )
        .replace('class="lb-page"', 'class="lb-page apps-page"')
        .replace("__CSS__", CSS + LB_CSS + APPS_CSS)
        .replace("__HEAD_JS__", HEAD_JS)
        .replace("__INNER__", inner)
        .replace('id="lbData"', 'id="appsData"').replace("__DATA__", blob)
        .replace("__SCRIPTS__", _js_blocks(THEME_JS, PROGRESS_JS, TOTOP_JS, APPS_JS))
    )
    return page, ok



# ===================== 保留规则（每日早报 1 个月 / 月度汇总 6 个月） =====================
PUBLISHED_DAILY_DATES = None  # 本次构建实际发布的日报日期集合；None 表示未设置（全部可链接）


def _today_shanghai():
    return datetime.datetime.now(ZoneInfo("Asia/Shanghai")).date()


def _subtract_months(d, months):
    """日历月回退；目标月没有对应日时取该月最后一天（如 03-31 → 02-28/29）。"""
    y, m = d.year, d.month - months
    while m <= 0:
        m += 12
        y -= 1
    last = calendar.monthrange(y, m)[1]
    return datetime.date(y, m, min(d.day, last))


def retention_cutoffs(today=None):
    """返回 (日报最早保留日期 'YYYY-MM-DD', 月报最早保留月份 'YYYY-MM')。"""
    today = today or _today_shanghai()
    daily_cut = _subtract_months(today, DAILY_RETENTION_MONTHS).isoformat()
    monthly_cut = _subtract_months(today, MONTHLY_RETENTION_MONTHS).strftime("%Y-%m")
    return daily_cut, monthly_cut


def _move_to_archive(src, dest_dir):
    """移动源文件到归档目录，不删除内容：目标已存在且内容相同则源文件改名为 .dup-<时间> 一并归档；
    目标已存在但内容不同则归档为带时间戳的副本。返回归档后的路径。"""
    os.makedirs(dest_dir, exist_ok=True)
    name = os.path.basename(src)
    dest = os.path.join(dest_dir, name)
    if os.path.exists(dest):
        with open(src, "rb") as a, open(dest, "rb") as b:
            same = a.read() == b.read()
        stem, ext = os.path.splitext(name)
        stamp = datetime.datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d%H%M%S")
        tag = "dup" if same else "conflict"
        dest = os.path.join(dest_dir, f"{stem}.{tag}-{stamp}{ext}")
    shutil.move(src, dest)
    return dest


def apply_retention(today=None):
    """按滚动窗口把超出保留期的日报 / 月报源文件移入 archive/（不删除），周报不动。"""
    daily_cut, monthly_cut = retention_cutoffs(today)
    moved_daily, moved_monthly = [], []
    for f in sorted(glob.glob(os.path.join(REPORTS_DIR, "*.md"))):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.md", os.path.basename(f))
        if m and m.group(1) < daily_cut:
            moved_daily.append((m.group(1), _move_to_archive(f, ARCHIVE_DAILY_DIR)))
    for f in sorted(glob.glob(os.path.join(MONTHLY_DIR, "*.md"))):
        m = re.fullmatch(r"(\d{4}-\d{2})\.md", os.path.basename(f))
        if m and m.group(1) < monthly_cut:
            moved_monthly.append((m.group(1), _move_to_archive(f, ARCHIVE_MONTHLY_DIR)))
    print(f"[retention] 日报保留 >= {daily_cut}；月报保留 >= {monthly_cut}（Asia/Shanghai 滚动窗口）")
    if moved_daily:
        ds = [d for d, _ in moved_daily]
        print(f"[retention] 已移入 archive/daily/ 的日报 {len(ds)} 期：{ds[0]} … {ds[-1]}")
    if moved_monthly:
        print(f"[retention] 已移入 archive/monthly/ 的月报：{', '.join(k for k, _ in moved_monthly)}")
    return daily_cut, monthly_cut


def _daily_link_available(d):
    return PUBLISHED_DAILY_DATES is None or d in PUBLISHED_DAILY_DATES


# ===================== 周报 / 月报 =====================
def _week_sort_key(key):
    m = WEEK_KEY_RE.fullmatch(key)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _month_sort_key(key):
    m = MONTH_KEY_RE.fullmatch(key)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def week_period_label(key):
    m = WEEK_KEY_RE.fullmatch(key)
    if not m:
        return key
    year, week = int(m.group(1)), int(m.group(2))
    start = datetime.date.fromisocalendar(year, week, 1)
    end = start + datetime.timedelta(days=6)
    return f"{year} 年第 {week} 周 · {start.month:02d}.{start.day:02d} — {end.month:02d}.{end.day:02d}"


def month_period_label(key):
    m = MONTH_KEY_RE.fullmatch(key)
    if not m:
        return key
    year, month = int(m.group(1)), int(m.group(2))
    return f"{year} 年 {month} 月"


def load_digests(kind):
    """Load weekly or monthly markdown reports; return list sorted ascending by key."""
    folder = WEEKLY_DIR if kind == "weekly" else MONTHLY_DIR
    key_re = WEEK_KEY_RE if kind == "weekly" else MONTH_KEY_RE
    out = []
    if not os.path.isdir(folder):
        return out
    for f in glob.glob(os.path.join(folder, "*.md")):
        key = os.path.splitext(os.path.basename(f))[0]
        if not key_re.fullmatch(key):
            continue
        with open(f, encoding="utf-8") as fh:
            md = fh.read()
        if not md.strip():
            continue
        rep = parse_report(md)
        rep["key"] = key
        rep["kind"] = kind
        rep["date"] = key
        rep["period"] = week_period_label(key) if kind == "weekly" else month_period_label(key)
        out.append(rep)
    keyfn = _week_sort_key if kind == "weekly" else _month_sort_key
    out.sort(key=lambda r: keyfn(r["key"]))
    return out


def render_digest_nav(kind, key, prev_key, next_key, where="top", depth=1):
    prefix = "../" * depth
    label_kind = "周报" if kind == "weekly" else "月报"
    idx = f"{prefix}{'weekly' if kind == 'weekly' else 'monthly'}.html"
    other_href = f"{prefix}{'monthly' if kind == 'weekly' else 'weekly'}.html"
    other_lab = "月报" if kind == "weekly" else "周报"
    parts = [f'<nav class="issue-nav issue-nav-{where}" aria-label="期数切换">']
    if prev_key:
        parts.append(
            f'<a class="issue-btn" data-nav="prev" href="{html_lib.escape(prev_key)}.html" '
            f'title="上一期 {html_lib.escape(prev_key)}（← 键）"><span class="issue-dir">← 上一期</span>'
            f'<span class="issue-date">{html_lib.escape(prev_key)}</span></a>'
        )
    else:
        parts.append(
            '<span class="issue-btn disabled"><span class="issue-dir">← 上一期</span>'
            '<span class="issue-date">已是最早</span></span>'
        )
    if where == "top":
        parts.append(f'<a class="issue-mini" href="{prefix}index.html">返回首页</a>')
        parts.append(f'<a class="issue-mini" href="{idx}">全部{label_kind}</a>')
        parts.append(f'<a class="issue-mini" href="{other_href}">▦ {other_lab}</a>')
        parts.append(f'<a class="issue-mini issue-lb" href="{prefix}leaderboard.html">▤ 模型排行榜</a>')
        parts.append(f'<a class="issue-mini issue-lb" href="{prefix}apps.html">▣ AI应用百强排行榜</a>')
        parts.append(
            f'<button type="button" class="issue-mini copy-btn" data-copy-path="{kind}/{html_lib.escape(key)}.html" '
            f'data-copy-anchor="" title="复制本期链接">🔗 复制本期链接</button>'
        )
    if next_key:
        parts.append(
            f'<a class="issue-btn issue-next" data-nav="next" href="{html_lib.escape(next_key)}.html" '
            f'title="下一期 {html_lib.escape(next_key)}（→ 键）"><span class="issue-dir">下一期 →</span>'
            f'<span class="issue-date">{html_lib.escape(next_key)}</span></a>'
        )
    else:
        parts.append(
            '<span class="issue-btn issue-next disabled"><span class="issue-dir">下一期 →</span>'
            '<span class="issue-date">已是最新</span></span>'
        )
    parts.append("</nav>")
    return "".join(parts)


def render_digest_inner(report, prev_key=None, next_key=None):
    kind = report["kind"]
    key = report["key"]
    brand = "FDE 周报" if kind == "weekly" else "FDE 月报"
    tag = "一周综述" if kind == "weekly" else "月度汇总"
    footer_word = "周报" if kind == "weekly" else "月报"
    copy_path = f"{kind}/{key}.html"
    daily_prefix = "../"
    period = report.get("period") or key

    sections_html = []
    nav = [
        '<nav class="toc" id="secToc" aria-label="章节目录">',
        '<button type="button" class="toc-toggle" id="tocToggle" aria-expanded="false" aria-controls="tocPanel">目录</button>',
        '<div class="toc-panel" id="tocPanel">',
        '<div class="toc-panel-head"><span class="toc-label">章节目录</span>',
        '<button type="button" class="toc-panel-close" id="tocClose" aria-label="收起目录">✕</button></div>',
    ]
    if report.get("preface"):
        nav.append('<a href="#sec-brief" class="toc-link accent-hl">总述 · 状态板</a>')

    n_items, active_secs = 0, 0
    imp = {"high": 0, "mid": 0, "low": 0}
    domains = set()
    for idx, sec in enumerate(report["sections"], 1):
        items = sec.get("items") or []
        lead = sec.get("lead") or []
        table = sec.get("table") or []
        only_empty = (
            len(items) == 1
            and not items[0].get("subs")
            and "无重大" in (items[0].get("head") or "")
        )
        real_items = [] if only_empty else items
        if not real_items and not lead and not table:
            continue
        anchor = f"sec-{idx}"
        cls = section_class(sec["name"])
        block = [f'<section id="{anchor}" class="section {cls}">']
        block.append(f'<h2 class="section-title">{_section_title_html(sec["name"])}</h2>')
        for para in lead:
            block.append(f'<p class="sec-lead">{inline(para)}</p>')
        if table:
            block.append(_render_table_html(table))
        count = 0
        for j, it in enumerate(real_items, 1):
            html_item = render_item(
                it,
                anchor=f"i-{idx}-{j}",
                date=key,
                copy_path=copy_path,
                daily_prefix=daily_prefix,
            )
            block.append(html_item)
            count += 1
            m = re.search(r'data-impact="(high|mid|low)"', html_item)
            if m:
                imp[m.group(1)] += 1
            for u in re.findall(r'class="src-link" href="([^"]+)"', html_item):
                href = html_lib.unescape(u)
                if href.startswith("http"):
                    domains.add(domain_of(href))
        n_items += count
        if count or lead or table:
            active_secs += 1
        cnt_html = f'<span class="toc-count">{count}</span>' if count else ""
        nav.append(f'<a href="#{anchor}" class="toc-link {cls}">{inline(sec["name"])}{cnt_html}</a>')
        block.append("</section>")
        sections_html.append("\n".join(block))
    nav.append("</div></nav>")

    note_html = ""
    if report.get("editor_note"):
        lines = "<br>".join(inline(l) for l in report["editor_note"] if l)
        note_html = (
            f'<details class="editor-note">'
            f'<summary><span class="note-badge">本期编辑说明</span>'
            f'<span class="note-hint">数据窗口 · 来源优先级</span></summary>'
            f'<div class="note-body">{lines}</div></details>'
        )

    preface_html = render_preface(report.get("preface"))
    body_len = _plain_len("".join(sections_html) + preface_html)
    minutes = max(1, -(-body_len // 500))

    stats = [f'<span class="stat"><b>{n_items}</b>条精选</span>']
    if any(imp.values()):
        stats.append(f'<span class="stat"><b>{imp["high"]}</b>条高影响</span>')
    stats.append(f'<span class="stat"><b>{active_secs}</b>个栏目有更新</span>')
    if domains:
        stats.append(f'<span class="stat"><b>{len(domains)}</b>个来源域名</span>')
    stats.append(f'<span class="stat stat-read">约 {minutes} 分钟读完</span>')
    stats_html = f'<div class="stats-strip">{"".join(stats)}</div>'

    filter_html = ""
    if any(imp.values()):
        btns = [f'<button type="button" class="f-btn active" data-impact-filter="all" aria-pressed="true">全部 <b>{n_items}</b></button>']
        for ikey, lab in (("high", "高"), ("mid", "中"), ("low", "低")):
            if imp[ikey]:
                btns.append(
                    f'<button type="button" class="f-btn f-{ikey}" data-impact-filter="{ikey}" aria-pressed="false">'
                    f'<i class="dot"></i>{lab} <b>{imp[ikey]}</b></button>'
                )
        filter_html = (
            '<div class="filter-bar" role="toolbar" aria-label="按影响面筛选">'
            '<span class="filter-label">影响面筛选</span>' + "".join(btns) +
            '<span class="filter-meta" aria-live="polite"></span></div>'
        )

    header = (
        f'<header class="hero">'
        f'<div class="brand-row">'
        f'<span class="brand-name">{brand}</span>'
        f'<span class="brand-tag">{tag}</span></div>'
        f'<h1>{inline(report["title"])}</h1>'
        f'<div class="date-row"><time>{html_lib.escape(period)}</time>'
        f'<span class="meta-sep">·</span>'
        f'<span class="meta-tz">Asia/Shanghai</span></div>'
        f"</header>"
    )
    footer = (
        f'<footer class="foot">本{footer_word}由自动化任务生成，仅供技术追踪参考。<br>'
        '作者 <a href="https://github.com/giscafer" target="_blank" rel="noopener">@giscafer</a>'
        " · 产品名 FDE 日报</footer>"
    )
    return "\n".join(
        [
            header,
            stats_html,
            render_digest_nav(kind, key, prev_key, next_key, "top", 1),
            "\n".join(nav),
            preface_html,
            note_html,
            filter_html,
            "\n".join(sections_html),
            render_digest_nav(kind, key, prev_key, next_key, "bottom", 1),
            footer,
        ]
    )


def render_digest_html(report, prev_key=None, next_key=None):
    return (
        PAGE_TEMPLATE.replace("__TITLE__", html_lib.escape(report["title"]))
        .replace("__CSS__", CSS)
        .replace("__HEAD_JS__", HEAD_JS)
        .replace("__SCRIPTS__", _js_blocks(THEME_JS, PROGRESS_JS, TOTOP_JS, TOC_JS, ENHANCE_JS))
        .replace("__INNER__", render_digest_inner(report, prev_key, next_key))
    )


def render_digest_index(kind, reports, latest_daily=None):
    """Standalone index: weekly.html or monthly.html, latest first."""
    is_week = kind == "weekly"
    brand = "FDE 周报" if is_week else "FDE 月报"
    tag = "一周综述" if is_week else "月度汇总"
    kicker = "按 ISO 周归档，最新在上" if is_week else "按历月归档，最新在上"
    other_href = "monthly.html" if is_week else "weekly.html"
    other_lab = "FDE 月报" if is_week else "FDE 周报"
    folder = "weekly" if is_week else "monthly"
    footer_word = "周报" if is_week else "月报"

    nav = (
        '<nav class="issue-nav" aria-label="站内导航">'
        '<a class="issue-btn" href="index.html"><span class="issue-dir">← 返回首页</span>'
        '<span class="issue-date">FDE 日报</span></a>'
        + (
            f'<a class="issue-btn" href="reports/{html_lib.escape(latest_daily)}.html">'
            f'<span class="issue-dir">最新一期日报</span>'
            f'<span class="issue-date">{html_lib.escape(latest_daily)}</span></a>'
            if latest_daily
            else ""
        )
        + f'<a class="issue-mini" href="{other_href}">▦ {other_lab}</a>'
        + '<a class="issue-mini issue-lb" href="leaderboard.html">▤ 模型排行榜</a>'
        + '<a class="issue-mini issue-lb" href="apps.html">▣ AI应用百强排行榜</a>'
        + "</nav>"
    )
    header = (
        f'<header class="hero"><div class="brand-row"><span class="brand-name">{brand}</span>'
        f'<span class="brand-tag">{tag}</span></div>'
        f"<h1>{brand}</h1>"
        f'<div class="date-row"><span>{kicker}</span>'
        f'<span class="meta-sep">·</span><span class="meta-tz">Asia/Shanghai</span></div>'
        f"</header>"
    )
    desc = (
        '<p class="sec-lead">从各期 FDE 日报精选综述，不是逐日合集；只发布到本站，不推钉钉。'
        "链接均可回溯到窗口内日报或官方来源。</p>"
    )
    if not reports:
        body = (
            f'<div class="empty-state"><h2>暂无{footer_word}</h2>'
            f"<p>等待下一期生成。模板与构建已就绪。</p></div>"
        )
    else:
        cards = ['<div class="digest-index">']
        for r in reversed(reports):
            key = r["key"]
            n = _count_digest_items(r)
            hl = _digest_headline(r)
            ov = _digest_overview(r, 140)
            meta_bits = [r.get("period") or key]
            if n:
                meta_bits.append(f"{n} 条精选")
            if hl:
                meta_bits.append(hl)
            sub = ov or " · ".join(meta_bits)
            cards.append(
                f'<a class="digest-card" href="{folder}/{html_lib.escape(key)}.html">'
                f'<div class="digest-kicker">{html_lib.escape(r.get("period") or key)}</div>'
                f"<b>{inline(r.get('title') or (brand + ' ' + key))}</b>"
                f"<small>{inline(_clip_text(sub, 160))}</small></a>"
            )
        cards.append("</div>")
        body = "".join(cards)
    footer = (
        f'<footer class="foot">本{footer_word}由自动化任务生成，仅供技术追踪参考。<br>'
        '作者 <a href="https://github.com/giscafer" target="_blank" rel="noopener">@giscafer</a>'
        " · 产品名 FDE 日报</footer>"
    )
    inner = header + nav + desc + body + footer
    return (
        PAGE_TEMPLATE.replace("__TITLE__", html_lib.escape(brand + " · FDE 日报"))
        .replace("__CSS__", CSS)
        .replace("__HEAD_JS__", HEAD_JS)
        .replace("__SCRIPTS__", _js_blocks(THEME_JS, PROGRESS_JS, TOTOP_JS, ENHANCE_JS))
        .replace("__INNER__", inner)
    )


def write_digest_pages(kind, reports, latest_daily=None):
    """Write index + issue HTML for weekly or monthly; return (written issue count)."""
    pub_dir = WEEKLY_PUB if kind == "weekly" else MONTHLY_PUB
    index_name = "weekly.html" if kind == "weekly" else "monthly.html"
    os.makedirs(pub_dir, exist_ok=True)
    keep = set()
    for i, rep in enumerate(reports):
        prev_k = reports[i - 1]["key"] if i > 0 else None
        next_k = reports[i + 1]["key"] if i + 1 < len(reports) else None
        out = os.path.join(pub_dir, f"{rep['key']}.html")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(render_digest_html(rep, prev_k, next_k))
        keep.add(os.path.abspath(out))
        print(f"[build] {kind}/{rep['key']}.html  ({_count_digest_items(rep)} 条)")
    for f in glob.glob(os.path.join(pub_dir, "*.html")):
        if os.path.abspath(f) not in keep:
            os.remove(f)
    with open(os.path.join(PUBLIC_DIR, index_name), "w", encoding="utf-8") as fh:
        fh.write(render_digest_index(kind, reports, latest_daily))
    print(f"[build] {index_name}  ({len(reports)} 期)")
    return len(reports)


def _prune_public_daily_pages(published):
    """删除 public/reports 与 public/data/r 中不在发布集合内的日报页（构建产物，源文件在 archive/）。"""
    removed = []
    for folder in (REPORTS_PUB, os.path.join(PUBLIC_DIR, "data", "r")):
        for f in glob.glob(os.path.join(folder, "*.html")):
            m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.html", os.path.basename(f))
            if m and m.group(1) not in published:
                os.remove(f)
                removed.append(os.path.relpath(f, PUBLIC_DIR))
    if removed:
        print(f"[retention] 已从 public/ 移除超出保留期的日报页 {len(removed)} 个")
    return removed


def main():
    global PUBLISHED_DAILY_DATES
    daily_cut, monthly_cut = apply_retention()
    os.makedirs(REPORTS_PUB, exist_ok=True)
    md_files = sorted(glob.glob(os.path.join(REPORTS_DIR, "*.md")))
    md_files = [f for f in md_files if os.path.basename(f) != "README.md"]

    reports = []
    for f in md_files:
        with open(f, encoding="utf-8") as fh:
            md = fh.read()
        if not md.strip():
            continue
        rep = parse_report(md)
        if not rep["date"]:
            continue
        reports.append(rep)

    # 兜底：即便源文件未能移走，超出窗口的日报也不发布
    skipped = [r["date"] for r in reports if r["date"] < daily_cut]
    if skipped:
        print(f"[retention] WARN: reports/ 中仍有超出窗口的日报，未发布：{', '.join(sorted(skipped))}")
    reports = [r for r in reports if r["date"] >= daily_cut]

    reports.sort(key=lambda r: r["date"])
    PUBLISHED_DAILY_DATES = {r["date"] for r in reports}
    _prune_public_daily_pages(PUBLISHED_DAILY_DATES)
    for i, rep in enumerate(reports):
        prev_d = reports[i - 1]["date"] if i > 0 else None
        next_d = reports[i + 1]["date"] if i + 1 < len(reports) else None
        out = os.path.join(REPORTS_PUB, f"{rep['date']}.html")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(render_report_html(rep, prev_d, next_d))
        print(f"[build] reports/{rep['date']}.html  ({sum(len(s['items']) for s in rep['sections'])} 条)")

    weeklies = load_digests("weekly")
    monthlies = load_digests("monthly")
    monthlies = [r for r in monthlies if r["key"] >= monthly_cut]

    index_html, extra_files = render_index_html(reports, list(reversed(weeklies)), list(reversed(monthlies)))
    # data/r/<date>.html（每期片段，首页按需加载）+ data/search.json（搜索索引，首次搜索时加载）
    frag_dir = os.path.join(PUBLIC_DIR, "data", "r")
    os.makedirs(frag_dir, exist_ok=True)
    keep = set()
    for rel, content in extra_files.items():
        out = os.path.join(PUBLIC_DIR, rel)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(content)
        keep.add(os.path.abspath(out))
    for f in glob.glob(os.path.join(frag_dir, "*.html")):
        if os.path.abspath(f) not in keep:
            os.remove(f)
    with open(os.path.join(PUBLIC_DIR, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(index_html)
    if not reports:
        print("[build] index.html  (empty-state，0 期归档)")
    else:
        hot_n = 0
        try:
            hd = _load_hot_data()
            hot_n = len((hd or {}).get("entries") or [])
        except Exception:
            pass
        print(f"[build] index.html  ({len(reports)} 期归档；默认热点首页 {hot_n} 条，"
              f"{len(index_html.encode('utf-8')) // 1024} KB；日报按需加载 data/r/*.html)")

    # 周报 / 月报：独立索引页与期次页，不进入日报 SPA / search.json，避免破坏日期哈希路由
    latest_daily = reports[-1]["date"] if reports else None
    try:
        write_digest_pages("weekly", weeklies, latest_daily)
    except Exception as e:  # noqa: BLE001
        print(f"[build] 周报页面生成失败（不影响日报页面）：{e}")
    try:
        write_digest_pages("monthly", monthlies, latest_daily)
    except Exception as e:  # noqa: BLE001
        print(f"[build] 月报页面生成失败（不影响日报页面）：{e}")

    # 模型排行榜：只读 data/leaderboard.json（由 fetch_leaderboard.py 抓取），不联网；出错不影响早报页面
    try:
        lb_html, lb_ok = render_leaderboard_html(reports[-1]["date"] if reports else None)
        with open(os.path.join(PUBLIC_DIR, "leaderboard.html"), "w", encoding="utf-8") as fh:
            fh.write(lb_html)
        print("[build] leaderboard.html  (" + ("排行榜数据已载入" if lb_ok else "无数据，空状态页") + ")")
    except Exception as e:  # noqa: BLE001
        print(f"[build] leaderboard.html 生成失败（不影响早报页面）：{e}")

    # AI 应用百强：只读 data/a16z-apps.json（由 fetch_a16z_apps.py 抓取），不联网
    try:
        apps_html, apps_ok = render_apps_html(reports[-1]["date"] if reports else None)
        with open(os.path.join(PUBLIC_DIR, "apps.html"), "w", encoding="utf-8") as fh:
            fh.write(apps_html)
        print("[build] apps.html  (" + ("a16z 应用榜已载入" if apps_ok else "无数据，空状态页") + ")")
    except Exception as e:  # noqa: BLE001
        print(f"[build] apps.html 生成失败（不影响早报页面）：{e}")


if __name__ == "__main__":
    main()
