#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
中国银行新上理财产品云端订阅监控主程序
数据源：
  1. 主源：中国银行官方「投资理财产品查询平台」接口 (e.boc.cn) —— 覆盖中银理财及全部 22 家代销理财公司
  2. 辅源：中银理财官网在售募集期产品接口 (bocwm.cn) —— 补全官网详情直达链接及刚挂网新品
默认筛选：仅推送锁定期 / 最短持有期 / 开放周期 ≤ 30 天的理财产品（可通过 MAX_LOCKUP_DAYS 环境变量修改或设为 0 取消限制）
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from notifier import dispatch_wechat_notification, get_configured_channels

BEIJING_TZ = dt.timezone(dt.timedelta(hours=8))

EBOC_QUERY_URL = "https://e.boc.cn/ezcms/finance/v1/query"
EBOC_PORTAL_URL = "https://e.boc.cn/ezcms/if/ifwb.html#/"
BOCWM_QUERY_URL = "https://www.bocwm.cn/webApi/cms/product/queryStaticProducts"
BOCWM_BASE_URL = "https://www.bocwm.cn/html/1"

PERSONAL_SALES_TARGETS = ["YNN", "YYN", "YNY", "YYY"]
DEFAULT_MAX_LOCKUP_DAYS = 30
DEFAULT_ONLY_PUBLIC = True
DEFAULT_ALWAYS_PUSH_HOURLY = True

CURRENCY_LABELS = {
    "CNY": "人民币(CNY)",
    "RMB": "人民币(CNY)",
    "人民币元": "人民币(CNY)",
    "USD": "美元(USD)",
    "美元": "美元(USD)",
    "GBP": "英镑(GBP)",
    "英镑": "英镑(GBP)",
    "HKD": "港币(HKD)",
    "港币": "港币(HKD)",
    "EUR": "欧元(EUR)",
    "欧元": "欧元(EUR)",
    "AUD": "澳元(AUD)",
    "澳元": "澳元(AUD)",
    "CAD": "加元(CAD)",
    "加拿大元": "加元(CAD)",
    "JPY": "日元(JPY)",
    "日元": "日元(JPY)",
}

RISK_RANK_MAP = {
    "低风险": 1,
    "R1": 1,
    "R1低风险": 1,
    "中低风险": 2,
    "R2": 2,
    "R2中低风险": 2,
    "中等风险": 3,
    "中风险": 3,
    "R3": 3,
    "R3中风险": 3,
    "中高风险": 4,
    "R4": 4,
    "R4中高风险": 4,
    "高风险": 5,
    "R5": 5,
    "R5高风险": 5,
}

CN_NUM_MAP = {
    "一": 1, "单": 1, "二": 2, "两": 2, "双": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
    "十一": 11, "十二": 12, "十八": 18, "二十四": 24, "三十六": 36,
}


def now_beijing() -> dt.datetime:
    return dt.datetime.now(BEIJING_TZ)


def http_post_json(
    url: str,
    payload: dict,
    extra_headers: Optional[Dict[str, str]] = None,
    timeout: int = 20,
    retries: int = 3,
) -> dict:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Accept-Encoding": "gzip",
    }
    if extra_headers:
        headers.update(extra_headers)

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2.0 * attempt)
    raise RuntimeError(f"请求接口失败 ({url}): {last_err}")


def shorten_issuer(issuer: str) -> str:
    if not issuer:
        return "未知机构"
    return (
        issuer.replace("有限责任公司", "")
        .replace("股份有限公司", "")
        .replace("有限公司", "")
        .strip()
    )


def clean_min_amount(raw_amount: object, currency_code: str) -> str:
    if raw_amount is None:
        return "详见说明书"
    text = str(raw_amount).strip()
    if not text or text == "-1" or text == "不涉及":
        return "详见说明书"

    m = re.search(r"对私[：:]\s*([0-9]+(?:\.[0-9]+)?)", text)
    num_str = m.group(1) if m else text
    try:
        val = float(num_str)
        if val.is_integer():
            fmt_num = f"{int(val):,}"
        else:
            fmt_num = f"{val:,.2f}".rstrip("0").rstrip(".")
        if currency_code in ("CNY", "RMB", "人民币元", ""):
            return f"{fmt_num}元起"
        return f"{fmt_num} ({currency_code})起"
    except ValueError:
        return text


def clean_benchmark(raw_bench: Optional[str]) -> str:
    if not raw_bench:
        return ""
    b = raw_bench.strip()
    if b in ("0", "0%", "0.0%", "0.00%", "-", "无", "不适用"):
        return ""
    return b


