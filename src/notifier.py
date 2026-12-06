#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信消息推送模块（零第三方依赖，基于 Python 标准库）
原生支持以下任一或多个渠道（通过环境变量配置，配置哪个就推哪个）：
1. WxPusher 极简推送 (免建应用，最省事): WXPUSHER_SPT (以 SPT_ 开头)
2. WxPusher 标准推送: WXPUSHER_APP_TOKEN (以 AT_ 开头) + WXPUSHER_UIDS (或 WXPUSHER_TOPIC_IDS)
3. 开源自建 wxpush (Cloudflare Workers 等): WXPUSH_URL + WXPUSH_TOKEN
4. PushPlus: PUSHPLUS_TOKEN (可选 PUSHPLUS_TOPIC)
5. Server酱 (Turbo版 / Server酱³): SERVERCHAN_SENDKEY
6. 企业微信群机器人 Webhook: WECOM_WEBHOOK_URL
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple


DEFAULT_HEADERS = {
    "User-Agent": "BOC-Wealth-Monitor/1.1 (+https://github.com)",
}


def _http_post_json(
    url: str,
    payload: dict,
    extra_headers: Optional[Dict[str, str]] = None,
    timeout: int = 15,
    retries: int = 3,
) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {**DEFAULT_HEADERS, "Content-Type": "application/json; charset=utf-8"}
    if extra_headers:
        headers.update(extra_headers)

    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return {}
                try:
                    return json.loads(raw)
                except json.JSONDecodeError:
                    return {"raw": raw}
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise RuntimeError(f"POST {url} 失败: {last_err}")


def _http_post_form(url: str, form_data: Dict[str, str], timeout: int = 15, retries: int = 3) -> dict:
    body = urllib.parse.urlencode(form_data).encode("utf-8")
    headers = {
        **DEFAULT_HEADERS,
        "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
    }
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                return json.loads(raw) if raw else {}
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise RuntimeError(f"POST {url} 失败: {last_err}")


def _split_markdown_by_bytes(content: str, max_bytes: int = 3600) -> List[str]:
    """按段落安全切分 Markdown，确保单条不超过企业微信机器人 4096 字节上限。"""
    if len(content.encode("utf-8")) <= max_bytes:
        return [content]

    blocks = content.split("\n---\n")
    chunks: List[str] = []
    current = ""
    for block in blocks:
        candidate = block if not current else f"{current}\n---\n{block}"
        if len(candidate.encode("utf-8")) <= max_bytes:
            current = candidate
        else:
            if current:
                chunks.append(current)
            if len(block.encode("utf-8")) <= max_bytes:
                current = block
            else:
                line_buf = ""
                for line in block.splitlines(keepends=True):
                    if len((line_buf + line).encode("utf-8")) <= max_bytes:
                        line_buf += line
                    else:
                        if line_buf:
                            chunks.append(line_buf.rstrip())
                        line_buf = line
                current = line_buf.rstrip()
    if current:
        chunks.append(current)
    return chunks


def send_wxpusher_spt(spt_raw: str, title: str, markdown_body: str) -> str:
    """WxPusher 极简推送 (SPT_xxx)，支持单个或英文逗号分隔多个 SPT。"""
    spt_list = [s.strip() for s in spt_raw.split(",") if s.strip()]
    payload: dict = {
        "content": f"# {title}\n\n{markdown_body}",
        "summary": title[:95],
        "contentType": 3,  # 3 = Markdown
    }
    if len(spt_list) == 1:
        payload["spt"] = spt_list[0]
    else:
        payload["sptList"] = spt_list

    res = _http_post_json("https://wxpusher.zjiecode.com/api/send/message/simple-push", payload)
    if res.get("code") != 1000 and not res.get("success"):
        raise RuntimeError(f"WxPusher 极简推送返回异常: {res}")
    items = res.get("data") if isinstance(res.get("data"), list) else []
    if items and not any(it.get("code") == 1000 for it in items if isinstance(it, dict)):
        raise RuntimeError(f"WxPusher 极简推送投递失败: {items}")
    return f"WxPusher (极简推送 SPT) 推送成功: {items or res.get('msg')}"


