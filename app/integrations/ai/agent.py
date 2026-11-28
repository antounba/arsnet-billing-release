"""AI Agent with strict function-calling whitelist, risk approval, and audit logging.

Never executes arbitrary SQL or shell commands.
Risky actions (suspend, mass_suspend, delete_customer, delete_voucher, router_config)
always require explicit admin approval before execution.
"""
from __future__ import annotations

import json
import re
from typing import Any

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AICommandLog, Customer, Invoice, Package, PPPoECustomer, Router, User
from app.schemas.hotspot import VoucherBatchForm
from app.services import billing_service, customer_service, dashboard_service, notification_service, router_service, voucher_service
from app.templating import rupiah
from app.utils.timeutil import now

SAFE_FUNCTIONS = {
    "get_dashboard_summary",
    "get_revenue_today",
    "get_unpaid_customers",
    "check_router",
    "search_customer",
    "list_offline_customers",
    "check_invoice_status",
    "generate_vouchers",
    "send_reminders",
    "run_backup",
}

RISKY_FUNCTIONS = {
    "suspend_customer",
    "reactivate_customer",
    "mass_suspend",
    "delete_customer",
    "delete_voucher",
}

WHITELIST_FUNCTIONS = SAFE_FUNCTIONS | RISKY_FUNCTIONS


def _llm_configured() -> bool:
    s = get_settings()
    return bool(s.llm_api_base and s.llm_api_key) and not s.is_testing


def _parse_intent_rule_based(text: str) -> tuple[str | None, dict[str, Any]]:
    """Deterministic Indonesian/English intent parser for whitelisted admin commands."""
    t = text.strip()
    low = t.lower()

    # Forbidden / dangerous attempts -> reject safely
    if any(kw in low for kw in ("select ", "drop table", "delete from", "rm -rf", "os.system", "firewall", "ganti password router")):
        return None, {"reason": "Perintah tidak diizinkan oleh kebijakan keamanan AI Agent."}

    if "suspend massal" in low or "nonaktifkan semua" in low:
        return "mass_suspend", {}

    m_susp = re.search(r"suspend\s+(?:pelanggan\s+)?([a-z0-9._-]+)", low)
    if m_susp:
        return "suspend_customer", {"query": m_susp.group(1)}

    m_act = re.search(r"(?:aktifkan|reactivate)\s+(?:pelanggan\s+)?([a-z0-9._-]+)", low)
    if m_act:
        return "reactivate_customer", {"query": m_act.group(1)}

    m_del_c = re.search(r"hapus\s+pelanggan\s+([a-z0-9._-]+)", low)
    if m_del_c:
        return "delete_customer", {"query": m_del_c.group(1)}

    m_del_v = re.search(r"hapus\s+voucher\s+([a-z0-9._-]+)", low)
    if m_del_v:
        return "delete_voucher", {"username": m_del_v.group(1)}

    if "backup" in low:
        return "run_backup", {}

    if "reminder" in low or "pengingat" in low:
        return "send_reminders", {}

    m_vch = re.search(r"(?:buat|generate)\s+(\d+)\s+voucher(?:\s+paket\s+(.+))?", low)
    if m_vch:
        return "generate_vouchers", {
            "qty": min(int(m_vch.group(1)), 200),
            "package_hint": (m_vch.group(2) or "").strip().rstrip("."),
        }

    if "offline" in low:
        return "list_offline_customers", {}

    if "router" in low:
        m_r = re.search(r"router\s+(.+)", low)
        return "check_router", {"name": (m_r.group(1) if m_r else "").strip().rstrip(".")}

    if "pendapatan" in low or "omzet" in low:
        return "get_revenue_today", {}

    if "belum bayar" in low or "belum membayar" in low or "menunggak" in low or "tunggakan" in low:
        return "get_unpaid_customers", {}

    m_inv = re.search(r"(?:invoice|tagihan)\s+([a-z0-9-]+)", low)
    if m_inv:
        return "check_invoice_status", {"query": m_inv.group(1)}

    m_find = re.search(r"(?:cari|cek)\s+(?:pelanggan\s+)?([a-z0-9._@-]+)", low)
    if m_find:
        return "search_customer", {"query": m_find.group(1)}

    if any(w in low for w in ("dashboard", "ringkasan", "statistik", "status sistem")):
        return "get_dashboard_summary", {}

    return None, {}


