from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .config import Settings
from .journal import EventJournal, JournalError
from .plans import PlanStore
from .signal_layer import dashboard_signal_payload


ROLES = [
    ("SPOTTER", "发现员"),
    ("RESEARCHER", "研究员"),
    ("CHALLENGER", "质疑员"),
    ("RISK MANAGER", "风控"),
    ("ORDER OPERATOR", "下单员"),
    ("RECORDER", "记录员"),
]


def _number(value: Any) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return None
    return float(value)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _fixture(event: dict[str, Any]) -> bool:
    payload = event.get("payload") or {}
    return (
        payload.get("data_classification") == "SYNTHETIC_FIXTURE_ONLY"
        or str(payload.get("source_url") or "").startswith("fixture://")
        or "SYNTHETIC_FIXTURE_ONLY" in str(payload.get("source") or "")
        or "SYNTHETIC_FIXTURE_ONLY" in str(payload.get("label") or "")
    )


def _trade_ledger(events: list[dict[str, Any]], settings: Settings) -> dict[str, Any]:
    accepted: list[dict[str, Any]] = []
    skipped_fixtures = 0
    for event in events:
        if event.get("event_type") not in {"paper_result", "paper_trade_result"}:
            continue
        if _fixture(event):
            skipped_fixtures += 1
            continue
        payload = event.get("payload") or {}
        before_fees = _number(payload.get("realized_pnl_before_fees_usdc"))
        fee = _number(payload.get("fee_debit_usdc"))
        explicit_net = _number(payload.get("net_pnl_usdc"))
        if before_fees is not None and fee is not None:
            net = before_fees - fee
        elif explicit_net is not None:
            net = explicit_net
            fee = fee or 0.0
            before_fees = net + fee
        else:
            # Unknown or incomplete result schemas are not guessed into performance metrics.
            continue
        accepted.append({
            "timestamp_utc": event.get("timestamp_utc"),
            "net_pnl_usdc": net,
            "realized_pnl_before_fees_usdc": before_fees,
            "fee_debit_usdc": fee,
            "event_id": event.get("event_id"),
        })

    balance = settings.paper_starting_balance_usdc
    curve = [{"timestamp_utc": accepted[0]["timestamp_utc"] if accepted else None, "balance_usdc": round(balance, 6), "label": "starting paper balance"}]
    total_before_fees = 0.0
    fees = 0.0
    wins = losses = breakeven = 0
    for item in accepted:
        total_before_fees += item["realized_pnl_before_fees_usdc"]
        fees += item["fee_debit_usdc"]
        balance += item["net_pnl_usdc"]
        if item["net_pnl_usdc"] > 0:
            wins += 1
        elif item["net_pnl_usdc"] < 0:
            losses += 1
        else:
            breakeven += 1
        curve.append({"timestamp_utc": item["timestamp_utc"], "balance_usdc": round(balance, 6), "label": "journaled paper result"})
    closed = len(accepted)
    return {
        "starting_balance_usdc": settings.paper_starting_balance_usdc,
        "balance_usdc": round(balance, 6),
        "total_pnl_usdc": round(total_before_fees - fees, 6),
        "realized_pnl_before_fees_usdc": round(total_before_fees, 6),
        "fees_usdc": round(fees, 6),
        "closed_paper_trades": closed,
        "wins": wins,
        "losses": losses,
        "breakeven": breakeven,
        "win_rate_pct": round(wins / closed * 100.0, 2) if closed else None,
        "balance_curve": curve,
        "fixture_results_excluded": skipped_fixtures,
        "calculation_source": "append-only paper_result/paper_trade_result journal entries only",
        "missing_results_assumed_zero": False,
        "missing_results_excluded_from_metrics": True,
        "is_real_money": False,
    }


