#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
中国银行新上理财产品云端订阅监控主程序
数据源：
  1. 主源：中国银行官方「投资理财产品查询平台」接口 (e.boc.cn) —— 覆盖中银理财及全部 22 家代销理财公司
  2. 辅源：中银理财官网在售募集期产品接口 (bocwm.cn) —— 补全官网详情直达链接及刚挂网新品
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


def now_beijing() -> dt.datetime:
    return dt.datetime.now(BEIJING_TZ)


def http_post_json(url: str, payload: dict, extra_headers: Optional[Dict[str, str]] = None, timeout: int = 20, retries: int = 3) -> dict:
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

    # 优先提取对私起购金额，例如 "对公：1.00；对私：1.00" -> "1.00"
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

            risk_label, risk_rank = normalize_risk(row.get("riskLevel"))
            raw_currency = (row.get("currency") or "CNY").strip()
            items.append(
                {
                    "code": code,
                    "name": (row.get("productName") or code).strip(),
                    "issuer": "中银理财有限责任公司",
                    "issuer_short": "中银理财",
                    "is_boc_self": True,
                    "risk_label": risk_label,
                    "risk_rank": risk_rank,
                    "benchmark": "",
                    "currency_raw": "CNY" if raw_currency in ("", "人民币元") else raw_currency,
                    "currency_label": CURRENCY_LABELS.get(raw_currency, raw_currency or "人民币(CNY)"),
                    "min_amount": clean_min_amount(row.get("startsPrice"), raw_currency),
                    "term_display": (row.get("timeLimit") or "认购募集期").strip(),
                    "sale_start": (row.get("releaseDate") or "").strip(),
                    "sale_end": "",
                    "fundraising_type": "公募",
                    "qualified_only": False,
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

            products.append(
                {
                    "code": code,
                    "name": (row.get("productName") or code).strip(),
                    "issuer": issuer,
                    "issuer_short": issuer_short,
                    "is_boc_self": is_boc_self,
                    "risk_label": risk_label,
                    "risk_rank": risk_rank,
                    "benchmark": (row.get("performanceBenchmark") or "").strip(),
                    "currency_raw": curr_raw,
                    "currency_label": curr_label,
                    "min_amount": clean_min_amount(row.get("minimumInvestmentAmount"), curr_raw),
                    "term_display": calc_survival_days(surv_start, surv_end, term_raw),
                    "sale_start": sale_start,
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
    all_items.sort(key=lambda x: (x.get("sale_start") or "0000-00-00", x["code"]), reverse=True)
    return all_items


def apply_user_filters(products: List[dict]) -> List[dict]:
    """支持通过环境变量零代码定制筛选规则（默认不过滤，监控全部个人新发理财）。"""
    only_cny = os.getenv("ONLY_CNY", "").strip().lower() in ("1", "true", "yes")
    only_public = os.getenv("ONLY_PUBLIC", "").strip().lower() in ("1", "true", "yes")
    only_boc_self = os.getenv("ONLY_BOC_SELF", "").strip().lower() in ("1", "true", "yes")
    max_risk_env = os.getenv("MAX_RISK_LEVEL", "").strip().upper()
    max_risk_rank = RISK_RANK_MAP.get(max_risk_env, 99) if max_risk_env else 99

    kw_include = [k.strip() for k in os.getenv("KEYWORDS_INCLUDE", "").split(",") if k.strip()]
    kw_exclude = [k.strip() for k in os.getenv("KEYWORDS_EXCLUDE", "").split(",") if k.strip()]

    filtered: List[dict] = []
    for p in products:
        if only_cny and p["currency_raw"] not in ("CNY", "RMB"):
            continue
        if only_public and (p["fundraising_type"] == "私募" or p["qualified_only"]):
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
    """
    将同一只产品的 A/B/C 等多份额合并为一张展示卡片，避免同一产品刷屏。
    """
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


def render_wechat_markdown(products: List[dict], is_initial: bool = False, is_test: bool = False) -> Tuple[str, str]:
    now_str = now_beijing().strftime("%Y-%m-%d %H:%M")
    grouped = group_share_classes(products)

    self_count = sum(1 for g in grouped if g["is_boc_self"])
    agency_count = len(grouped) - self_count

    if is_initial:
        title = f"🎉 中行理财新品订阅已启动（附最新上架 {len(grouped)} 款预览）"
        intro = (
            f"> ⏰ **初始化时间**：{now_str} (北京时间)\n"
            f"> ✅ 已建立全量基线快照，此后**每小时自动巡检**，一旦中国银行上架新个人理财产品将第一时间推送到微信。\n"
            f"> 📋 以下为当前最新上架/即将开售的 **{len(grouped)}** 款产品预览（中银自营 {self_count} 款 · 代销 {agency_count} 款）："
        )
    elif is_test:
        title = f"🔔 [测试推送] 中国银行最新理财产品一览（{len(grouped)} 款）"
        intro = (
            f"> ⏰ **测试时间**：{now_str} (北京时间)\n"
            f"> 📌 当前微信推送通道工作正常！以下展示最新上架的 **{len(grouped)}** 款个人理财产品："
        )
    else:
        title = f"📢 中国银行新上 {len(grouped)} 款个人理财产品提醒"
        intro = (
            f"> ⏰ **发现时间**：{now_str} (北京时间)\n"
            f"> 🆕 本次巡检新发现 **{len(grouped)}** 款产品（共 {len(products)} 个份额：中银自营 {self_count} 款 · 合作代销 {agency_count} 款）"
        )

    cards: List[str] = [intro]
    for idx, g in enumerate(grouped, start=1):
        tag = "🔴 中银自营" if g["is_boc_self"] else f"🔵 中行代销 · {g['issuer_short']}"
        private_badge = " · `私募/合格投资者`" if (g["fundraising_type"] == "私募" or g["qualified_only"]) else ""
        codes_str = " / ".join(f"`{c}`" for c in g["codes"])
        bench_str = " / ".join(g["benchmarks"]) if g["benchmarks"] else "以产品说明书为准"

        sale_period = g["sale_start"] or "近期上架"
        if g["sale_end"] and g["sale_end"] < "2090-01-01":
            sale_period = f"{sale_period} 至 {g['sale_end']}"

        lines = [
            f"### {idx}. {g['name']}",
            f"- **类型机构**：{tag}{private_badge}",
            f"- **业绩基准**：**{bench_str}**",
            f"- **风险与起点**：{g['risk_label']} ｜ {g['min_amount']} ｜ {g['currency_label']}",
            f"- **期限形态**：{g['term_display']}",
            f"- **认购/销售期**：{sale_period}",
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

    # 保留所有当前仍在售的代码 + 最近 365 天内见过的代码，防止文件无限膨胀且避免接口抖动误报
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

    print(f"[统计] 全量在售个人理财 {len(all_products)} 款，符合当前筛选条件 {len(filtered_products)} 款。")

    is_initial_run = not initialized
    new_products = [p for p in filtered_products if p["code"] not in seen_codes]

    # 决定本次要推送的产品列表
    push_items: List[dict] = []
    is_test_mode = False
    if is_initial_run:
        # 首次初始化：选取最新上架的前 N 款展示（按合并份额后计），避免一次性推送上千条历史存量产品
        grouped_preview = group_share_classes(filtered_products)[: args.preview_count]
        preview_codes = {c for g in grouped_preview for c in g["codes"]}
        push_items = [p for p in filtered_products if p["code"] in preview_codes]
        print(f"[初始化] 首次运行，已捕获 {len(all_products)} 款存量产品作为基线，将推送最新 {len(grouped_preview)} 款预览。")
    elif new_products:
        push_items = new_products
        print(f"[发现新品] 检测到 {len(new_products)} 个全新产品份额上架！")
    elif args.force_test_push:
        is_test_mode = True
        grouped_preview = group_share_classes(filtered_products)[: args.preview_count]
        preview_codes = {c for g in grouped_preview for c in g["codes"]}
        push_items = [p for p in filtered_products if p["code"] in preview_codes]
        print(f"[测试推送] 当前无新增产品，按参数强制推送最新 {len(grouped_preview)} 款产品。")
    else:
        print("[无新增] 本小时内未发现新上架个人理财产品，无需打扰。")
        write_github_output(should_commit=False, new_count=0)
        return 0

    title, md_body = render_wechat_markdown(
        push_items,
        is_initial=is_initial_run,
        is_test=is_test_mode,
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

    # 推送成功后，将全量当前在售及符合条件的新品写入状态文件
    state_changed = False
    if is_initial_run or new_products:
        for p in all_products:
            if p["code"] not in seen_codes:
                seen_codes[p["code"]] = today_str
                state_changed = True
        save_state(state_path, seen_codes, active_codes)
        print(f"[状态更新] 已保存 {len(seen_codes)} 条产品记录至 {state_path}")

    write_github_output(should_commit=state_changed, new_count=len(new_products))
    return 0


if __name__ == "__main__":
    sys.exit(main())