def _parse_intent_llm(text: str) -> tuple[str | None, dict[str, Any]]:
    """Optional OpenAI-compatible function calling when LLM_API_BASE & LLM_API_KEY are configured."""
    if not _llm_configured():
        return _parse_intent_rule_based(text)
    s = get_settings()
    tools = [
        {
            "type": "function",
            "function": {
                "name": fn,
                "description": f"Execute whitelisted billing function {fn}",
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "name": {"type": "string"}, "qty": {"type": "integer"}, "package_hint": {"type": "string"}}},
            },
        }
        for fn in sorted(WHITELIST_FUNCTIONS)
    ]
    try:
        resp = httpx.post(
            f"{s.llm_api_base}/chat/completions",
            headers={"Authorization": f"Bearer {s.llm_api_key}"},
            json={
                "model": s.llm_model,
                "messages": [
                    {
                        "role": "system",
                        "content": "Kamu adalah AI Agent ARS NET Smart Billing. Hanya pilih fungsi dari daftar whitelist. Jika tidak yakin, jangan panggil fungsi.",
                    },
                    {"role": "user", "content": text},
                ],
                "tools": tools,
                "tool_choice": "auto",
            },
            timeout=15,
        )
        data = resp.json()
        msg = data["choices"][0]["message"]
        if msg.get("tool_calls"):
            call = msg["tool_calls"][0]["function"]
            fn_name = call.get("name")
            args = json.loads(call.get("arguments") or "{}")
            if fn_name in WHITELIST_FUNCTIONS:
                return fn_name, args
    except Exception:
        pass
    return _parse_intent_rule_based(text)


def _find_customer(db: Session, query: str) -> Customer | None:
    q = query.strip()
    like = f"%{q}%"
    return db.scalar(
        select(Customer)
        .outerjoin(PPPoECustomer, PPPoECustomer.customer_id == Customer.id)
        .where(
            or_(
                func.lower(Customer.customer_code) == q.lower(),
                func.lower(PPPoECustomer.username) == q.lower(),
                Customer.name.ilike(like),
            )
        )
        .limit(1)
    )