def calc_survival_days(start_str: Optional[str], end_str: Optional[str], term_type: str) -> str:
    if not start_str or not end_str:
        return term_type or "详见说明书"
    try:
        d1 = dt.date.fromisoformat(start_str[:10])
        d2 = dt.date.fromisoformat(end_str[:10])
        if d2.year >= 2090:
            return f"{term_type or '开放式'} (长期存续)"
        days = (d2 - d1).days
        if days > 0:
            prefix = f"{term_type} · " if term_type else ""
            return f"{prefix}约{days}天 ({start_str[:10]} ~ {end_str[:10]})"
    except ValueError:
        pass
    return term_type or "详见说明书"


def extract_lockup_days(
    name: str,
    term_raw: str,
    surv_start: Optional[str] = None,
    surv_end: Optional[str] = None,
) -> Tuple[Optional[int], str]:
    """
    智能解析产品的实际封闭期 / 最短持有期 / 开放赎回周期（单位：天）。
    返回 (天数或None, 可读标签)。
    """
    finite_days: Optional[int] = None
    if surv_start and surv_end:
        try:
            d1 = dt.date.fromisoformat(surv_start[:10])
            d2 = dt.date.fromisoformat(surv_end[:10])
            if d2.year < 2090 and (d2 - d1).days > 0:
                finite_days = (d2 - d1).days
        except ValueError:
            pass

    if term_raw == "封闭" and finite_days is not None:
        return finite_days, f"封闭 {finite_days}天"

    # 1. 优先识别名称中的明确天数（如 7天持有期、14天、21天、30天最低持有、90天、368天）
    m_day = re.search(r"(\d+)\s*天", name)
    if m_day:
        d = int(m_day.group(1))
        return d, f"最短持有/周期 {d}天"

    # 2. 识别阿拉伯或中文月数（如 1个月最短持有期、六个月持有期、双月开）
    m_month_num = re.search(r"(\d+)\s*个月", name)
    if m_month_num:
        m = int(m_month_num.group(1))
        return m * 30, f"最短持有/周期 {m}个月(约{m * 30}天)"

    m_month_cn = re.search(
        r"(十一|十二|十八|二十四|三十六|[一二两三四五六七八九十单双])\s*个?月(?:持有|最短持有|定开|开|封闭|期)?",
        name,
    )
    if m_month_cn:
        full_m = m_month_cn.group(0)
        if "个月" in full_m or any(k in full_m for k in ["持有", "开", "期", "双月", "单月"]):
            m = CN_NUM_MAP.get(m_month_cn.group(1), 99)
            return m * 30, f"最短持有/周期 {full_m}(约{m * 30}天)"

    # 3. 排除半年 / 季度 / 年限 / 养老长期产品（注意避开 "2026年" 发行年份字样）
    if "半年" in name:
        return 180, "半年期(约180天)"
    if any(k in name for k in ["季开", "季季", "季度", "季增益", "季享", "每季"]):
        return 90, "季度周期(约90天)"
    m_year = re.search(r"(?<!\d)([1-9])\s*年|([一二两三四五])\s*年", name)
    if m_year:
        y_str = m_year.group(1) or m_year.group(2)
        y = int(y_str) if y_str.isdigit() else CN_NUM_MAP.get(y_str, 1)
        return y * 365, f"{y}年期"
    if "养老" in name:
        return 365 * 5, "养老长期"

    # 4. 每日 / 每周 / 双周 / 每月开放特征
    if term_raw == "每日申赎" or any(
        k in name for k in ["天天", "天添", "日开", "日日", "日计划", "日添利", "按日开放", "每日开放", "活期", "现金", "钱包", "零钱"]
    ):
        return 1, "每日开放(1天可赎)"
    if "双周" in name:
        return 14, "双周开放(14天)"
    if any(k in name for k in ["周周", "周开", "每周", "周享"]):
        return 7, "每周开放(7天)"
    if any(k in name for k in ["月月", "月开", "每月", "月享"]):
        return 30, "每月开放(30天)"

    # 5. 存续期有限天数兜底
    if finite_days is not None:
        return finite_days, f"约{finite_days}天"

    return None, "详见说明书"


def normalize_risk(risk_raw: Optional[str]) -> Tuple[str, int]:
    if not risk_raw:
        return "未知风险等级", 99
    r = risk_raw.strip()
    rank = RISK_RANK_MAP.get(r, 99)
    label_map = {
        1: "R1 低风险",
        2: "R2 中低风险",
        3: "R3 中等风险",
        4: "R4 中高风险",
        5: "R5 高风险",
    }
    return label_map.get(rank, r), rank


