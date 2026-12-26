#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FDE 日报 → 钉钉机器人推送（ActionCard 单按钮版）

用法:
  python3 push_dingtalk.py <report.md> [分享链接]
  - 分享链接为站点首页 URL（如 https://fde-news.surge.sh）；按钮会自动改为当天 reports/YYYY-MM-DD.html
  - 不传分享链接时，仅推送要点（提示网页即将发布），无按钮

设计：只发 **一条** ActionCard（标题 + 要点速览 + 底部「打开网页版」按钮）。
使用 btns 而非 singleURL，避免整卡可点；正文末尾附可点击的「早报地址」markdown 链接（站点首页）。
按钮 actionURL 指向当天轻量页 reports/YYYY-MM-DD.html。完整内容在网页版查看。
"""
import os
import sys
import json
import re
import urllib.request

# 钉钉自定义机器人 webhook 列表（同一份内容推送到所有机器人）
# webhook 属于敏感信息，不写在代码里。读取顺序：
#   1. 环境变量 DINGTALK_WEBHOOKS（多个用英文逗号分隔）和/或 DINGTALK_WEBHOOK_1..N
#   2. 若环境变量均未设置，自动加载本脚本同目录下的 .dingtalk.env（已被 .gitignore 排除）
ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".dingtalk.env")
_NUMBERED_RE = re.compile(r"^DINGTALK_WEBHOOK_(\d+)$")


def _parse_env_file(path: str) -> dict:
    values = {}
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in (chr(39), chr(34)):
            val = val[1:-1]
        values[key] = val
    return values


def _collect_webhooks(values) -> list:
    hooks = []
    combined = (values.get("DINGTALK_WEBHOOKS") or "").strip()
    if combined:
        hooks.extend(h.strip() for h in combined.split(",") if h.strip())
    numbered = []
    for key in values:
        m = _NUMBERED_RE.match(key)
        if m:
            numbered.append((int(m.group(1)), key))
    for _, key in sorted(numbered):
        val = (values.get(key) or "").strip()
        if val and val not in hooks:
            hooks.append(val)
    return hooks


def load_webhooks() -> list:
    """环境变量优先；未设置时回退到脚本同目录的 .dingtalk.env。"""
    hooks = _collect_webhooks(os.environ)
    if not hooks:
        hooks = _collect_webhooks(_parse_env_file(ENV_FILE))
    return hooks


WEBHOOKS = load_webhooks()

MAX_LEN = 4000
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def post(payload: dict):
    if not WEBHOOKS:
        raise SystemExit(
            "ERROR: 未配置钉钉 webhook。请设置环境变量 DINGTALK_WEBHOOKS 或 "
            "DINGTALK_WEBHOOK_1..N，或在脚本同目录创建 .dingtalk.env（参考 .dingtalk.env.example）。"
        )
    results = []
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    for webhook in WEBHOOKS:
        req = urllib.request.Request(
            webhook, data=data, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            results.append(resp.read().decode("utf-8"))
    return results


def send_action_card(title: str, text: str, button_title: str = "", button_url: str = ""):
    if len(text) > MAX_LEN:
        text = text[:MAX_LEN].rstrip() + "\n\n…(本条已截断)"
    # 无 singleTitle/singleURL：那种模式会让整张卡片可点。
    # 改用 btns，只有底部按钮可点，正文区域无点击跳转。
    if button_title and button_url:
        card = {
            "title": title,
            "text": text,
            "btnOrientation": "0",
            "btns": [{"title": button_title, "actionURL": button_url}],
        }
        return post({"msgtype": "actionCard", "actionCard": card})
    # 无链接时退回 markdown，避免空按钮 / 整卡点击
    return post({"msgtype": "markdown", "markdown": {"title": title, "text": text}})


def strip_md_bold(s: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"\1", s).strip()


def extract(report_md: str):
    """解析标题、日期，以及要点速览（保留一级/二级结构）。"""
    lines = report_md.splitlines()
    title = next((l[2:].strip() for l in lines if l.startswith("# ")), "FDE 日报")
    if title.startswith("Agent 开发早报"):
        title = title.replace("Agent 开发早报", "FDE 日报", 1)
    date = DATE_RE.search(title)
    date = date.group(0) if date else ""

    blocks = []  # list of {head, subs}
    in_hl = False
    cur = None
    for l in lines:
        if l.startswith("## ") and "要点" in l:
            in_hl = True
            continue
        if not in_hl:
            continue
        if l.startswith("## "):
            break
        if l.startswith("---"):
            break
        if re.match(r"^\s+-\s+", l) and cur is not None:
            # nested under current head (check before top-level)
            cur["subs"].append(strip_md_bold(re.sub(r"^\s+-\s+", "", l)))
        elif l.startswith("- "):
            # top-level bullet
            if cur:
                blocks.append(cur)
            cur = {"head": strip_md_bold(l[2:]), "subs": []}
        elif cur is not None and l.strip() and not l.startswith("#"):
            # continuation line under current head
            cur["subs"].append(strip_md_bold(l.strip()))
    if cur:
        blocks.append(cur)
    return title, date, blocks


def build_text(title: str, blocks, share_url: str = "") -> str:
    """钉钉 ActionCard 正文（markdown）。"""
    parts = [f"## {title}", "", "### 今日要点速览", ""]
    if not blocks:
        parts.append("_暂无要点，请打开网页版查看完整早报。_")
        parts.append("")
        url = (share_url or "https://fde-news.surge.sh").rstrip("/")
        parts.append(f"早报地址：[{url}]({url})")
        parts.append("")
        return "\n".join(parts)

    for b in blocks:
        head = b["head"]
        subs = b["subs"]
        # 标题行：必读 Top3 / 可收藏… / 一句话趋势…
        if head.startswith("必读"):
            parts.append(f"**{head}**")
            for i, s in enumerate(subs, 1):
                parts.append(f"{i}. {s}")
            parts.append("")
        elif "可收藏" in head:
            parts.append(f"**{head.split('：')[0].split(':')[0]}**")
            rest = ""
            if "：" in head:
                rest = head.split("：", 1)[1].strip()
            elif ":" in head:
                rest = head.split(":", 1)[1].strip()
            if rest:
                parts.append(f"- {rest}")
            for s in subs:
                parts.append(f"- {s}")
            parts.append("")
        elif "趋势" in head:
            parts.append("**一句话趋势**")
            body = head
            for prefix in ("一句话趋势：", "一句话趋势:", "一句话趋势"):
                if body.startswith(prefix):
                    body = body[len(prefix):].strip()
                    break
            if body:
                parts.append(f"> {body}")
            for s in subs:
                parts.append(f"> {s}")
            parts.append("")
        else:
            # 其余补充要点：普通列表，不当作小节标题
            parts.append(f"- {head}")
            for s in subs:
                parts.append(f"  - {s}")
            if not parts[-1]:
                pass
            parts.append("")

    parts.append("---")
    parts.append("")
    parts.append("完整内容请打开网页版阅读。")
    parts.append("")
    url = (share_url or "https://fde-news.surge.sh").rstrip("/")
    parts.append(f"早报地址：[{url}]({url})")
    return "\n".join(parts).rstrip() + "\n"


def main():
    if len(sys.argv) < 2:
        print("usage: push_dingtalk.py <report.md> [share_url]")
        sys.exit(1)

    path = sys.argv[1]
    share_url = sys.argv[2].rstrip("/") if len(sys.argv) > 2 else ""

    with open(path, encoding="utf-8") as f:
        md = f.read()

    title, date, blocks = extract(md)
    home_url = (share_url or "https://fde-news.surge.sh").rstrip("/")
    text = build_text(title, blocks, home_url if share_url else "")

    if share_url:
        # 按钮进当天单页；正文「早报地址」仍用站点首页
        button_url = f"{home_url}/reports/{date}.html" if date else home_url
        results = send_action_card(
            title=title,
            text=text,
            button_title="打开网页版",
            button_url=button_url,
        )
    else:
        text += "\n\n_网页版即将发布…_\n"
        results = send_action_card(title=title, text=text)

    for i, r in enumerate(results, 1):
        print(f"dingtalk robot#{i}: {r}")


if __name__ == "__main__":
    main()