def _role_statuses(events: list[dict[str, Any]], journal_ok: bool, now_utc: str) -> list[dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for event in events:
        role = str(event.get("role") or "").upper()
        if role in {name for name, _ in ROLES}:
            latest[role] = event
    now = datetime.fromisoformat(now_utc.replace("Z", "+00:00"))
    output = []
    for role, label in ROLES:
        event = latest.get(role)
        payload = (event or {}).get("payload") or {}
        event_type = (event or {}).get("event_type")
        if role == "SPOTTER":
            status = "观察中" if event_type in {"market_observation", "spotter_signal"} else "等待行情"
            detail = "公共行情读取" if event else "尚无行情事件"
            if event:
                observed = payload.get("observed_at_utc") or event.get("timestamp_utc")
                try:
                    age = (now - datetime.fromisoformat(str(observed).replace("Z", "+00:00"))).total_seconds()
                    if age > 120:
                        status = "数据较旧"
                    detail = f"最近事件 {event_type} · {max(0, int(age))} 秒前"
                except (TypeError, ValueError):
                    detail = f"最近事件 {event_type}"
        elif role == "RESEARCHER":
            status = str(payload.get("status") or "已记录") if event_type == "research_thesis" else "等待候选"
            detail = f"最近事件 {event_type}" if event else "尚无研究记录"
        elif role == "CHALLENGER":
            status = str(payload.get("decision") or "已记录") if event_type == "challenge_decision" else "等待质疑"
            detail = f"最近事件 {event_type}" if event else "尚无质疑记录"
        elif role == "RISK MANAGER":
            status = str(payload.get("decision") or "已记录") if event_type == "risk_decision" else "等待风控"
            detail = f"最近事件 {event_type}" if event else "尚无风控记录"
        elif role == "ORDER OPERATOR":
            state = payload.get("to_state") if event_type == "plan_state_transition" else None
            status = str(state or "预览锁定")
            detail = "仅限纸面预览；没有真实下单器" if not event else f"最近事件 {event_type} · 本地模拟"
        else:
            status = "日志正常" if journal_ok else "日志异常"
            detail = f"最近事件 {event_type}" if event else "等待首条日志"
        output.append({
            "role": role,
            "label_zh": label,
            "status": status,
            "detail": detail,
            "latest_event_type": event_type,
            "latest_at_utc": (event or {}).get("timestamp_utc"),
            "handler_model": "本地隔离处理器；按日志刷新，非常驻后台进程",
        })
    return output


def _activity_summary(event: dict[str, Any]) -> str:
    payload = event.get("payload") or {}
    kind = event.get("event_type")
    if kind == "market_observation":
        return f"观察 {payload.get('ticker_display_only') or '未命名代币'} · mint {payload.get('mint')} · 报告池流动性 ${payload.get('pool_liquidity_usd') or 0}"
    if kind == "spotter_signal":
        return f"信号 {payload.get('signal_id')} · 触发项 {', '.join(payload.get('trigger_types') or [])}"
    if kind == "research_thesis":
        return f"研究状态 {payload.get('status')} · {(payload.get('thesis') or '')[:180]}"
    if kind == "challenge_decision":
        return f"质疑结论 {payload.get('decision')} · 未通过 {', '.join(payload.get('failed_checks') or [])}"
    if kind == "risk_decision":
        return f"风控 {payload.get('decision')} · 纸面限额 ${payload.get('paper_plan_size_usdc') or 0}"
    if kind == "plan_state_transition":
        return f"计划 {payload.get('plan_id')}：{payload.get('from_state') or '—'} → {payload.get('to_state')} · {payload.get('reason') or ''}"
    if kind == "pause_control":
        return f"交易台{'已暂停' if payload.get('paused') else '已恢复'} · {payload.get('reason') or ''}"
    if kind == "reconciliation_check":
        return f"本地对账 {payload.get('paper_submission_id')} · 不重发，状态 {payload.get('state_remains')}"
    if kind in {"paper_result", "paper_trade_result"}:
        return (
            f"纸面结算（非真实成交）· 净盈亏 {payload.get('net_pnl_usdc', '未知')} USDC"
            f" · 费用 {payload.get('fee_debit_usdc', '未知')} USDC"
        )
    if kind == "signal_scan":
        return f"信号扫描 · 池 {payload.get('pools_scanned', 0)} · 通过 {payload.get('pools_passed_age_liquidity', 0)} · 入围 {payload.get('shortlist_count', 0)}"
    if kind == "signal_score":
        return f"信号评分 {payload.get('ticker_display_only') or '未命名代币'} · {payload.get('score')} / 100 · CHALLENGER {payload.get('challenger_decision')}"
    if kind == "paper_position_opened":
        return f"纸面模拟仓建立 · mint {payload.get('mint')} · 扣款 {payload.get('entry_debit_usdc')} USDC"
    if kind == "paper_position_closed":
        return f"纸面模拟仓退出 · {payload.get('exit_reason')} · 净盈亏 {payload.get('net_pnl_usdc')} USDC"
    return str(payload.get("reason") or payload.get("status") or kind or "事件已记录")[:240]


def build_dashboard_payload(journal: EventJournal, settings: Settings | None = None, *, now_utc: str | None = None) -> dict[str, Any]:
    settings = settings or Settings()
    settings.validate()
    events = journal.read_events()
    integrity = journal.verify()
    store_status = PlanStore(journal, settings).status(now_utc=now_utc)
    refreshed = now_utc or _utc_now()
    metrics = _trade_ledger(events, settings)
    last_market_event = next((event for event in reversed(events) if event.get("event_type") == "market_observation"), None)
    market_payload = (last_market_event or {}).get("payload") or {}
    market = {
        "source": market_payload.get("source") or "DexScreener public API",
        "source_url": market_payload.get("source_url"),
        "timestamp_kind": market_payload.get("timestamp_kind") or "No market observation recorded",
        "observed_at_utc": market_payload.get("observed_at_utc"),
        "mint": market_payload.get("mint"),
        "pool_address": market_payload.get("pool_address"),
        "ticker_display_only": market_payload.get("ticker_display_only"),
        "reported_pool_liquidity_usd": market_payload.get("pool_liquidity_usd"),
        "data_classification": "SYNTHETIC_FIXTURE_ONLY" if _fixture(last_market_event or {}) else "PUBLIC_MARKET_OBSERVATION" if last_market_event else "NO_DATA",
        "executable_depth_verified": False,
    }
    activity = []
    for event in reversed(events[-40:]):
        activity.append({
            "sequence": event.get("sequence"),
            "timestamp_utc": event.get("timestamp_utc"),
            "role": event.get("role"),
            "event_type": event.get("event_type"),
            "summary": _activity_summary(event),
            "data_classification": "SYNTHETIC_FIXTURE_ONLY" if _fixture(event) else "JOURNAL_EVENT",
        })
    return {
        "status": "ok",
        "refreshed_at_utc": refreshed,
        "auto_refresh_seconds": 5,
        "read_only": True,
        "execution_enabled": False,
        "real_money": False,
        "journal_integrity": integrity,
        "desk": store_status,
        "performance": metrics,
        "roles": _role_statuses(events, integrity.get("ok") is True, refreshed),
        "market": market,
        "signals": dashboard_signal_payload(events, settings=settings),
        "activity": activity,
        "data_notice": "指标只按日志中完整的纸面结算结果计算；合成夹具不计入；缺失结果不估算。看板的自动刷新只读本地日志，不拉取市场。",
    }


class _DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve_dashboard(journal: EventJournal, host: str = "127.0.0.1", port: int = 8765, *, settings: Settings | None = None) -> None:
    settings = settings or Settings()
    settings.validate()
    html_path = Path(__file__).resolve().parent.parent / "dashboard" / "index.html"
    if not html_path.is_file():
        raise FileNotFoundError(f"dashboard asset missing: {html_path}")
    html = html_path.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == "/":
                self._send(200, html, "text/html; charset=utf-8")
                return
            if path == "/api/dashboard":
                try:
                    data = build_dashboard_payload(journal, settings)
                    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
                    self._send(200, body, "application/json; charset=utf-8")
                except (JournalError, ValueError, OSError) as exc:
                    body = json.dumps({"status": "error", "error": str(exc), "read_only": True}, ensure_ascii=False).encode("utf-8")
                    self._send(503, body, "application/json; charset=utf-8")
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")

        def do_POST(self) -> None:
            self._send(405, b"read-only dashboard", "text/plain; charset=utf-8")

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = _DashboardServer((host, port), Handler)
    print(json.dumps({"dashboard_url": f"http://{host}:{server.server_port}/", "mode": "read-only paper dashboard", "refresh_seconds": 5, "journal": str(journal.path)}, ensure_ascii=False), flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