def fetch_bocwm_raising_products() -> Tuple[Dict[str, str], List[dict]]:
    """
    从中银理财官网抓取募集期个人理财产品 (productClass=[3])，
    返回 (code -> 详情页URL映射, 标准化产品列表)。
    """
    detail_map: Dict[str, str] = {}
    items: List[dict] = []
    page_no = 1
    page_size = 100
    today_str = now_beijing().date().isoformat()

    while page_no <= 5:
        payload = {
            "style": "",
            "timeLimit": "",
            "riskLevel": "",
            "currency": "",
            "productTypeName": "",
            "productClass": [3],
            "investorRange": "个人",
            "productKeyword": "",
            "pageNo": page_no,
            "pageSize": page_size,
        }
        res = http_post_json(
            BOCWM_QUERY_URL,
            payload,
            extra_headers={
                "X-CSRF-TOKEN": "csrfToken",
                "Referer": "https://www.bocwm.cn/html/1/151/183/index.html",
            },
        )
        data = res.get("data") or {}
        rows = data.get("rows") or []
        total = int(data.get("total") or 0)

        for row in rows:
            code = (row.get("productCode") or "").strip()
            if not code:
                continue
            rel_url = (row.get("productDetailUrl") or "").strip()
            full_url = f"{BOCWM_BASE_URL}{rel_url}" if rel_url else ""
            if full_url:
                detail_map[code] = full_url

            name = (row.get("productName") or code).strip()
            risk_label, risk_rank = normalize_risk(row.get("riskLevel"))
            raw_currency = (row.get("currency") or "CNY").strip()
            term_raw = (row.get("timeLimit") or "认购募集期").strip()
            lockup_days, lockup_label = extract_lockup_days(name, term_raw, None, None)
            rel_date = (row.get("releaseDate") or "").strip()
            starts_price = row.get("startsPrice")
            is_private_guess = (
                isinstance(starts_price, (int, float)) and float(starts_price) >= 300000
            ) or any(k in name for k in ["私银", "私人银行", "合格投资者", "机构专属", "对公"])

            items.append(
                {
                    "code": code,
                    "name": name,
                    "issuer": "中银理财有限责任公司",
                    "issuer_short": "中银理财",
                    "is_boc_self": True,
                    "risk_label": risk_label,
                    "risk_rank": risk_rank,
                    "benchmark": "",
                    "currency_raw": "CNY" if raw_currency in ("", "人民币元") else raw_currency,
                    "currency_label": CURRENCY_LABELS.get(raw_currency, raw_currency or "人民币(CNY)"),
                    "min_amount": clean_min_amount(starts_price, raw_currency),
                    "term_display": term_raw,
                    "lockup_days": lockup_days,
                    "lockup_label": lockup_label,
                    "sale_start": rel_date,
                    "sort_date": rel_date or today_str,
                    "sale_end": "",
                    "fundraising_type": "私募" if is_private_guess else "公募",
                    "qualified_only": is_private_guess,
                    "sales_channel": "中国银行手机银行 / 网银 / 柜台",
                    "detail_url": full_url,
                    "source": "bocwm.cn",
                }
            )

        if len(rows) < page_size or page_no * page_size >= total:
            break
        page_no += 1

    return detail_map, items


def fetch_eboc_personal_products(bocwm_url_map: Dict[str, str]) -> List[dict]:
    """
    从中国银行「投资理财产品查询平台」分页抓取全部在售个人理财产品（含中银理财及全部代销机构）。
    """
    products: List[dict] = []
    page_size = 500
    start = 0
    max_pages = 20

    for _ in range(max_pages):
        payload = {
            "system": "dxcp",
            "ftype": "02",
            "start": start,
            "rows": page_size,
            "query": [
                {"key": "productSalesStatus", "value": ["在售"]},
                {"key": "salesTarget", "value": PERSONAL_SALES_TARGETS},
            ],
            "sort": {"key": "productSalesStartTime", "asc": "false"},
            "count": "true",
        }
        res = http_post_json(
            EBOC_QUERY_URL,
            payload,
            extra_headers={"Referer": "https://e.boc.cn/ezcms/if/ifwb.html"},
        )
        if not res.get("success"):
            raise RuntimeError(f"中行查询平台返回非成功状态: {res}")

        data = res.get("data") or {}
        rows = data.get("result") or []
        total_num = int(data.get("totalNum") or 0)

        for row in rows:
            code = (row.get("productCode") or "").strip()
            if not code:
                continue
            name = (row.get("productName") or code).strip()
            issuer = (row.get("issuingInstitution") or "").strip()
            issuer_short = shorten_issuer(issuer)
            is_boc_self = ("中银理财" in issuer) or ("中国银行" in issuer)
            risk_label, risk_rank = normalize_risk(row.get("riskLevel"))
            curr_raw = (row.get("currencySign") or "CNY").strip().upper()
            curr_label = CURRENCY_LABELS.get(curr_raw, curr_raw)

            sale_start = (row.get("productSalesStartTime") or "").strip()
            sale_end = (row.get("productSalesEndTime") or "").strip()
            surv_start = (row.get("productSurvivalStartTime") or "").strip()
            surv_end = (row.get("productSurvivalEndTime") or "").strip()
            term_raw = (row.get("term") or "").strip()
            lockup_days, lockup_label = extract_lockup_days(name, term_raw, surv_start, surv_end)

            products.append(
                {
                    "code": code,
                    "name": name,
                    "issuer": issuer,
                    "issuer_short": issuer_short,
                    "is_boc_self": is_boc_self,
                    "risk_label": risk_label,
                    "risk_rank": risk_rank,
                    "benchmark": clean_benchmark(row.get("performanceBenchmark")),
                    "currency_raw": curr_raw,
                    "currency_label": curr_label,
                    "min_amount": clean_min_amount(row.get("minimumInvestmentAmount"), curr_raw),
                    "term_display": calc_survival_days(surv_start, surv_end, term_raw),
                    "lockup_days": lockup_days,
                    "lockup_label": lockup_label,
                    "sale_start": sale_start,
                    "sort_date": sale_start or "0000-00-00",
                    "sale_end": sale_end,
                    "fundraising_type": (row.get("fundraisingType") or "公募").strip(),
                    "qualified_only": (row.get("onlyQualifiedInvestorsSales") == "是"),
                    "sales_channel": (row.get("productSalesChannel") or "").strip(),
                    "detail_url": bocwm_url_map.get(code, ""),
                    "source": "e.boc.cn",
                }
            )

        start += len(rows)
        if not rows or start >= total_num:
            break

    return products