def send_wxpusher_app(app_token: str, uids_raw: str, topic_ids_raw: str, title: str, markdown_body: str) -> str:
    """WxPusher 标准应用推送 (AT_xxx + UID_xxx / topicIds)。"""
    token = app_token.strip()
    # 容错：若用户误把 SPT_ 填进了 WXPUSHER_APP_TOKEN，自动走极简推送接口
    if token.upper().startswith("SPT_"):
        return send_wxpusher_spt(token, title, markdown_body)

    uids = [u.strip() for u in re.split(r"[,;|]", uids_raw) if u.strip()]
    topic_ids = [int(t.strip()) for t in re.split(r"[,;|]", topic_ids_raw) if t.strip().isdigit()]
    if not uids and not topic_ids:
        raise RuntimeError("使用 WXPUSHER_APP_TOKEN 时，需同时配置 WXPUSHER_UIDS 或 WXPUSHER_TOPIC_IDS")

    payload: dict = {
        "appToken": token,
        "content": f"# {title}\n\n{markdown_body}",
        "summary": title[:95],
        "contentType": 3,  # 3 = Markdown
    }
    if uids:
        payload["uids"] = uids
    if topic_ids:
        payload["topicIds"] = topic_ids

    res = _http_post_json("https://wxpusher.zjiecode.com/api/send/message", payload)
    if res.get("code") != 1000 and not res.get("success"):
        raise RuntimeError(f"WxPusher 标准推送返回异常: {res}")
    items = res.get("data") if isinstance(res.get("data"), list) else []
    if items and not any(it.get("code") == 1000 for it in items if isinstance(it, dict)):
        raise RuntimeError(f"WxPusher 投递被拒（请确认手机已扫码关注你刚创建的专属应用二维码）: {items}")
    statuses = ", ".join(f"{it.get('uid') or it.get('topicId')}:{it.get('status')}" for it in items if isinstance(it, dict))
    return f"WxPusher (标准模式) 接口已受理 [{statuses or 'OK'}]"


def send_selfhosted_wxpush(base_url: str, api_token: str, title: str, markdown_body: str) -> str:
    """开源自建 wxpush (如 Cloudflare Workers 版 /wxsend 接口)。"""
    url = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if not parsed.path or parsed.path == "/":
        url = f"{url}/wxsend"

    headers: Dict[str, str] = {}
    if api_token.strip():
        headers["Authorization"] = api_token.strip()

    res = _http_post_json(url, {"title": title, "content": markdown_body}, extra_headers=headers)
    if isinstance(res, dict) and res.get("errcode") not in (None, 0):
        raise RuntimeError(f"wxpush 服务返回异常: {res}")
    return f"wxpush ({parsed.netloc}) 推送成功"


def send_pushplus(token: str, title: str, markdown_body: str, topic: str = "") -> str:
    payload = {
        "token": token.strip(),
        "title": title,
        "content": markdown_body,
        "template": "markdown",
    }
    if topic.strip():
        payload["topic"] = topic.strip()
    res = _http_post_json("https://www.pushplus.plus/send", payload)
    if res.get("code") != 200:
        raise RuntimeError(f"PushPlus 返回异常: {res}")
    return f"PushPlus 推送成功 (流水号: {res.get('data')})"


def send_serverchan(sendkey: str, title: str, markdown_body: str) -> str:
    key = sendkey.strip()
    m = re.match(r"^sctp(\d+)t", key, flags=re.I)
    if m:
        uid = m.group(1)
        url = f"https://{uid}.push.ft07.com/send/{key}.send"
    else:
        url = f"https://sctapi.ftqq.com/{key}.send"

    res = _http_post_form(url, {"title": title, "desp": markdown_body})
    if res.get("code") != 0:
        raise RuntimeError(f"Server酱 返回异常: {res}")
    return "Server酱 推送成功"


