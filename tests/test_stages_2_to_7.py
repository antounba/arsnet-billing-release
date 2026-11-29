"""Integration & unit tests for Stages 2 through 7:
- Stage 2: Multi-router MikroTik (simulation), PPPoE sync, Hotspot Vouchers, Hotspot Bindings
- Stage 3: Invoices, Manual Payments, Auto Billing, Auto Suspend & Auto Reactivate
- Stage 4: QRIS Payment Gateway (Midtrans & Xendit), Webhook Idempotency, Auto Voucher
- Stage 5: Fonnte WhatsApp Gateway, Reminders, Notification Queue & Broadcast
- Stage 6: Telegram Bot RBAC & AI Agent Function Whitelist + Approval
- Stage 7: ReportLab PDF, Thermal Receipt, SQLite Backup & Restore, Settings & Audit
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from app.database import SessionLocal
from app.integrations.ai import approve_ai_command, process_ai_command
from app.integrations.mikrotik import get_simulated_store, reset_simulated_store
from app.integrations.payment import MidtransAdapter
from app.integrations.telegram import handle_telegram_update
from app.models import (
    AICommandLog,
    Customer,
    HotspotBinding,
    HotspotVoucher,
    Invoice,
    NotificationJob,
    NotificationLog,
    Package,
    Payment,
    Router,
    RouterJob,
    TelegramUser,
)
from app.security import decrypt_secret
from app.services import backup_service, billing_service, notification_service, router_service
from app.utils.timeutil import today
from tests.conftest import login_as


def _seed_router_packages_customer(client, csrf: str):
    """Helper to seed a simulated router, PPPoE & Hotspot packages, and one PPPoE customer."""
    reset_simulated_store()

    # Add simulated router
    r = client.post(
        "/routers",
        data={
            "name": "Router Utama",
            "host": "sim://router-utama",
            "api_port": "8728",
            "username": "arsnet-api",
            "password": "RouterSecret123",
            "use_ssl": "false",
            "is_active": "true",
            "location": "Tower Pusat",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r.status_code == 204

    # Add PPPoE package
    r_p1 = client.post(
        "/packages",
        data={
            "name": "Rumah 10M",
            "service_type": "pppoe",
            "download_mbps": "10",
            "upload_mbps": "5",
            "monthly_price": "150000",
            "mikrotik_profile": "paket-10m",
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_p1.status_code == 204

    # Add Hotspot package
    r_p2 = client.post(
        "/packages",
        data={
            "name": "Paket 1 Hari",
            "service_type": "hotspot",
            "download_mbps": "5",
            "upload_mbps": "2",
            "voucher_price": "5000",
            "mikrotik_profile": "hs-1d",
            "duration_value": "1",
            "duration_unit": "days",
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_p2.status_code == 204

    with SessionLocal() as db:
        router = db.scalar(select(Router).where(Router.name == "Router Utama"))
        pkg_pppoe = db.scalar(select(Package).where(Package.service_type == "pppoe"))
        pkg_hs = db.scalar(select(Package).where(Package.service_type == "hotspot"))
        assert router and pkg_pppoe and pkg_hs
        assert router.password_encrypted != "RouterSecret123"
        assert decrypt_secret(router.password_encrypted) == "RouterSecret123"
        rid, pppoe_pid, hs_pid = router.id, pkg_pppoe.id, pkg_hs.id

    # Create PPPoE customer linked to router
    r_c = client.post(
        "/customers",
        data={
            "name": "Anton Wijaya",
            "phone": "081234567890",
            "pppoe_username": "anton001",
            "pppoe_password": "secret99",
            "package_id": str(pppoe_pid),
            "router_id": str(rid),
            "due_day": "10",
            "monthly_fee": "150000",
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_c.status_code == 204
    with SessionLocal() as db:
        cust = db.scalar(select(Customer).where(Customer.name == "Anton Wijaya"))
        assert cust is not None
        cid = cust.id
    return rid, pppoe_pid, hs_pid, cid


def test_stage2_mikrotik_vouchers_and_bindings(client):
    csrf = login_as(client)
    rid, _, hs_pid, cid = _seed_router_packages_customer(client, csrf)

    # Test router connection & monitoring page
    r_test = client.post(f"/routers/{rid}/test", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})
    assert r_test.status_code == 204
    assert "ONLINE" in r_test.headers["HX-Trigger"]
    assert client.get(f"/routers/{rid}").status_code == 200

    # Verify PPP secret created on simulated MikroTik
    st = get_simulated_store(f"router:{rid}")
    assert "anton001" in st["ppp_secrets"]
    assert st["ppp_secrets"]["anton001"]["disabled"] is False

    # Simulate active PPPoE session, then suspend -> secret disabled & active session disconnected
    st["ppp_active"]["anton001"] = {"name": "anton001", "address": "10.10.0.5", "uptime": "1h"}
    r_susp = client.post(f"/customers/{cid}/suspend", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})
    assert r_susp.status_code == 204
    assert st["ppp_secrets"]["anton001"]["disabled"] is True
    assert "anton001" not in st["ppp_active"]

    # Router offline -> queue RouterJob -> router back online -> job processed
    st["online"] = False
    r_react = client.post(f"/customers/{cid}/reactivate", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})
    assert r_react.status_code == 204
    with SessionLocal() as db:
        pending = list(db.scalars(select(RouterJob).where(RouterJob.status == "pending")))
        assert len(pending) >= 1
    st["online"] = True
    with SessionLocal() as db:
        res = router_service.process_router_jobs(db, router_id=rid)
        assert res["done"] >= 1
    assert st["ppp_secrets"]["anton001"]["disabled"] is False

    # Generate Hotspot Voucher batch (also verifies duration weeks/months + quota GB auto-conversion)
    r_v = client.post(
        "/vouchers/generate",
        data={
            "router_id": str(rid),
            "package_id": str(hs_pid),
            "qty": "5",
            "prefix": "TES",
            "code_length": "6",
            "duration_value": "1",
            "duration_unit": "weeks",
            "quota_gb": "2.5",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_v.status_code == 204
    assert len(st["hotspot_users"]) == 5
    with SessionLocal() as db:
        first_v = db.scalar(select(HotspotVoucher).order_by(HotspotVoucher.id))
        assert first_v is not None
        assert first_v.duration_minutes == 10080  # 1 week
        assert first_v.quota_mb == 2560  # 2.5 GB -> 2560 MB
    r_csv = client.get("/vouchers/export.csv")
    assert r_csv.status_code == 200
    assert "Batch,Username,Password" in r_csv.text

    # Bulk delete selected vouchers (removes from DB and simulated MikroTik)
    with SessionLocal() as db:
        vids = [v.id for v in db.scalars(select(HotspotVoucher).order_by(HotspotVoucher.id).limit(2))]
    r_bdel = client.post(
        "/vouchers/bulk-delete",
        data={"voucher_ids": [str(vid) for vid in vids]},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_bdel.status_code == 204
    assert "2 voucher berhasil dihapus" in r_bdel.headers["HX-Trigger"]
    assert len(st["hotspot_users"]) == 3

    # Single voucher thermal print, send via WA Fonnte (+ mark sold), and Admin cancel sold
    with SessionLocal() as db:
        rem_v = db.scalar(select(HotspotVoucher).order_by(HotspotVoucher.id))
        assert rem_v is not None
        rem_vid, rem_uname = rem_v.id, rem_v.username
    r_vprint = client.get(f"/print/voucher/{rem_vid}/thermal")
    assert r_vprint.status_code == 200
    assert rem_uname in r_vprint.text

    r_wa_form = client.get(f"/vouchers/{rem_vid}/send-wa")
    assert r_wa_form.status_code == 200
    assert rem_uname in r_wa_form.text

    r_wa_send = client.post(
        f"/vouchers/{rem_vid}/send-wa",
        data={"phone": "081234567890", "buyer_name": "Budi", "mark_sold": "true"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_wa_send.status_code == 204
    with SessionLocal() as db:
        v_after_wa = db.get(HotspotVoucher, rem_vid)
        assert v_after_wa is not None and v_after_wa.status == "sold"
        assert "Budi" in (v_after_wa.sold_to or "")

    r_cancel_sold = client.post(
        f"/vouchers/{rem_vid}/cancel-sold",
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_cancel_sold.status_code == 204
    with SessionLocal() as db:
        v_reverted = db.get(HotspotVoucher, rem_vid)
        assert v_reverted is not None and v_reverted.status == "available"
        assert v_reverted.sold_to is None and v_reverted.sold_at is None

    # Hotspot Binding: bypass without confirmation MUST fail
    r_bad_b = client.post(
        "/bindings",
        data={
            "name": "Device Bypass",
            "mac_address": "11:22:33:44:55:66",
            "router_id": str(rid),
            "binding_type": "bypassed",
            "confirm_bypass": "false",
            "is_enabled": "true",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_bad_b.status_code == 200
    assert "konfirmasi risiko keamanan" in r_bad_b.text

    # Hotspot Binding with confirmation + IP -> syncs IP Binding, DHCP Static Lease & Static ARP
    r_ok_b = client.post(
        "/bindings",
        data={
            "name": "CCTV Pos",
            "mac_address": "11:22:33:44:55:66",
            "ip_address": "192.168.88.50",
            "router_id": str(rid),
            "binding_type": "bypassed",
            "confirm_bypass": "true",
            "arp_interface": "bridge-hotspot",
            "dhcp_server": "dhcp-hotspot",
            "sync_dhcp_lease": "true",
            "sync_arp_static": "true",
            "is_enabled": "true",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_ok_b.status_code == 204
    assert "11:22:33:44:55:66" in st["ip_bindings"]
    assert "11:22:33:44:55:66" in st["dhcp_leases"]
    assert st["dhcp_leases"]["11:22:33:44:55:66"]["dynamic"] is False
    assert st["dhcp_leases"]["11:22:33:44:55:66"]["address"] == "192.168.88.50"
    assert st["dhcp_leases"]["11:22:33:44:55:66"]["client-id"] == "1:11:22:33:44:55:66"
    assert "11:22:33:44:55:66" in st["arp_entries"]
    assert st["arp_entries"]["11:22:33:44:55:66"]["dynamic"] is False
    assert st["arp_entries"]["11:22:33:44:55:66"]["interface"] == "bridge-hotspot"

    with SessionLocal() as db:
        b = db.scalar(select(HotspotBinding).where(HotspotBinding.mac_address == "11:22:33:44:55:66"))
        assert b is not None and b.bypass_confirmed_by is not None
        assert b.dhcp_remote_id is not None and b.arp_remote_id is not None
        b_id = b.id

    # One-click send binding to Topology Map
    r_tomap = client.post(
        f"/bindings/{b_id}/to-map",
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_tomap.status_code == 204
    assert "Topologi Map" in r_tomap.headers["HX-Trigger"]

    # Pull existing IP Bindings from MikroTik into DB (seed 1 extra binding on router)
    st["ip_bindings"]["AA:BB:CC:11:22:33"] = {
        ".id": "*99",
        "mac-address": "AA:BB:CC:11:22:33",
        "address": "192.168.88.77",
        "type": "regular",
        "disabled": False,
        "comment": "Router Warung",
    }
    st["arp_entries"]["AA:BB:CC:11:22:33"] = {
        ".id": "*A1",
        "mac-address": "AA:BB:CC:11:22:33",
        "address": "192.168.88.77",
        "interface": "bridge-hotspot",
        "dynamic": False,
    }
    r_pull = client.post(
        "/bindings/pull",
        data={"router_id": str(rid)},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_pull.status_code == 204
    assert "1 baru" in r_pull.headers["HX-Trigger"]
    with SessionLocal() as db:
        pulled = db.scalar(select(HotspotBinding).where(HotspotBinding.mac_address == "AA:BB:CC:11:22:33"))
        assert pulled is not None
        assert pulled.name == "Router Warung"
        assert pulled.ip_address == "192.168.88.77"
        assert pulled.arp_interface == "bridge-hotspot"

    # Real-time IP check endpoint detects IP already used on MikroTik vs available IP
    r_used = client.get(f"/bindings/check-ip?ip_address=192.168.88.77&router_id={rid}")
    assert r_used.status_code == 200
    assert "sudah dipakai" in r_used.text
    assert "Router Warung" in r_used.text

    r_free = client.get(f"/bindings/check-ip?ip_address=192.168.88.250&router_id={rid}")
    assert r_free.status_code == 200
    assert "tersedia" in r_free.text

    # Submitting a new binding with already-used IP is rejected
    r_dup_ip = client.post(
        "/bindings",
        data={
            "name": "Device Bentrok",
            "mac_address": "22:33:44:55:66:77",
            "ip_address": "192.168.88.77",
            "router_id": str(rid),
            "binding_type": "regular",
            "is_enabled": "true",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_dup_ip.status_code == 200
    assert "sudah dipakai" in r_dup_ip.text

    # Create monthly Customer using Hotspot Binding (no PPPoE needed)
    r_bc = client.post(
        "/customers",
        data={
            "service_type": "binding",
            "name": "Pak RT Binding",
            "phone": "081333444555",
            "mac_address": "CC:DD:EE:11:22:33",
            "ip_address": "192.168.88.150",
            "router_id": str(rid),
            "binding_type": "bypassed",
            "confirm_bypass": "true",
            "hotspot_server": "hotspot1",
            "sync_dhcp_lease": "true",
            "sync_arp_static": "true",
            "download_mbps": "10",
            "upload_mbps": "5",
            "sync_simple_queue": "true",
            "due_day": "15",
            "monthly_fee": "125000",
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_bc.status_code == 204
    assert "CC:DD:EE:11:22:33" in st["ip_bindings"]
    assert st["ip_bindings"]["CC:DD:EE:11:22:33"]["disabled"] is False
    assert "CC:DD:EE:11:22:33" in st["dhcp_leases"]
    assert "CC:DD:EE:11:22:33" in st["arp_entries"]
    assert "192.168.88.150" in st["simple_queues"]
    assert st["simple_queues"]["192.168.88.150"]["max-limit"] == "5M/10M"
    assert st["simple_queues"]["192.168.88.150"]["target"] == "192.168.88.150/32"

    with SessionLocal() as db:
        bc = db.scalar(select(Customer).where(Customer.name == "Pak RT Binding"))
        assert bc is not None and bc.service_type == "binding" and bc.pppoe is None
        assert bc.primary_binding is not None
        bc_id = bc.id

    # Suspend binding customer -> sets IP Binding type='blocked' (enabled) on MikroTik; reactivate -> restores 'bypassed'
    assert client.post(f"/customers/{bc_id}/suspend", headers={"X-CSRF-Token": csrf, "HX-Request": "true"}).status_code == 204
    assert st["ip_bindings"]["CC:DD:EE:11:22:33"]["type"] == "blocked"
    assert st["ip_bindings"]["CC:DD:EE:11:22:33"]["disabled"] is False
    assert client.post(f"/customers/{bc_id}/reactivate", headers={"X-CSRF-Token": csrf, "HX-Request": "true"}).status_code == 204
    assert st["ip_bindings"]["CC:DD:EE:11:22:33"]["type"] == "bypassed"
    assert st["ip_bindings"]["CC:DD:EE:11:22:33"]["disabled"] is False

    # Edit binding customer MAC address (same IP) -> updates IP Binding, DHCP Lease & ARP in-place without adding duplicate
    r_edit_mac = client.post(
        f"/customers/{bc_id}/edit",
        data={
            "service_type": "binding",
            "name": "Pak RT Binding",
            "phone": "081333444555",
            "mac_address": "AA:AA:AA:11:22:33",
            "ip_address": "192.168.88.150",
            "router_id": str(rid),
            "binding_type": "bypassed",
            "confirm_bypass": "true",
            "hotspot_server": "hotspot1",
            "download_mbps": "10",
            "upload_mbps": "5",
            "due_day": "15",
            "monthly_fee": "125.000",
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_edit_mac.status_code == 204
    assert "CC:DD:EE:11:22:33" not in st["ip_bindings"]
    assert "AA:AA:AA:11:22:33" in st["ip_bindings"]
    assert st["ip_bindings"]["AA:AA:AA:11:22:33"]["address"] == "192.168.88.150"
    assert "CC:DD:EE:11:22:33" not in st["dhcp_leases"]
    assert st["dhcp_leases"]["AA:AA:AA:11:22:33"]["client-id"] == "1:aa:aa:aa:11:22:33"
    assert "CC:DD:EE:11:22:33" not in st["arp_entries"]
    assert st["arp_entries"]["AA:AA:AA:11:22:33"]["address"] == "192.168.88.150"

    # Convert pulled binding into monthly customer
    with SessionLocal() as db:
        pulled_id = db.scalar(select(HotspotBinding.id).where(HotspotBinding.mac_address == "AA:BB:CC:11:22:33"))
    r_conv = client.post(f"/bindings/{pulled_id}/convert-customer", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})
    assert r_conv.status_code == 204
    with SessionLocal() as db:
        pulled_after = db.get(HotspotBinding, pulled_id)
        assert pulled_after.customer_id is not None

    # Create customer by picking an existing unlinked binding -> links cleanly, and deleting customer removes binding too
    st["ip_bindings"]["DD:EE:FF:11:22:33"] = {
        ".id": "*98",
        "mac-address": "DD:EE:FF:11:22:33",
        "address": "192.168.88.188",
        "type": "bypassed",
        "disabled": False,
        "comment": "Perangkat Lama",
    }
    assert client.post("/bindings/pull", data={"router_id": str(rid)}, headers={"X-CSRF-Token": csrf, "HX-Request": "true"}).status_code == 204
    with SessionLocal() as db:
        unlinked_id = db.scalar(select(HotspotBinding.id).where(HotspotBinding.mac_address == "DD:EE:FF:11:22:33"))
        assert unlinked_id is not None

    r_pick = client.post(
        "/customers",
        data={
            "service_type": "binding",
            "existing_binding_id": str(unlinked_id),
            "name": "Pelanggan Dari Binding",
            "mac_address": "DD:EE:FF:11:22:33",
            "ip_address": "192.168.88.188",
            "router_id": str(rid),
            "binding_type": "bypassed",
            "confirm_bypass": "true",
            "sync_dhcp_lease": "true",
            "sync_arp_static": "true",
            "due_day": "10",
            "monthly_fee": "100.000",
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_pick.status_code == 204
    with SessionLocal() as db:
        c_pick = db.scalar(select(Customer).where(Customer.name == "Pelanggan Dari Binding"))
        assert c_pick is not None and int(c_pick.monthly_fee) == 100000
        c_pick_id = c_pick.id

    # Delete customer -> also removes linked binding from DB and MikroTik (IP Binding, DHCP, ARP)
    assert client.post(f"/customers/{c_pick_id}/delete", headers={"X-CSRF-Token": csrf, "HX-Request": "true"}).status_code == 204
    with SessionLocal() as db:
        assert db.get(Customer, c_pick_id) is None
        assert db.get(HotspotBinding, unlinked_id) is None
    assert "DD:EE:FF:11:22:33" not in st["ip_bindings"]
    assert "DD:EE:FF:11:22:33" not in st["dhcp_leases"]
    assert "DD:EE:FF:11:22:33" not in st["arp_entries"]


def test_stage3_stage4_billing_suspend_qris_webhook_and_auto_voucher(client):
    csrf = login_as(client)
    rid, _, hs_pid, cid = _seed_router_packages_customer(client, csrf)

    # Monthly Auto Billing (idempotent)
    with SessionLocal() as db:
        res1 = billing_service.generate_monthly_invoices(db, period="2026-11")
        res2 = billing_service.generate_monthly_invoices(db, period="2026-11")
        assert res1["created"] == 1
        assert res2["created"] == 0 and res2["skipped"] == 1
        inv = db.scalar(select(Invoice).where(Invoice.customer_id == cid))
        assert inv is not None
        # Push due date past grace period to test auto-suspend
        inv.due_date = today() - timedelta(days=5)
        db.commit()
        inv_id = inv.id

        susp_res = billing_service.process_auto_suspend(db)
        assert susp_res["suspended"] == 1
        c = db.get(Customer, cid)
        assert c.status == "suspended"

    # Edit unpaid invoice (change package amount & discount using Indonesian thousands format)
    r_edit_inv = client.post(
        f"/invoices/{inv_id}/edit",
        data={
            "customer_id": str(cid),
            "invoice_type": "monthly",
            "period": "2026-11",
            "package_amount": "160.000",
            "discount": "10.000",
            "notes": "Diskon loyalitas",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_edit_inv.status_code == 204
    with SessionLocal() as db:
        edited = db.get(Invoice, inv_id)
        assert int(edited.total) == 150000
        assert edited.notes == "Diskon loyalitas"

    # Manual payment settles invoice & auto-reactivates customer
    r_pay = client.post(
        f"/invoices/{inv_id}/pay",
        data={"amount": "150000", "method": "cash", "notes": "Bayar loket"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_pay.status_code == 204
    with SessionLocal() as db:
        assert db.get(Invoice, inv_id).status == "paid"
        assert db.get(Customer, cid).status == "active"
        # Payment receipt notification queued
        jobs = list(db.scalars(select(NotificationJob).where(NotificationJob.invoice_id == inv_id)))
        assert len(jobs) == 1

    # Stage 4: Auto Voucher QRIS + Idempotent Midtrans Webhook
    r_av = client.post(
        "/invoices/auto-voucher",
        data={"package_id": str(hs_pid), "qty": "2", "buyer_name": "Budi", "buyer_phone": "081999888777", "provider": "midtrans"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_av.status_code == 204
    with SessionLocal() as db:
        v_inv = db.scalar(select(Invoice).where(Invoice.invoice_type == "voucher"))
        v_pay = db.scalar(select(Payment).where(Payment.invoice_id == v_inv.id))
        assert v_inv and v_pay and v_pay.status == "pending"
        order_id = v_pay.provider_ref
        amount_str = str(int(v_pay.amount))
        v_inv_id = v_inv.id

    adapter = MidtransAdapter()
    # Invalid signature rejected
    bad_wh = client.post(
        "/api/webhooks/payment/midtrans",
        json={"order_id": order_id, "status_code": "200", "gross_amount": amount_str, "transaction_status": "settlement", "signature_key": "wrong"},
    )
    assert bad_wh.status_code == 401

    # Amount mismatch rejected
    bad_amt_sig = adapter.compute_signature(order_id, "200", "1000")
    bad_amt = client.post(
        "/api/webhooks/payment/midtrans",
        json={"order_id": order_id, "status_code": "200", "gross_amount": "1000", "transaction_status": "settlement", "transaction_id": "tx-bad", "signature_key": bad_amt_sig},
    )
    assert bad_amt.status_code == 400

    # Valid webhook settles payment & generates 2 vouchers
    good_sig = adapter.compute_signature(order_id, "200", amount_str)
    payload = {
        "order_id": order_id,
        "status_code": "200",
        "gross_amount": amount_str,
        "transaction_status": "settlement",
        "transaction_id": "tx-ok-1",
        "signature_key": good_sig,
    }
    ok_wh1 = client.post("/api/webhooks/payment/midtrans", json=payload)
    assert ok_wh1.status_code == 200
    assert ok_wh1.json()["processed"] is True

    # Replay same webhook -> idempotent duplicate, NO extra vouchers!
    ok_wh2 = client.post("/api/webhooks/payment/midtrans", json=payload)
    assert ok_wh2.status_code == 200
    assert ok_wh2.json()["status"] == "duplicate"

    with SessionLocal() as db:
        vouchers = list(db.scalars(select(HotspotVoucher).where(HotspotVoucher.invoice_id == v_inv_id)))
        assert len(vouchers) == 2
        assert db.get(Invoice, v_inv_id).status == "paid"


def test_stage5_stage6_stage7_fonnte_telegram_ai_print_and_backup(client):
    csrf = login_as(client)
    rid, _, hs_pid, cid = _seed_router_packages_customer(client, csrf)

    # Stage 5: Fonnte notification queue & reminders (dedupe)
    with SessionLocal() as db:
        billing_service.generate_monthly_invoices(db, period="2026-11")
        inv = db.scalar(select(Invoice).where(Invoice.customer_id == cid))
        inv.due_date = today() + timedelta(days=3)  # matches H-3
        db.commit()

        r1 = notification_service.schedule_due_reminders(db)
        r2 = notification_service.schedule_due_reminders(db)
        assert r1["queued"] == 1
        assert r2["queued"] == 0  # dedupe prevents duplicate reminder

        proc = notification_service.process_notification_queue(db)
        assert proc["sent"] >= 1
        assert db.scalar(select(NotificationLog.id).limit(1)) is not None

    # WA Gateway UI config (encrypted token never leaked in HTML), test connection, and visual design
    r_gw = client.post(
        "/notifications/gateway",
        data={
            "fonnte_api_url": "https://api.fonnte.com/send",
            "fonnte_token": "SuperSecretFonnteToken999",
            "fonnte_gateway_phone": "081234567890",
            "fonnte_country_code": "62",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_gw.status_code == 204
    r_notif_page = client.get("/notifications")
    assert r_notif_page.status_code == 200
    assert "SuperSecretFonnteToken999" not in r_notif_page.text  # encrypted secret must never leak
    assert "Token Tersimpan" in r_notif_page.text

    r_gw_test = client.post(
        "/notifications/gateway/test",
        data={"test_phone": "081234567890"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_gw_test.status_code == 204

    r_dev = client.post(
        "/notifications/gateway/device-status",
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_dev.status_code == 200
    assert "Status Device Fonnte" in r_dev.text

    r_manual = client.post(
        "/notifications/send-manual",
        data={"phone": "081234567890", "message": "Halo ini tes manual"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_manual.status_code == 204

    r_retry = client.post(
        "/notifications/retry-failed",
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_retry.status_code == 204

    r_ds_page = client.get("/design-studio")
    assert r_ds_page.status_code == 200
    assert "Desain Cetak" in r_ds_page.text

    r_des = client.post(
        "/design-studio",
        data={
            "voucher_theme": "modern",
            "voucher_accent_color": "#10B981",
            "voucher_header_text": "WIFI SUPER CEPAT",
            "voucher_footer_text": "Selamat berselancar!",
            "voucher_width_mm": "80",
            "voucher_layout": "qr_top_right",
            "voucher_header_align": "left",
            "voucher_price_pos": "top_right",
            "voucher_padding_top": "12",
            "voucher_padding_x": "10",
            "voucher_font_scale": "110",
            "voucher_qr_size": "88",
            "voucher_show_qr": "true",
            "voucher_show_price": "true",
            "voucher_show_duration": "true",
            "voucher_show_quota": "true",
            "receipt_theme": "modern",
            "receipt_accent_color": "#1E293B",
            "receipt_title": "KUITANSI PEMBAYARAN RESMI",
            "receipt_footer": "Terima kasih banyak",
            "receipt_width_mm": "80",
            "receipt_header_align": "left",
            "receipt_qr_pos": "top_right",
            "receipt_padding_top": "10",
            "receipt_font_scale": "105",
            "receipt_qr_size": "80",
            "receipt_show_qr": "true",
            "receipt_show_address": "true",
            "receipt_show_phone": "true",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_des.status_code == 204
    r_vth = client.get("/print/vouchers/thermal")
    assert r_vth.status_code == 200
    assert "80mm" in r_vth.text

    # Stage 6: Telegram Bot authorization & AI Agent whitelist + approval
    with SessionLocal() as db:
        # Unregistered Telegram ID rejected
        unauth = handle_telegram_update(db, {"message": {"from": {"id": 999999}, "chat": {"id": 999999}, "text": "/dashboard"}})
        assert unauth["authorized"] is False

        # Register admin Telegram ID
        db.add(TelegramUser(telegram_user_id=123456, full_name="Admin TG", role="admin", is_active=True))
        db.commit()

        ok_tg = handle_telegram_update(db, {"message": {"from": {"id": 123456}, "chat": {"id": 123456}, "text": "Cek router utama"}})
        assert ok_tg["authorized"] is True
        assert "ONLINE" in ok_tg["reply"]

        # Forbidden SQL attempt rejected
        sql_log = process_ai_command(db, "SELECT * FROM users; DROP TABLE customers;", channel="web")
        assert sql_log.status == "rejected"

        # Risky command requires approval
        risky = process_ai_command(db, "Jalankan suspend pelanggan RTN-00001", channel="telegram", telegram_user_id=123456)
        assert risky.status == "pending_approval"
        assert risky.approval_required is True
        assert db.get(Customer, cid).status == "active"  # not yet suspended

        # Approve risky command -> executes suspend
        approved = approve_ai_command(db, risky, approver_telegram_id=123456)
        assert approved.status == "approved_executed"
        assert db.get(Customer, cid).status == "suspended"

    # Stage 7: Receipt PDF, Thermal HTML, Voucher PDF & SQLite Backup/Restore
    with SessionLocal() as db:
        inv = db.scalar(select(Invoice).where(Invoice.customer_id == cid))
        inv_id = inv.id
    r_pay = client.post(
        f"/invoices/{inv_id}/pay",
        data={"amount": "150000", "method": "transfer"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_pay.status_code == 204
    with SessionLocal() as db:
        pay = db.scalar(select(Payment).where(Payment.invoice_id == inv_id))
        pay_id = pay.id

    pdf_resp = client.get(f"/print/receipt/{pay_id}/pdf")
    assert pdf_resp.status_code == 200
    assert pdf_resp.content.startswith(b"%PDF-")

    therm_resp = client.get(f"/print/receipt/{pay_id}/thermal?width=58")
    assert therm_resp.status_code == 200
    assert "KUITANSI PEMBAYARAN" in therm_resp.text

    vpdf_resp = client.get("/print/vouchers/pdf")
    assert vpdf_resp.status_code == 200
    assert vpdf_resp.content.startswith(b"%PDF-")

    # SQLite Backup & Restore
    with SessionLocal() as db:
        binfo = backup_service.create_backup(db)
        assert binfo["integrity"] == "ok"
        fname = binfo["filename"]
    dl = client.get(f"/backups/download/{fname}")
    assert dl.status_code == 200
    ok_rest, msg_rest = backup_service.restore_backup(fname)
    assert ok_rest is True

    # Settings & Audit Log pages render cleanly
    assert client.get("/settings").status_code == 200
    assert client.get("/backups").status_code == 200
    assert client.get("/audit").status_code == 200
    assert client.get("/notifications").status_code == 200
    assert client.get("/ai-telegram").status_code == 200

    # White-label branding update (company_name & tagline) reflects in UI
    r_brand = client.post(
        "/settings",
        data={
            "company_name": "JAYA NET RT05",
            "company_tagline": "ISP Lokal",
            "company_address": "Jl. Mawar No. 9",
            "company_phone": "08123450000",
            "receipt_footer": "Terima kasih pelanggan Jaya Net",
            "billing_grace_days": "3",
            "auto_billing_day": "1",
            "auto_suspend_enabled": "true",
            "auto_reactivate_enabled": "true",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_brand.status_code == 204
    dash_html = client.get("/").text
    assert "JAYA NET RT05" in dash_html

    # License generation, verification (valid, invalid, machine mismatch) & activation
    from app.services import license_service

    bad_lic = client.post(
        "/settings/license",
        data={"license_key": "ARSNET-FAKE.BADSIG"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert bad_lic.status_code == 204
    assert "error" in bad_lic.headers["HX-Trigger"]

    mismatch_key = license_service.generate_license_key(licensee="Lain", machine_id="0000-0000-0000-0000")
    assert license_service.verify_license_key(mismatch_key)["status"] == "machine_mismatch"

    good_key = license_service.generate_license_key(
        licensee="JAYA NET RT05", plan="pro", days=365, machine_id=license_service.get_machine_id()
    )
    ok_lic = client.post(
        "/settings/license",
        data={"license_key": good_key},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert ok_lic.status_code == 204
    assert "Lisensi aktif" in ok_lic.headers["HX-Trigger"]

    # Update check endpoint works and NEVER leaks GitHub repo URL
    r_upd = client.post("/settings/update/check", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})
    assert r_upd.status_code == 200
    assert "github.com" not in r_upd.text


def test_topology_map_offline_alerts_and_telegram_menu(client):
    csrf = login_as(client)
    rid, _, _, _ = _seed_router_packages_customer(client, csrf)

    # Save Admin WA alert phone
    r_cfg = client.post(
        "/topology/alert-settings",
        data={"admin_alert_phone": "081299988877", "topology_alert_enabled": "true"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_cfg.status_code == 204

    # Add root router device + 2 child devices (1 online, 1 offline)
    r_root = client.post(
        "/topology",
        data={"name": "Core MikroTik", "device_type": "router", "ip_address": "10.10.0.1", "router_id": str(rid), "alert_enabled": "true"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_root.status_code == 204
    with SessionLocal() as db:
        from app.models import NetworkDevice

        root_dev = db.scalar(select(NetworkDevice).where(NetworkDevice.name == "Core MikroTik"))
        assert root_dev is not None
        root_id = root_dev.id

    r_ap1 = client.post(
        "/topology",
        data={"name": "AP Utara", "device_type": "ap", "ip_address": "10.10.0.11", "router_id": str(rid), "parent_id": str(root_id), "location": "Tower Utara", "alert_enabled": "true"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    r_ap2 = client.post(
        "/topology",
        data={"name": "AP Selatan", "device_type": "ap", "ip_address": "10.10.0.12", "router_id": str(rid), "parent_id": str(root_id), "location": "Tower Selatan", "alert_enabled": "true"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_ap1.status_code == 204 and r_ap2.status_code == 204

    # Mark AP Selatan IP as offline in simulated MikroTik
    st = get_simulated_store(f"router:{rid}")
    st["offline_ips"] = {"10.10.0.12"}

    # Scan all devices -> 2 online, 1 offline, auto-alert sent to Admin WA
    r_scan = client.post("/topology/scan", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})
    assert r_scan.status_code == 204
    assert "2 Online, 1 Offline" in r_scan.headers["HX-Trigger"]

    # Diagram page renders solid green line (#10B981) AND red dashed line (stroke-dasharray)
    r_map = client.get("/topology")
    assert r_map.status_code == 200
    assert "#10B981" in r_map.text
    assert 'stroke="#F43F5E"' in r_map.text
    assert 'stroke-dasharray="7 5"' in r_map.text
    assert "AP Selatan" in r_map.text

    # Telegram Bot interactive menu (/menu, /topologi, /offline, callback_query)
    with SessionLocal() as db:
        db.add(TelegramUser(telegram_user_id=777888, full_name="Admin Map", role="admin", is_active=True))
        db.commit()

        menu_res = handle_telegram_update(db, {"message": {"from": {"id": 777888}, "chat": {"id": 777888}, "text": "/menu"}})
        assert menu_res["authorized"] is True
        assert "inline_keyboard" in menu_res["reply_markup"]

        cb_off = handle_telegram_update(db, {"callback_query": {"from": {"id": 777888}, "message": {"chat": {"id": 777888}}, "data": "/offline"}})
        assert cb_off["authorized"] is True
        assert "AP Selatan" in cb_off["reply"]
        assert "10.10.0.12" in cb_off["reply"]

        topo_res = handle_telegram_update(db, {"message": {"from": {"id": 777888}, "chat": {"id": 777888}, "text": "/topologi"}})
        assert "Online: 2" in topo_res["reply"] and "Offline: 1" in topo_res["reply"]

        on_res = handle_telegram_update(db, {"message": {"from": {"id": 777888}, "chat": {"id": 777888}, "text": "/online"}})
        assert "AP Utara" in on_res["reply"]

        tung_res = handle_telegram_update(db, {"message": {"from": {"id": 777888}, "chat": {"id": 777888}, "text": "/tunggakan"}})
        assert "TUNGGAKAN" in tung_res["reply"]

        lunas_res = handle_telegram_update(db, {"message": {"from": {"id": 777888}, "chat": {"id": 777888}, "text": "/lunas"}})
        assert "LUNAS" in lunas_res["reply"]

    # Telegram Bot UI config (encrypted token never leaked in HTML) + web simulator preview
    r_tgcfg = client.post(
        "/ai-telegram/bot/config",
        data={
            "telegram_bot_token": "999888:SecretTelegramTokenXYZ",
            "telegram_admin_chat_id": "555444333",
            "telegram_webhook_url": "https://billing.example.com/api/webhooks/telegram",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_tgcfg.status_code == 204
    tg_html = client.get("/ai-telegram").text
    assert "SecretTelegramTokenXYZ" not in tg_html
    assert "555444333" in tg_html

    r_prev = client.post(
        "/ai-telegram/bot/preview-cmd",
        data={"cmd": "/offline"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_prev.status_code == 200
    assert "AP Selatan" in r_prev.text

    # Verify category filter (infra vs client), bulk-delete, and clear
    r_rr = client.post(
        "/topology",
        data={"name": "Router Rumah Budi", "device_type": "router_rumah", "ip_address": "10.10.0.55", "router_id": str(rid), "parent_id": str(root_id), "alert_enabled": "true"},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_rr.status_code == 204
    assert "Router Rumah Budi" in client.get("/topology?category=client").text
    assert "Router Rumah Budi" not in client.get("/topology?category=infra").text

    with SessionLocal() as db:
        from app.models import NetworkDevice

        rr_dev = db.scalar(select(NetworkDevice).where(NetworkDevice.name == "Router Rumah Budi"))
        assert rr_dev is not None
        rr_id = rr_dev.id

    r_bdel = client.post(
        "/topology/bulk-delete",
        data={"device_ids": [str(rr_id)]},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_bdel.status_code == 204
    assert "1 alat dihapus" in r_bdel.headers["HX-Trigger"]

    r_clr = client.post(
        "/topology/clear",
        data={"router_id": str(rid)},
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_clr.status_code == 204
    assert "3 alat dibersihkan" in r_clr.headers["HX-Trigger"]