def collect_all_products() -> List[dict]:
    """合并主辅数据源并按销售起始日倒序排列。"""
    bocwm_url_map: Dict[str, str] = {}
    bocwm_items: List[dict] = []
    try:
        bocwm_url_map, bocwm_items = fetch_bocwm_raising_products()
        print(f"[数据源 1/2] 中银理财官网募集期接口成功返回 {len(bocwm_items)} 款个人产品。")
    except Exception as exc:
        print(f"[警告] 中银理财官网辅助接口暂不可用，继续使用中行总表接口: {exc}", file=sys.stderr)

    eboc_items = fetch_eboc_personal_products(bocwm_url_map)
    print(f"[数据源 2/2] 中国银行官方理财查询平台成功返回 {len(eboc_items)} 款在售个人产品。")

    merged: OrderedDict[str, dict] = OrderedDict()
    for item in eboc_items:
        merged[item["code"]] = item
    for item in bocwm_items:
        if item["code"] not in merged:
            merged[item["code"]] = item

    all_items = list(merged.values())
    all_items.sort(key=lambda x: (x.get("sort_date") or "0000-00-00", x["code"]), reverse=True)
    return all_items


def get_max_lockup_days() -> int:
    raw = os.getenv("MAX_LOCKUP_DAYS", "").strip()
    if raw == "":
        return DEFAULT_MAX_LOCKUP_DAYS
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_MAX_LOCKUP_DAYS


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if raw == "":
        return default
    return raw in ("1", "true", "yes", "on")


def apply_user_filters(products: List[dict]) -> List[dict]:
    """应用筛选规则（默认：公募 + 锁定期/最短持有期 ≤ 30 天）。"""
    max_lockup_days = get_max_lockup_days()
    only_public = _env_bool("ONLY_PUBLIC", DEFAULT_ONLY_PUBLIC)
    only_cny = _env_bool("ONLY_CNY", False)
    only_boc_self = _env_bool("ONLY_BOC_SELF", False)
    max_risk_env = os.getenv("MAX_RISK_LEVEL", "").strip().upper()
    max_risk_rank = RISK_RANK_MAP.get(max_risk_env, 99) if max_risk_env else 99

    kw_include = [k.strip() for k in os.getenv("KEYWORDS_INCLUDE", "").split(",") if k.strip()]
    kw_exclude = [k.strip() for k in os.getenv("KEYWORDS_EXCLUDE", "").split(",") if k.strip()]

    filtered: List[dict] = []
    for p in products:
        if max_lockup_days > 0:
            if p["lockup_days"] is None or p["lockup_days"] > max_lockup_days:
                continue
        if only_public:
            if p["fundraising_type"] != "公募" or p["qualified_only"]:
                continue
            if any(k in p["name"] for k in ["私银", "私人银行", "合格投资者", "机构专属", "对公专属"]):
                continue
        if only_cny and p["currency_raw"] not in ("CNY", "RMB"):
            continue
        if only_boc_self and not p["is_boc_self"]:
            continue
        if p["risk_rank"] > max_risk_rank:
            continue
        searchable = f"{p['name']} {p['issuer']} {p['code']}"
        if kw_include and not any(k in searchable for k in kw_include):
            continue
        if kw_exclude and any(k in searchable for k in kw_exclude):
            continue
        filtered.append(p)
    return filtered


