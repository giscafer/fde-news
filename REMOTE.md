# Remote (box) runtime — canonical copy

This directory on the agent box is the **canonical runtime** for the FDE morning-report weekday 09:00 routine.

- **Box path:** `/home/box/projects/agent-morning-report`
- **Site:** https://fde-news.surge.sh
- **Windows backup (do not rely on for routine):** a local copy on the owner's Windows laptop (path omitted).

## Quick ops

```bash
cd /home/box/projects/agent-morning-report
python3 build_site.py
bash deploy_surge.sh
python3 push_dingtalk.py reports/YYYY-MM-DD.md https://fde-news.surge.sh
```

Notes:
- `.surge.env` and `.dingtalk.env` hold credentials and must stay on the box (not committed to public remotes). See `.surge.env.example` and `.dingtalk.env.example`.
- `deploy_surge.sh` is Linux-ready (`surge` / `npx surge` via `$HOME/.local/bin` + PATH).
- `push_dingtalk.py` needs outbound HTTPS only (DingTalk webhooks). It reads webhooks from `DINGTALK_WEBHOOKS` / `DINGTALK_WEBHOOK_1..N`, falling back to `.dingtalk.env` next to the script.
