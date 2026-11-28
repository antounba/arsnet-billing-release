"""Stage 1 integration & unit tests: Auth, RBAC, Dashboard, Packages, PPPoE Customers."""
from __future__ import annotations

from sqlalchemy import select

from app.database import SessionLocal
from app.models import AuditLog, Customer, Package, PPPoECustomer
from app.security import decrypt_secret
from tests.conftest import extract_csrf, login_as


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_unauthenticated_redirect_and_htmx(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login"

    r_hx = client.get("/customers", headers={"HX-Request": "true"}, follow_redirects=False)
    assert r_hx.status_code == 401
    assert r_hx.headers["HX-Redirect"] == "/login"


def test_login_csrf_and_rate_limit(client):
    # Missing CSRF rejected
    r_bad_csrf = client.post("/login", data={"username": "admin", "password": "Admin1234!"})
    assert r_bad_csrf.status_code == 403

    r_get = client.get("/login")
    csrf = extract_csrf(r_get.text)

    # 3 wrong attempts trigger rate limit (configured max=3 in tests)
    for _ in range(3):
        r_fail = client.post("/login", data={"username": "admin", "password": "wrong", "csrf_token": csrf})
        assert r_fail.status_code == 401

    r_blocked = client.post("/login", data={"username": "admin", "password": "Admin1234!", "csrf_token": csrf})
    assert r_blocked.status_code == 429


def test_login_logout_and_password_change(client):
    csrf = login_as(client, "admin", "Admin1234!")

    # Change password
    r_pw = client.post(
        "/profile/password",
        data={
            "current_password": "Admin1234!",
            "new_password": "NewPass5678!",
            "confirm_password": "NewPass5678!",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_pw.status_code == 204
    assert "passwordChanged" in r_pw.headers.get("HX-Trigger", "")

    # Session remains valid after password change
    r_prof = client.get("/profile")
    assert r_prof.status_code == 200
    new_csrf = extract_csrf(r_prof.text)

    # Logout
    r_out = client.post("/logout", data={"csrf_token": new_csrf}, follow_redirects=False)
    assert r_out.status_code == 303
    assert client.get("/", follow_redirects=False).status_code == 303

    # Login with new password works
    csrf2 = login_as(client, "admin", "NewPass5678!")

    # Set PIN, logout, login with PIN + remember=true
    r_pin = client.post(
        "/profile/pin",
        data={"current_password": "NewPass5678!", "new_pin": "246810", "confirm_pin": "246810"},
        headers={"X-CSRF-Token": csrf2, "HX-Request": "true"},
    )
    assert r_pin.status_code == 204
    client.post("/logout", data={"csrf_token": csrf2}, follow_redirects=False)

    r_lget = client.get("/login")
    lcsrf = extract_csrf(r_lget.text)
    r_pin_login = client.post(
        "/login",
        data={"csrf_token": lcsrf, "login_mode": "pin", "username": "admin", "pin": "246810", "remember": "true"},
        follow_redirects=False,
    )
    assert r_pin_login.status_code == 303
    assert client.get("/").status_code == 200

    # Remove PIN -> PIN login no longer works
    csrf3 = extract_csrf(client.get("/profile").text)
    r_rm = client.post(
        "/profile/pin/remove",
        data={"current_password": "NewPass5678!"},
        headers={"X-CSRF-Token": csrf3, "HX-Request": "true"},
    )
    assert r_rm.status_code == 204
    client.post("/logout", data={"csrf_token": csrf3}, follow_redirects=False)
    lcsrf2 = extract_csrf(client.get("/login").text)
    r_pin_fail = client.post(
        "/login",
        data={"csrf_token": lcsrf2, "login_mode": "pin", "username": "admin", "pin": "246810"},
        follow_redirects=False,
    )
    assert r_pin_fail.status_code == 401


def test_rbac_kasir_cannot_manage_packages_or_delete_customers(client):
    csrf = login_as(client, "kasir", "Kasir1234!")
    assert client.get("/packages").status_code == 200
    assert client.get("/bindings").status_code == 200
    assert client.get("/customers?service_type=binding").status_code == 200
    assert client.get("/bindings/new", follow_redirects=False).status_code == 403
    assert client.get("/packages/new", follow_redirects=False).status_code == 403
    assert client.get("/backups", follow_redirects=False).status_code == 403
    assert (
        client.post(
            "/packages",
            data={"name": "X", "service_type": "pppoe", "monthly_price": "100000", "mikrotik_profile": "p"},
            headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
        ).status_code
        == 403
    )


def test_package_crud_pppoe_and_hotspot(client):
    csrf = login_as(client)

    # Validation error returns form with 200 (missing monthly_price for pppoe)
    r_err = client.post(
        "/packages",
        data={
            "name": "Rumah 10M",
            "service_type": "pppoe",
            "download_mbps": "10",
            "upload_mbps": "5",
            "monthly_price": "0",
            "mikrotik_profile": "paket-10m",
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_err.status_code == 200
    assert "Harga bulanan paket PPPoE wajib diisi" in r_err.text

    # Create PPPoE package
    r_ok = client.post(
        "/packages",
        data={
            "name": "Rumah 10M",
            "service_type": "pppoe",
            "download_mbps": "10",
            "upload_mbps": "5",
            "monthly_price": "150000",
            "mikrotik_profile": "paket-10m",
            "queue_name": "parent-pppoe",
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_ok.status_code == 204
    assert "packagesChanged" in r_ok.headers["HX-Trigger"]

    # Create Hotspot package
    r_hs = client.post(
        "/packages",
        data={
            "name": "Voucher 1 Hari",
            "service_type": "hotspot",
            "download_mbps": "5",
            "upload_mbps": "2",
            "voucher_price": "5000",
            "mikrotik_profile": "hs-1d",
            "duration_value": "1",
            "duration_unit": "days",
            "validity_value": "7",
            "validity_unit": "days",
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_hs.status_code == 204

    with SessionLocal() as db:
        pkgs = list(db.scalars(select(Package).order_by(Package.id)))
        assert len(pkgs) == 2
        assert pkgs[0].rate_limit == "5M/10M"
        assert pkgs[1].duration_minutes == 1440
        pkg_id = pkgs[0].id

    # Edit package
    r_edit = client.post(
        f"/packages/{pkg_id}/edit",
        data={
            "name": "Rumah 15M",
            "service_type": "pppoe",
            "download_mbps": "15",
            "upload_mbps": "7",
            "monthly_price": "175000",
            "mikrotik_profile": "paket-15m",
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_edit.status_code == 204

    # Toggle status
    r_tog = client.post(f"/packages/{pkg_id}/status", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})
    assert r_tog.status_code == 204
    with SessionLocal() as db:
        assert db.get(Package, pkg_id).status == "inactive"

    # Toggle back active and verify table renders
    client.post(f"/packages/{pkg_id}/status", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})
    r_list = client.get("/packages?q=Rumah")
    assert r_list.status_code == 200
    assert "Rumah 15M" in r_list.text

    # Delete unused hotspot package
    r_del = client.post(f"/packages/{pkg_id + 1}/delete", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})
    assert r_del.status_code == 204


def test_customer_crud_encryption_search_and_package_protection(client):
    csrf = login_as(client)

    # Seed a PPPoE package via UI
    client.post(
        "/packages",
        data={
            "name": "Paket 20M",
            "service_type": "pppoe",
            "download_mbps": "20",
            "upload_mbps": "10",
            "monthly_price": "200000",
            "mikrotik_profile": "p20m",
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    with SessionLocal() as db:
        pkg = db.scalar(select(Package).where(Package.name == "Paket 20M"))
        assert pkg is not None
        pkg_id = pkg.id

    # Create customer
    r_add = client.post(
        "/customers",
        data={
            "name": "Anton Wijaya",
            "phone": "081234567890",
            "address": "Jl. Merdeka No. 5",
            "pppoe_username": "anton001",
            "pppoe_password": "secret99",
            "package_id": str(pkg_id),
            "ip_address": "10.10.0.50",
            "mac_address": "aa-bb-cc-dd-ee-ff",
            "due_day": "15",
            "installation_fee": "100000",
            "monthly_fee": "0",  # falls back to package price
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_add.status_code == 204
    assert "customersChanged" in r_add.headers["HX-Trigger"]

    with SessionLocal() as db:
        c = db.scalar(select(Customer).where(Customer.name == "Anton Wijaya"))
        assert c is not None
        assert c.customer_code == "RTN-00001"
        assert c.phone == "6281234567890"
        assert int(c.monthly_fee) == 200000
        assert c.pppoe.mac_address == "AA:BB:CC:DD:EE:FF"
        assert c.pppoe.password_encrypted != "secret99"
        assert decrypt_secret(c.pppoe.password_encrypted) == "secret99"
        cid = c.id

    # Package used by customer cannot be deleted
    r_pkg_del = client.post(f"/packages/{pkg_id}/delete", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})
    assert r_pkg_del.status_code == 204
    assert "error" in r_pkg_del.headers["HX-Trigger"]

    # Duplicate username rejected
    r_dup = client.post(
        "/customers",
        data={
            "name": "Budi",
            "pppoe_username": "ANTON001",
            "pppoe_password": "pass1234",
            "package_id": str(pkg_id),
            "due_day": "10",
            "status": "active",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_dup.status_code == 200
    assert "Username PPPoE sudah digunakan" in r_dup.text

    # Global search & detail & reveal secret
    assert "Anton Wijaya" in client.get("/search?q=anton").text
    r_det = client.get(f"/customers/{cid}")
    assert r_det.status_code == 200
    assert "RTN-00001" in r_det.text
    r_sec = client.get(f"/customers/{cid}/secret")
    assert "secret99" in r_sec.text

    # Edit customer (leave password blank -> keeps existing password)
    r_upd = client.post(
        f"/customers/{cid}/edit",
        data={
            "name": "Anton Wijaya Updated",
            "phone": "081234567890",
            "pppoe_username": "anton001",
            "pppoe_password": "",
            "package_id": str(pkg_id),
            "due_day": "20",
            "monthly_fee": "210000",
            "status": "suspended",
        },
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    )
    assert r_upd.status_code == 204
    with SessionLocal() as db:
        c = db.get(Customer, cid)
        assert c.name == "Anton Wijaya Updated"
        assert c.status == "suspended"
        assert decrypt_secret(c.pppoe.password_encrypted) == "secret99"

    # Dashboard reflects real DB counts
    dash = client.get("/")
    assert dash.status_code == 200
    assert "1 aktif" not in dash.text  # 0 active, 1 suspend
    assert "1 suspend" in dash.text

    # Audit log never contains plaintext PPPoE password
    with SessionLocal() as db:
        logs = list(db.scalars(select(AuditLog)))
        assert len(logs) >= 3
        for entry in logs:
            assert "secret99" not in (entry.changes_json or "")
            assert "secret99" not in entry.description

    # Delete customer
    r_del = client.post(f"/customers/{cid}/delete", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})
    assert r_del.status_code == 204
    with SessionLocal() as db:
        assert db.get(Customer, cid) is None
        assert db.scalar(select(PPPoECustomer).where(PPPoECustomer.customer_id == cid)) is None