def group_share_classes(products: List[dict]) -> List[dict]:
    """将同一只产品的 A/B/C 等多份额合并为一张展示卡片，避免同一产品刷屏。"""
    grouped: OrderedDict[Tuple[str, str, str], dict] = OrderedDict()
    for p in products:
        key = (p["name"], p["issuer_short"], p["sale_start"])
        if key not in grouped:
            entry = dict(p)
            entry["codes"] = [p["code"]]
            entry["benchmarks"] = [p["benchmark"]] if p["benchmark"] else []
            grouped[key] = entry
        else:
            existing = grouped[key]
            if p["code"] not in existing["codes"]:
                existing["codes"].append(p["code"])
            if p["benchmark"] and p["benchmark"] not in existing["benchmarks"]:
                existing["benchmarks"].append(p["benchmark"])
            if not existing.get("detail_url") and p.get("detail_url"):
                existing["detail_url"] = p["detail_url"]
    return list(grouped.values())


def _build_filter_desc() -> str:
    parts: List[str] = []
    if _env_bool("ONLY_PUBLIC", DEFAULT_ONLY_PUBLIC):
        parts.append("公募理财")
    max_lockup = get_max_lockup_days()
    if max_lockup > 0:
        parts.append(f"锁定期/最短持有期 ≤ {max_lockup} 天")
    if _env_bool("ONLY_CNY", False):
        parts.append("仅人民币")
    if _env_bool("ONLY_BOC_SELF", False):
        parts.append("仅中银自营")
    return " · ".join(parts) if parts else "全部个人理财"


def render_wechat_markdown(
    products: List[dict],
    is_initial: bool = False,
    is_test: bool = False,
    is_hourly_digest: bool = False,
    total_matching_count: int = 0,
) -> Tuple[str, str]:
    now_str = now_beijing().strftime("%Y-%m-%d %H:%M")
    grouped = group_share_classes(products)
    max_lockup = get_max_lockup_days()
    filter_desc = _build_filter_desc()
    short_tag = f"公募≤{max_lockup}天" if (_env_bool("ONLY_PUBLIC", DEFAULT_ONLY_PUBLIC) and max_lockup > 0) else filter_desc

    self_count = sum(1 for g in grouped if g["is_boc_self"])
    agency_count = len(grouped) - self_count

    if is_initial:
        title = f"🎉 中行理财订阅已启动 [{short_tag}]（最新 {len(grouped)} 款）"
        intro = (
            f"> ⏰ **初始化时间**：{now_str} (北京时间)\n"
            f"> 🔍 **筛选条件**：**{filter_desc}**\n"
            f"> ✅ 已开启每小时定时推送！以下为当前最新上架的 **{len(grouped)}** 款产品（中银自营 {self_count} 款 · 代销 {agency_count} 款）："
        )
    elif is_hourly_digest:
        title = f"⏰ [每小时播报] 中行在售理财 [{short_tag}]（本时新增 0 款）"
        intro = (
            f"> ⏰ **巡检时间**：{now_str} (北京时间)\n"
            f"> 🔍 **筛选条件**：**{filter_desc}**\n"
            f"> 📌 **本小时新发**：**0 款**（当前全行符合条件在售共 **{total_matching_count}** 个份额，以下为您播报最新上架的前 **{len(grouped)}** 款）："
        )
    elif is_test:
        title = f"🔔 [即时播报] 中行在售理财 [{short_tag}] 最新 {len(grouped)} 款"
        intro = (
            f"> ⏰ **播报时间**：{now_str} (北京时间)\n"
            f"> 🔍 **筛选条件**：**{filter_desc}**\n"
            f"> 📌 当前全行符合条件在售共 **{total_matching_count or len(products)}** 个份额，以下展示最新上架的前 **{len(grouped)}** 款："
        )
    else:
        title = f"📢 [发现新品] 中行新上 {len(grouped)} 款理财 [{short_tag}]"
        intro = (
            f"> ⏰ **发现时间**：{now_str} (北京时间)\n"
            f"> 🔍 **筛选条件**：**{filter_desc}**\n"
            f"> 🆕 本小时新发现 **{len(grouped)}** 款符合条件的新上架产品（共 {len(products)} 个份额：中银自营 {self_count} 款 · 合作代销 {agency_count} 款）："
        )

    cards: List[str] = [intro]
    for idx, g in enumerate(grouped, start=1):
        tag = "🔴 中银自营" if g["is_boc_self"] else f"🔵 中行代销 · {g['issuer_short']}"
        private_badge = " · `私募/合格投资者`" if (g["fundraising_type"] == "私募" or g["qualified_only"]) else ""
        codes_str = " / ".join(f"`{c}`" for c in g["codes"])
        bench_str = " / ".join(g["benchmarks"]) if g["benchmarks"] else "以说明书/实时七日年化为准"

        sale_period = g["sale_start"] or "新发认购募集期"
        if g["sale_end"] and g["sale_end"] < "2090-01-01":
            sale_period = f"{sale_period} 至 {g['sale_end']}"

        lines = [
            f"### {idx}. {g['name']}",
            f"- **类型机构**：{tag}{private_badge}",
            f"- **锁定期限**：**{g['lockup_label']}**（{g['term_display']}）",
            f"- **业绩基准**：{bench_str}",
            f"- **风险与起点**：{g['risk_label']} ｜ {g['min_amount']} ｜ {g['currency_label']}",
            f"- **开售日期**：{sale_period}",
            f"- **产品代码**：{codes_str}",
        ]
        if g.get("detail_url"):
            lines.append(f"- **官方链接**：[查看中银理财产品详情]({g['detail_url']})")
        cards.append("\n".join(lines))

    footer = (
        f"💡 **购买/核验指引**：打开 **中国银行手机银行 App → 理财** 搜索上方产品代码即可查阅说明书与认购，"
        f"或访问 [中国银行投资理财产品查询平台]({EBOC_PORTAL_URL})。\n"
        f"*（理财非存款，产品有风险，投资须谨慎）*"
    )
    cards.append(footer)
    return title, "\n---\n".join(cards)


