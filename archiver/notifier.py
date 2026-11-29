"""Generic webhook notification sender for risk-control and error alerts."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import requests


def build_webhook_payload(
    webhook_url: str,
    *,
    event: str,
    title: str,
    message: str,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Adapt payload format automatically for common Chinese & global webhook bots."""
    lowered = (webhook_url or "").lower()
    ts = timestamp or datetime.now(timezone.utc).isoformat()
    combined = f"{title}\n{message}".strip()

    if "open.feishu.cn/" in lowered or "open.larksuite.com/" in lowered:
        return {"msg_type": "text", "content": {"text": combined}}
    if "oapi.dingtalk.com/robot/send" in lowered:
        return {"msgtype": "text", "text": {"content": combined}}
    if "qyapi.weixin.qq.com/cgi-bin/webhook/send" in lowered:
        return {"msgtype": "text", "text": {"content": combined}}
    if "discord.com/api/webhooks/" in lowered or "discordapp.com/api/webhooks/" in lowered:
        return {"content": f"**{title}**\n{message}"}
    if "api.day.app/" in lowered or "/bark" in lowered:
        return {"title": title, "body": message, "group": "XLikeArchiver"}
    return {
        "app": "XLikeArchiver",
        "event": event,
        "title": title,
        "message": message,
        "timestamp": ts,
    }


def send_webhook_notification(
    webhook_url: str,
    *,
    event: str,
    title: str,
    message: str,
    proxy_url: str = "",
) -> tuple[bool, str]:
    """Send a JSON webhook notification safely without raising exceptions."""
    url = (webhook_url or "").strip()
    if not url:
        return False, "未配置 Webhook 地址"
    if not (url.startswith("http://") or url.startswith("https://")):
        return False, "Webhook 地址必须以 http:// 或 https:// 开头"

    payload = build_webhook_payload(url, event=event, title=title, message=message)
    proxies = {"http": proxy_url.strip(), "https": proxy_url.strip()} if proxy_url.strip() else None
    try:
        response = requests.post(url, json=payload, timeout=10, proxies=proxies)
        response.raise_for_status()
        return True, f"发送成功（HTTP {response.status_code}）"
    except Exception as exc:
        return False, f"发送失败: {exc}"