def send_wecom_webhook(webhook_url: str, title: str, markdown_body: str) -> str:
    full_md = f"## {title}\n\n{markdown_body}"
    chunks = _split_markdown_by_bytes(full_md, max_bytes=3600)
    total = len(chunks)
    for idx, chunk in enumerate(chunks, start=1):
        prefix = f"*(第 {idx}/{total} 条)*\n" if total > 1 else ""
        res = _http_post_json(
            webhook_url.strip(),
            {"msgtype": "markdown", "markdown": {"content": prefix + chunk}},
        )
        if res.get("errcode") != 0:
            raise RuntimeError(f"企业微信机器人返回异常: {res}")
        if idx < total:
            time.sleep(1.0)
    return f"企业微信机器人推送成功 (共 {total} 条消息)"


def get_configured_channels() -> List[str]:
    channels: List[str] = []
    if os.getenv("WXPUSHER_SPT", "").strip():
        channels.append("WxPusher(极简SPT)")
    if os.getenv("WXPUSHER_APP_TOKEN", "").strip():
        channels.append("WxPusher")
    if os.getenv("WXPUSH_URL", "").strip():
        channels.append("wxpush(自建服务)")
    if os.getenv("PUSHPLUS_TOKEN", "").strip():
        channels.append("PushPlus")
    if os.getenv("SERVERCHAN_SENDKEY", "").strip():
        channels.append("Server酱")
    if os.getenv("WECOM_WEBHOOK_URL", "").strip():
        channels.append("企业微信机器人")
    return channels


def dispatch_wechat_notification(title: str, markdown_body: str) -> Tuple[List[str], List[str]]:
    """
    向所有已配置环境变量的微信渠道发送通知。
    返回 (成功日志列表, 失败日志列表)。
    """
    successes: List[str] = []
    errors: List[str] = []

    wxpusher_spt = os.getenv("WXPUSHER_SPT", "").strip()
    if wxpusher_spt:
        try:
            successes.append(send_wxpusher_spt(wxpusher_spt, title, markdown_body))
        except Exception as exc:
            errors.append(f"WxPusher(极简SPT) 失败: {exc}")

    wxpusher_token = os.getenv("WXPUSHER_APP_TOKEN", "").strip()
    wxpusher_uids = os.getenv("WXPUSHER_UIDS", "").strip()
    wxpusher_topics = os.getenv("WXPUSHER_TOPIC_IDS", "").strip()
    if wxpusher_token:
        try:
            successes.append(
                send_wxpusher_app(wxpusher_token, wxpusher_uids, wxpusher_topics, title, markdown_body)
            )
        except Exception as exc:
            errors.append(f"WxPusher 失败: {exc}")

    wxpush_url = os.getenv("WXPUSH_URL", "").strip()
    wxpush_token = os.getenv("WXPUSH_TOKEN", "").strip()
    if wxpush_url:
        try:
            successes.append(send_selfhosted_wxpush(wxpush_url, wxpush_token, title, markdown_body))
        except Exception as exc:
            errors.append(f"wxpush(自建服务) 失败: {exc}")

    pushplus_token = os.getenv("PUSHPLUS_TOKEN", "").strip()
    pushplus_topic = os.getenv("PUSHPLUS_TOPIC", "").strip()
    if pushplus_token:
        try:
            successes.append(send_pushplus(pushplus_token, title, markdown_body, pushplus_topic))
        except Exception as exc:
            errors.append(f"PushPlus 失败: {exc}")

    serverchan_key = os.getenv("SERVERCHAN_SENDKEY", "").strip()
    if serverchan_key:
        try:
            successes.append(send_serverchan(serverchan_key, title, markdown_body))
        except Exception as exc:
            errors.append(f"Server酱 失败: {exc}")

    wecom_url = os.getenv("WECOM_WEBHOOK_URL", "").strip()
    if wecom_url:
        try:
            successes.append(send_wecom_webhook(wecom_url, title, markdown_body))
        except Exception as exc:
            errors.append(f"企业微信机器人失败: {exc}")

    return successes, errors