def render_target_date_markdown(
    target_date: str,
    matched_filtered: List[dict],
    matched_other: List[dict],
) -> Tuple[str, str]:
    """按指定开售日期生成专项检索报告卡片。"""
    now_str = now_beijing().strftime("%Y-%m-%d %H:%M")
    max_lockup = get_max_lockup_days()
    grouped_ok = group_share_classes(matched_filtered)
    grouped_other = group_share_classes(matched_other)

    total_found = len(grouped_ok) + len(grouped_other)
    title = f"🔎 中行 {target_date} 新发理财检索（共 {total_found} 款，≤{max_lockup}天 {len(grouped_ok)} 款）"

    intro_lines = [
        f"> ⏰ **检索时间**：{now_str} (北京时间)",
        f"> 📅 **目标开售日**：**{target_date}**",
        f"> 📊 **检索结果**：当日新开售共 **{total_found}** 款个人理财；其中符合 **≤{max_lockup}天** 短期筛选条件 **{len(grouped_ok)}** 款，超期产品 **{len(grouped_other)}** 款。",
    ]
    if not grouped_ok:
        intro_lines.append(
            "> 💡 *提示：银行工作日新发短期理财通常在上午 08:30–09:30 集中挂网，后续整点巡检一旦发现将自动为您推送。*"
        )

    sections: List[str] = ["\n".join(intro_lines)]

    def _format_group_list(groups: List[dict], section_header: str) -> str:
        out = [f"## {section_header}"]
        for idx, g in enumerate(groups, start=1):
            tag = "🔴 中银自营" if g["is_boc_self"] else f"🔵 中行代销 · {g['issuer_short']}"
            private_badge = " · `私募/合格投资者`" if (g["fundraising_type"] == "私募" or g["qualified_only"]) else ""
            codes_str = " / ".join(f"`{c}`" for c in g["codes"])
            bench_str = " / ".join(g["benchmarks"]) if g["benchmarks"] else "以说明书/实时七日年化为准"
            sale_period = g["sale_start"] or target_date
            if g["sale_end"] and g["sale_end"] < "2090-01-01":
                sale_period = f"{sale_period} 至 {g['sale_end']}"
            block = [
                f"### {idx}. {g['name']}",
                f"- **类型机构**：{tag}{private_badge}",
                f"- **锁定期限**：**{g['lockup_label']}**（{g['term_display']}）",
                f"- **业绩基准**：{bench_str}",
                f"- **风险与起点**：{g['risk_label']} ｜ {g['min_amount']} ｜ {g['currency_label']}",
                f"- **开售日期**：{sale_period}",
                f"- **产品代码**：{codes_str}",
            ]
            if g.get("detail_url"):
                block.append(f"- **官方链接**：[查看中银理财产品详情]({g['detail_url']})")
            out.append("\n".join(block))
        return "\n\n".join(out)

    if grouped_ok:
        sections.append(_format_group_list(grouped_ok, f"✅ 符合 ≤{max_lockup} 天短期产品（{len(grouped_ok)} 款）"))
    if grouped_other:
        sections.append(
            _format_group_list(
                grouped_other,
                f"📋 当日其他期限新发产品参考（{len(grouped_other)} 款，日常自动巡检已过滤）",
            )
        )
    if not grouped_ok and not grouped_other:
        sections.append(f"当前官方接口暂未查询到开售日期为 `{target_date}` 的个人理财产品。")

    footer = (
        f"💡 **购买/核验指引**：打开 **中国银行手机银行 App → 理财** 搜索上方产品代码即可查阅说明书与认购，"
        f"或访问 [中国银行投资理财产品查询平台]({EBOC_PORTAL_URL})。"
    )
    sections.append(footer)
    return title, "\n---\n".join(sections)


