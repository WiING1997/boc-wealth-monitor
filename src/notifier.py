#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信消息推送模块（零第三方依赖，基于 Python 标准库）
原生支持以下任一或多个渠道（通过环境变量配置，配置哪个就推哪个）：
1. PushPlus (推荐个人微信使用): PUSHPLUS_TOKEN (可选 PUSHPLUS_TOPIC 群组编码)
2. Server酱 (Turbo版 / Server酱³): SERVERCHAN_SENDKEY
3. 企业微信群机器人 Webhook: WECOM_WEBHOOK_URL
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Tuple


DEFAULT_HEADERS = {
    "User-Agent": "BOC-Wealth-Monitor/1.0 (+https://github.com)",
}


def _http_post_json(url: str, payload: dict, timeout: int = 15, retries: int = 3) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {**DEFAULT_HEADERS, "Content-Type": "application/json; charset=utf-8"}
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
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
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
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
            # 若单个 block 仍超长，按行切分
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
    code = res.get("code")
    if code != 200:
        raise RuntimeError(f"PushPlus 返回异常: {res}")
    return f"PushPlus 推送成功 (流水号: {res.get('data')})"


def send_serverchan(sendkey: str, title: str, markdown_body: str) -> str:
    key = sendkey.strip()
    # 兼容 Server酱³ (sctp{uid}t...) 与 Server酱 Turbo (SCT...)
    m = re.match(r"^sctp(\d+)t", key, flags=re.I)
    if m:
        uid = m.group(1)
        url = f"https://{uid}.push.ft07.com/send/{key}.send"
    else:
        url = f"https://sctapi.ftqq.com/{key}.send"

    res = _http_post_form(url, {"title": title, "desp": markdown_body})
    code = res.get("code")
    if code != 0:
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