def _execute_whitelisted(db: Session, fn: str, params: dict[str, Any], user: User | None = None) -> str:
    if fn not in WHITELIST_FUNCTIONS:
        return "Fungsi tidak ada di whitelist."

    if fn == "get_dashboard_summary":
        st = dashboard_service.get_stats(db)
        return (
            f"Ringkasan ARS NET:\n"
            f"- Total Pelanggan: {st['customers_total']} (Aktif: {st['customers_active']}, Suspend: {st['customers_suspended']})\n"
            f"- PPPoE Online/Offline: {st['pppoe_online']}/{st['pppoe_offline']}\n"
            f"- Menunggak: {st['customers_overdue']} pelanggan\n"
            f"- Pendapatan Hari Ini: {rupiah(st['revenue_today'])}\n"
            f"- Pendapatan Bulan Ini: {rupiah(st['revenue_month'])}\n"
            f"- Total Piutang: {rupiah(st['receivables'])}\n"
            f"- Router Online/Offline: {st['routers_online']}/{st['routers_offline']}"
        )

    if fn == "get_revenue_today":
        st = dashboard_service.get_stats(db)
        return f"Pendapatan hari ini: {rupiah(st['revenue_today'])} | Bulan ini: {rupiah(st['revenue_month'])} | Piutang: {rupiah(st['receivables'])}"

    if fn == "get_unpaid_customers":
        st = dashboard_service.get_stats(db)
        open_inv = db.scalar(select(func.count(Invoice.id)).where(Invoice.status.in_(("unpaid", "partial", "overdue")))) or 0
        return f"Terdapat {st['customers_overdue']} pelanggan menunggak dan {open_inv} invoice belum lunas (Total piutang {rupiah(st['receivables'])})."

    if fn == "check_router":
        hint = (params.get("name") or "").strip().lower()
        routers = router_service.list_routers(db)
        if not routers:
            return "Belum ada router yang terdaftar."
        target = next((r for r in routers if hint and hint in r.name.lower()), routers[0])
        ok, info = router_service.test_router_connection(db, target)
        if ok:
            return (
                f"Router {target.name} ({target.host}): ONLINE\n"
                f"RouterOS: {info.get('routeros_version') or '-'} | CPU: {info.get('cpu_load') or 0}% | Uptime: {info.get('uptime') or '-'}"
            )
        return f"Router {target.name} ({target.host}): OFFLINE ({info.get('error', '-')})"

    if fn == "search_customer":
        q = str(params.get("query") or "").strip()
        c = _find_customer(db, q)
        if not c:
            return f"Pelanggan '{q}' tidak ditemukan."
        p = c.pppoe
        return (
            f"Pelanggan {c.customer_code} - {c.name}\n"
            f"Status: {c.status_label} | WA: {c.phone or '-'}\n"
            f"PPPoE: {p.username if p else '-'} ({p.conn_status if p else '-'}) | Paket: {p.package.name if (p and p.package) else '-'}\n"
            f"Tarif: {rupiah(c.monthly_fee)}/bln"
        )

    if fn == "list_offline_customers":
        rows = list(
            db.scalars(
                select(Customer)
                .join(PPPoECustomer, PPPoECustomer.customer_id == Customer.id)
                .where(Customer.status == "active", PPPoECustomer.conn_status == "offline")
                .limit(20)
            )
        )
        if not rows:
            return "Tidak ada pelanggan aktif yang terdeteksi offline."
        lines = [f"- {c.customer_code} {c.name} ({c.pppoe.username})" for c in rows]
        return f"Pelanggan offline ({len(rows)}):\n" + "\n".join(lines)

    if fn == "check_invoice_status":
        q = str(params.get("query") or "").strip()
        inv = db.scalar(select(Invoice).where(Invoice.invoice_number.ilike(f"%{q}%")).limit(1))
        if not inv:
            return f"Invoice '{q}' tidak ditemukan."
        return f"Invoice {inv.invoice_number}: status {inv.status.upper()}, total {rupiah(inv.total)}, dibayar {rupiah(inv.amount_paid)}, tempo {inv.due_date}."

    if fn == "generate_vouchers":
        qty = max(1, min(int(params.get("qty") or 1), 200))
        hint = str(params.get("package_hint") or "").lower()
        pkgs = list(db.scalars(select(Package).where(Package.service_type == "hotspot", Package.status == "active")))
        pkg = next((p for p in pkgs if hint and hint in p.name.lower()), pkgs[0] if pkgs else None)
        router = db.scalar(select(Router).where(Router.is_active.is_(True)).order_by(Router.id).limit(1))
        vform = VoucherBatchForm(
            router_id=router.id if router else None,
            package_id=pkg.id if pkg else None,
            qty=qty,
            prefix="AI",
            hotspot_profile=pkg.mikrotik_profile if pkg else "default",
        )
        batch, created, synced = voucher_service.generate_batch(db, vform, user=user)
        return f"Berhasil membuat {len(created)} voucher (Batch {batch}, profil {vform.hotspot_profile}, {synced} tersinkron ke router)."

    if fn == "send_reminders":
        res = notification_service.schedule_due_reminders(db)
        proc = notification_service.process_notification_queue(db)
        return f"Reminder dijadwalkan: {res['queued']} baru. Antrean terkirim: {proc['sent']}."

    if fn == "run_backup":
        from app.services import backup_service

        info = backup_service.create_backup(db, user=user)
        return f"Backup database berhasil dibuat: {info['filename']} ({info['size_kb']} KB)."

    if fn == "suspend_customer":
        q = str(params.get("query") or "").strip()
        c = _find_customer(db, q)
        if not c:
            return f"Pelanggan '{q}' tidak ditemukan."
        customer_service.suspend_customer(db, c, "Suspend via AI Agent (disetujui admin)", user=user)
        return f"Pelanggan {c.customer_code} ({c.name}) berhasil disuspend."

    if fn == "reactivate_customer":
        q = str(params.get("query") or "").strip()
        c = _find_customer(db, q)
        if not c:
            return f"Pelanggan '{q}' tidak ditemukan."
        customer_service.reactivate_customer(db, c, "Aktivasi via AI Agent (disetujui admin)", user=user)
        return f"Pelanggan {c.customer_code} ({c.name}) berhasil diaktifkan kembali."

    if fn == "mass_suspend":
        res = billing_service.process_auto_suspend(db)
        return f"Auto-suspend massal selesai: {res['suspended']} pelanggan disuspend."

    if fn == "delete_customer":
        q = str(params.get("query") or "").strip()
        c = _find_customer(db, q)
        if not c:
            return f"Pelanggan '{q}' tidak ditemukan."
        code = c.customer_code
        customer_service.delete_customer(db, c, user=user)
        return f"Pelanggan {code} berhasil dihapus."

    if fn == "delete_voucher":
        uname = str(params.get("username") or "").strip()
        from app.models import HotspotVoucher

        v = db.scalar(select(HotspotVoucher).where(func.lower(HotspotVoucher.username) == uname.lower()))
        if not v:
            return f"Voucher '{uname}' tidak ditemukan."
        voucher_service.delete_voucher(db, v, user=user)
        return f"Voucher {uname} berhasil dihapus."

    return "Fungsi tidak dikenali."