def load_state(path: Path) -> dict:
    if not path.exists():
        return {"initialized": False, "updated_at": None, "seen_codes": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data.get("seen_codes"), dict):
            data["seen_codes"] = {}
        return data
    except Exception:
        return {"initialized": False, "updated_at": None, "seen_codes": {}}


def save_state(path: Path, seen_codes: Dict[str, str], active_codes: set[str]) -> None:
    today = now_beijing().date()
    cutoff = (today - dt.timedelta(days=365)).isoformat()

    pruned: Dict[str, str] = {}
    for code in sorted(seen_codes.keys()):
        first_seen = seen_codes[code]
        if code in active_codes or first_seen >= cutoff:
            pruned[code] = first_seen

    payload = {
        "initialized": True,
        "updated_at": now_beijing().isoformat(timespec="seconds"),
        "total_tracked": len(pruned),
        "seen_codes": pruned,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_github_output(should_commit: bool, new_count: int) -> None:
    gh_out = os.getenv("GITHUB_OUTPUT", "").strip()
    if not gh_out:
        return
    with open(gh_out, "a", encoding="utf-8") as f:
        f.write(f"should_commit={'true' if should_commit else 'false'}\n")
        f.write(f"new_count={new_count}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="中国银行新上理财产品自动订阅监控")
    parser.add_argument(
        "--state-file",
        default=str(Path(__file__).resolve().parent.parent / "data" / "seen_products.json"),
        help="已记录产品代码状态文件路径",
    )
    parser.add_argument("--dry-run", action="store_true", help="仅抓取并生成预览，不发送推送也不修改状态文件")
    parser.add_argument("--force-test-push", action="store_true", help="强制推送最新上架产品以测试微信通道")
    parser.add_argument("--target-date", default="", help="按指定开售日期(YYYY-MM-DD)专项检索并推送报告")
    parser.add_argument("--preview-count", type=int, default=8, help="首次初始化或强制测试时展示的最新产品数量")
    parser.add_argument("--preview-out", default="", help="将生成的 Markdown 消息另存到指定文件以便预览")
    args = parser.parse_args()

    state_path = Path(args.state_file)
    state = load_state(state_path)
    seen_codes: Dict[str, str] = dict(state.get("seen_codes") or {})
    initialized: bool = bool(state.get("initialized"))

    all_products = collect_all_products()
    filtered_products = apply_user_filters(all_products)
    active_codes = {p["code"] for p in all_products}
    today_str = now_beijing().date().isoformat()
    max_lockup = get_max_lockup_days()

    print(
        f"[统计] 全量在售个人理财 {len(all_products)} 款，"
        f"符合当前筛选条件(最大锁定期={max_lockup if max_lockup > 0 else '不限'}天) {len(filtered_products)} 款。"
    )

    target_date = args.target_date.strip()
    if target_date:
        date_all = [p for p in all_products if p.get("sale_start") == target_date]
        filtered_codes = {p["code"] for p in filtered_products}
        date_ok = [p for p in date_all if p["code"] in filtered_codes]
        date_other = [p for p in date_all if p["code"] not in filtered_codes]
        print(
            f"[按日检索] 目标日期 {target_date}: 共找到 {len(date_all)} 个份额 "
            f"(符合筛选 {len(date_ok)} 个，其他期限 {len(date_other)} 个)。"
        )
        title, md_body = render_target_date_markdown(target_date, date_ok, date_other)
        if args.dry_run:
            print("\n================ 按日检索推送预览 (DRY RUN) ================")
            print(f"标题: {title}\n")
            print(md_body)
            print("============================================================")
            write_github_output(should_commit=False, new_count=0)
            return 0

        channels = get_configured_channels()
        if not channels:
            print("[错误] 未检测到任何微信推送配置！", file=sys.stderr)
            write_github_output(should_commit=False, new_count=0)
            return 1

        print(f"[推送中] 正在通过 {', '.join(channels)} 发送 {target_date} 专项检索通知...")
        successes, errors = dispatch_wechat_notification(title, md_body)
        for msg in successes:
            print(f"  ✓ {msg}")
        for err in errors:
            print(f"  ✗ {err}", file=sys.stderr)
        write_github_output(should_commit=False, new_count=0)
        return 0 if successes else 1

    is_initial_run = not initialized
    new_products = [p for p in filtered_products if p["code"] not in seen_codes]
    always_push_hourly = _env_bool("ALWAYS_PUSH_HOURLY", DEFAULT_ALWAYS_PUSH_HOURLY)

    push_items: List[dict] = []
    is_test_mode = False
    is_hourly_digest = False
    if is_initial_run:
        grouped_preview = group_share_classes(filtered_products)[: args.preview_count]
        preview_codes = {c for g in grouped_preview for c in g["codes"]}
        push_items = [p for p in filtered_products if p["code"] in preview_codes]
        print(f"[初始化] 首次运行，已捕获 {len(all_products)} 款存量产品作为基线，将推送最新 {len(grouped_preview)} 款预览。")
    elif new_products:
        push_items = new_products
        print(f"[发现新品] 检测到 {len(new_products)} 个符合条件的全新产品份额上架！")
    elif args.force_test_push or always_push_hourly:
        is_test_mode = bool(args.force_test_push)
        is_hourly_digest = not is_test_mode
        grouped_preview = group_share_classes(filtered_products)[: args.preview_count]
        preview_codes = {c for g in grouped_preview for c in g["codes"]}
        push_items = [p for p in filtered_products if p["code"] in preview_codes]
        mode_str = "手动即时播报" if is_test_mode else "每小时常驻播报"
        print(f"[{mode_str}] 当前无新增产品，按配置推送最新 {len(grouped_preview)} 款符合条件的产品。")
    else:
        print("[无新增] 本小时内未发现符合筛选条件的新上架个人理财产品，无需打扰。")
        unrecorded_all = [p for p in all_products if p["code"] not in seen_codes]
        if unrecorded_all:
            for p in unrecorded_all:
                seen_codes[p["code"]] = today_str
            save_state(state_path, seen_codes, active_codes)
            write_github_output(should_commit=True, new_count=len(unrecorded_all))
        else:
            write_github_output(should_commit=False, new_count=0)
        return 0

    title, md_body = render_wechat_markdown(
        push_items,
        is_initial=is_initial_run,
        is_test=is_test_mode,
        is_hourly_digest=is_hourly_digest,
        total_matching_count=len(filtered_products),
    )

    if args.preview_out:
        out_path = Path(args.preview_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(f"# {title}\n\n{md_body}\n", encoding="utf-8")
        print(f"[预览保存] 已写入 {out_path}")

    if args.dry_run:
        print("\n================ 微信推送预览 (DRY RUN) ================")
        print(f"标题: {title}\n")
        print(md_body)
        print("========================================================")
        write_github_output(should_commit=False, new_count=len(new_products))
        return 0

    channels = get_configured_channels()
    if not channels:
        print(
            "[错误] 未检测到任何微信推送配置！请在环境变量或 GitHub Secrets 中至少配置以下任一方案：\n"
            "  - WXPUSHER_SPT                      (WxPusher 极简推送 SPT_xxx)\n"
            "  - WXPUSHER_APP_TOKEN + WXPUSHER_UIDS (WxPusher 标准应用推送)\n"
            "  - WXPUSH_URL + WXPUSH_TOKEN         (开源自建 wxpush / Cloudflare Worker)\n"
            "  - PUSHPLUS_TOKEN                    (PushPlus 微信推送)\n"
            "  - SERVERCHAN_SENDKEY                (Server酱 微信推送)\n"
            "  - WECOM_WEBHOOK_URL                 (企业微信群机器人 Webhook)",
            file=sys.stderr,
        )
        write_github_output(should_commit=False, new_count=0)
        return 1

    print(f"[推送中] 正在通过 {', '.join(channels)} 发送微信通知...")
    successes, errors = dispatch_wechat_notification(title, md_body)
    for msg in successes:
        print(f"  ✓ {msg}")
    for err in errors:
        print(f"  ✗ {err}", file=sys.stderr)

    if not successes:
        print("[错误] 所有已配置的微信推送渠道均发送失败，本次不更新已读状态以便下次重试。", file=sys.stderr)
        write_github_output(should_commit=False, new_count=0)
        return 1

    state_changed = False
    unrecorded_all = [p for p in all_products if p["code"] not in seen_codes]
    if is_initial_run or unrecorded_all:
        for p in unrecorded_all:
            seen_codes[p["code"]] = today_str
            state_changed = True
        save_state(state_path, seen_codes, active_codes)
        print(f"[状态更新] 已保存 {len(seen_codes)} 条产品记录至 {state_path}")

    write_github_output(should_commit=state_changed, new_count=len(new_products))
    return 0


if __name__ == "__main__":
    sys.exit(main())