def process_ai_command(
    db: Session,
    command_text: str,
    *,
    channel: str = "web",
    user: User | None = None,
    telegram_user_id: int | None = None,
) -> AICommandLog:
    """Parse, validate against whitelist, execute safe commands or hold risky commands for approval."""
    fn, params = _parse_intent_llm(command_text)
    ts = now()

    if fn is None:
        reason = params.get("reason") or "Maaf, saya tidak yakin dengan perintah tersebut sehingga tidak mengeksekusi aksi apa pun."
        entry = AICommandLog(
            channel=channel,
            telegram_user_id=telegram_user_id,
            user_id=user.id if user else None,
            command_text=command_text[:1000],
            function_name=None,
            parameters_json=None,
            result_text=reason,
            status="rejected" if params.get("reason") else "uncertain",
            approval_required=False,
            created_at=ts,
        )
        db.add(entry)
        db.commit()
        return entry

    if fn in RISKY_FUNCTIONS:
        entry = AICommandLog(
            channel=channel,
            telegram_user_id=telegram_user_id,
            user_id=user.id if user else None,
            command_text=command_text[:1000],
            function_name=fn,
            parameters_json=json.dumps(params, ensure_ascii=False),
            result_text=f"Aksi berisiko '{fn}' membutuhkan persetujuan admin sebelum dieksekusi.",
            status="pending_approval",
            approval_required=True,
            created_at=ts,
        )
        db.add(entry)
        db.commit()
        return entry

    try:
        result = _execute_whitelisted(db, fn, params, user=user)
        status = "executed"
    except Exception as exc:
        result = f"Gagal mengeksekusi {fn}: {exc}"
        status = "failed"

    entry = AICommandLog(
        channel=channel,
        telegram_user_id=telegram_user_id,
        user_id=user.id if user else None,
        command_text=command_text[:1000],
        function_name=fn,
        parameters_json=json.dumps(params, ensure_ascii=False),
        result_text=result,
        status=status,
        approval_required=False,
        created_at=ts,
    )
    db.add(entry)
    db.commit()
    return entry


def approve_ai_command(
    db: Session,
    log_entry: AICommandLog,
    *,
    approver_user: User | None = None,
    approver_telegram_id: int | None = None,
) -> AICommandLog:
    if log_entry.status != "pending_approval" or not log_entry.function_name:
        return log_entry
    params = json.loads(log_entry.parameters_json or "{}")
    try:
        result = _execute_whitelisted(db, log_entry.function_name, params, user=approver_user)
        log_entry.status = "approved_executed"
        log_entry.result_text = result
    except Exception as exc:
        log_entry.status = "failed"
        log_entry.result_text = f"Gagal setelah approval: {exc}"
    log_entry.approved_by = approver_telegram_id or (approver_user.id if approver_user else None)
    log_entry.approved_at = now()
    db.commit()
    return log_entry


def reject_ai_command(
    db: Session,
    log_entry: AICommandLog,
    *,
    approver_user: User | None = None,
    approver_telegram_id: int | None = None,
) -> AICommandLog:
    if log_entry.status == "pending_approval":
        log_entry.status = "rejected"
        log_entry.result_text = "Dibatalkan / ditolak oleh admin."
        log_entry.approved_by = approver_telegram_id or (approver_user.id if approver_user else None)
        log_entry.approved_at = now()
        db.commit()
    return log_entry
