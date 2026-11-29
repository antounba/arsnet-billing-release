"""MikroTik RouterOS API adapter (librouteros + clear simulation mode).

Never logs router passwords. Uses SSL when router.use_ssl is enabled.
"""
from __future__ import annotations

import logging
import socket
import ssl
import threading
from abc import ABC, abstractmethod
from typing import Any

from app.config import get_settings
from app.models import Router
from app.security import decrypt_secret

log = logging.getLogger(__name__)


class MikroTikError(RuntimeError):
    """Raised on RouterOS API connection or command failures."""


def format_routeros_uptime(minutes: int | None) -> str | None:
    """Convert duration in minutes into RouterOS limit-uptime syntax (e.g. '1d00:00:00')."""
    if not minutes or minutes <= 0:
        return None
    days, rem = divmod(int(minutes), 1440)
    hours, mins = divmod(rem, 60)
    if days > 0:
        return f"{days}d{hours:02d}:{mins:02d}:00"
    return f"{hours:02d}:{mins:02d}:00"


class MikroTikClient(ABC):
    """Abstract interface for MikroTik RouterOS API operations."""

    is_simulation: bool = False

    @abstractmethod
    def test_connection(self) -> dict[str, Any]:
        """Return router identity & system resources."""

    @abstractmethod
    def get_interfaces(self) -> list[dict[str, Any]]:
        """Return interface list with rx/tx counters."""

    @abstractmethod
    def get_ppp_active(self) -> list[dict[str, Any]]:
        """Return active PPPoE sessions."""

    @abstractmethod
    def get_hotspot_active(self) -> list[dict[str, Any]]:
        """Return active Hotspot sessions."""

    @abstractmethod
    def get_ppp_profiles(self) -> list[str]:
        """Return available PPP profile names."""

    @abstractmethod
    def get_hotspot_profiles(self) -> list[str]:
        """Return available Hotspot user profile names."""

    @abstractmethod
    def upsert_ppp_secret(
        self,
        *,
        username: str,
        password: str,
        profile: str,
        remote_address: str | None = None,
        caller_id: str | None = None,
        disabled: bool = False,
        comment: str = "",
    ) -> str:
        """Create or update a PPP secret and return its RouterOS .id."""

    @abstractmethod
    def set_ppp_secret_disabled(self, username: str, disabled: bool) -> bool:
        """Enable or disable a PPP secret by username."""

    @abstractmethod
    def disconnect_ppp_active(self, username: str) -> int:
        """Disconnect active PPP session(s) for username. Returns count removed."""

    @abstractmethod
    def remove_ppp_secret(self, username: str) -> bool:
        """Remove a PPP secret by username."""

    @abstractmethod
    def upsert_hotspot_user(
        self,
        *,
        username: str,
        password: str,
        profile: str,
        limit_uptime: str | None = None,
        limit_bytes_total: int | None = None,
        rate_limit: str | None = None,
        disabled: bool = False,
        comment: str = "",
    ) -> str:
        """Create or update a Hotspot user and return its RouterOS .id."""

    @abstractmethod
    def set_hotspot_user_disabled(self, username: str, disabled: bool) -> bool:
        """Enable or disable a Hotspot user."""

    @abstractmethod
    def remove_hotspot_user(self, username: str) -> bool:
        """Remove a Hotspot user."""

    @abstractmethod
    def upsert_ip_binding(
        self,
        *,
        mac_address: str,
        address: str | None = None,
        to_address: str | None = None,
        server: str | None = None,
        binding_type: str = "regular",
        disabled: bool = False,
        comment: str = "",
        old_mac: str | None = None,
    ) -> str:
        """Create or update a Hotspot IP binding (matching by IP, old MAC, or new MAC) and return its .id."""

    @abstractmethod
    def set_ip_binding_disabled(self, mac_address: str, disabled: bool) -> bool:
        """Enable or disable a Hotspot IP binding by MAC address."""

    @abstractmethod
    def remove_ip_binding(self, mac_address: str) -> bool:
        """Remove a Hotspot IP binding by MAC address."""

    @abstractmethod
    def get_ip_bindings(self) -> list[dict[str, Any]]:
        """Return all Hotspot IP bindings from /ip/hotspot/ip-binding."""

    @abstractmethod
    def get_dhcp_leases(self) -> list[dict[str, Any]]:
        """Return all DHCP server leases from /ip/dhcp-server/lease."""

    @abstractmethod
    def get_arp_entries(self) -> list[dict[str, Any]]:
        """Return all ARP table entries from /ip/arp."""

    @abstractmethod
    def upsert_dhcp_static_lease(
        self,
        *,
        mac_address: str,
        address: str,
        server: str | None = None,
        disabled: bool = False,
        comment: str = "",
        old_mac: str | None = None,
    ) -> str:
        """Create or convert/update a static DHCP server lease (matching by IP, old MAC, or new MAC) and return its .id."""

    @abstractmethod
    def remove_dhcp_lease(self, mac_address: str) -> bool:
        """Remove DHCP lease(s) matching MAC address."""

    @abstractmethod
    def upsert_static_arp(
        self,
        *,
        mac_address: str,
        address: str,
        interface: str | None = None,
        disabled: bool = False,
        comment: str = "",
        old_mac: str | None = None,
    ) -> str:
        """Create or convert/update a static ARP entry (matching by IP, old MAC, or new MAC) and return its .id."""

    @abstractmethod
    def remove_arp_entry(self, mac_address: str) -> bool:
        """Remove static ARP entry matching MAC address."""

    @abstractmethod
    def upsert_simple_queue(
        self,
        *,
        name: str,
        target: str,
        max_limit: str,
        parent: str | None = None,
        disabled: bool = False,
        comment: str = "",
    ) -> str:
        """Create or update a Simple Queue (/queue/simple) and return its .id."""

    @abstractmethod
    def remove_simple_queue(self, target_ip: str | None, name: str | None = None) -> bool:
        """Remove Simple Queue matching target IP or name."""


# --------------------------------------------------------------------------- Simulation Store
_sim_lock = threading.RLock()
_sim_store: dict[str, dict[str, Any]] = {}


def reset_simulated_store() -> None:
    with _sim_lock:
        _sim_store.clear()


def get_simulated_store(key: str) -> dict[str, Any]:
    with _sim_lock:
        if key not in _sim_store:
            _sim_store[key] = {
                "online": True,
                "version": "7.16.2 (simulasi)",
                "board_name": "RB750Gr3 (Simulasi)",
                "uptime": "12d04h15m",
                "cpu_load": 14,
                "memory_free": 180_000_000,
                "memory_total": 268_435_456,
                "interfaces": [
                    {"name": "ether1-wan", "type": "ether", "running": True, "rx_byte": 124_500_000, "tx_byte": 45_200_000},
                    {"name": "ether2-pppoe", "type": "ether", "running": True, "rx_byte": 89_100_000, "tx_byte": 110_400_000},
                    {"name": "bridge-hotspot", "type": "bridge", "running": True, "rx_byte": 35_000_000, "tx_byte": 28_600_000},
                ],
                "ppp_profiles": ["default", "paket-10m", "paket-20m", "isolir"],
                "hotspot_profiles": ["default", "hs-1h", "hs-1d", "hs-7d", "hs-30d"],
                "ppp_secrets": {},
                "ppp_active": {},
                "hotspot_users": {},
                "hotspot_active": {},
                "ip_bindings": {},
                "dhcp_leases": {},
                "arp_entries": {},
                "simple_queues": {},
                "seq": 1,
            }
        return _sim_store[key]


class SimulatedMikroTikClient(MikroTikClient):
    """In-memory MikroTik simulator used for testing and demo/staging routers (sim://...)."""

    is_simulation = True

    def __init__(self, router_key: str, router_name: str = "SimRouter") -> None:
        self.router_key = router_key
        self.router_name = router_name

    def _state(self) -> dict[str, Any]:
        st = get_simulated_store(self.router_key)
        if not st.get("online", True):
            raise MikroTikError(f"Router '{self.router_name}' sedang offline (simulasi)")
        return st

    def _next_id(self, st: dict[str, Any]) -> str:
        n = st["seq"]
        st["seq"] = n + 1
        return f"*{n:X}"

    def test_connection(self) -> dict[str, Any]:
        st = self._state()
        return {
            "identity": self.router_name,
            "routeros_version": st["version"],
            "board_name": st["board_name"],
            "uptime": st["uptime"],
            "cpu_load": st["cpu_load"],
            "memory_free": st["memory_free"],
            "memory_total": st["memory_total"],
            "simulation": True,
        }

    def get_interfaces(self) -> list[dict[str, Any]]:
        return list(self._state()["interfaces"])

    def get_ppp_active(self) -> list[dict[str, Any]]:
        st = self._state()
        return list(st["ppp_active"].values())

    def get_hotspot_active(self) -> list[dict[str, Any]]:
        st = self._state()
        return list(st["hotspot_active"].values())

    def get_ppp_profiles(self) -> list[str]:
        return list(self._state()["ppp_profiles"])

    def get_hotspot_profiles(self) -> list[str]:
        return list(self._state()["hotspot_profiles"])

    def upsert_ppp_secret(
        self,
        *,
        username: str,
        password: str,
        profile: str,
        remote_address: str | None = None,
        caller_id: str | None = None,
        disabled: bool = False,
        comment: str = "",
    ) -> str:
        with _sim_lock:
            st = self._state()
            existing = st["ppp_secrets"].get(username)
            rid = existing[".id"] if existing else self._next_id(st)
            st["ppp_secrets"][username] = {
                ".id": rid,
                "name": username,
                "password": password,
                "profile": profile,
                "service": "pppoe",
                "remote-address": remote_address or "",
                "caller-id": caller_id or "",
                "disabled": disabled,
                "comment": comment,
            }
            return rid

    def set_ppp_secret_disabled(self, username: str, disabled: bool) -> bool:
        with _sim_lock:
            st = self._state()
            item = st["ppp_secrets"].get(username)
            if not item:
                return False
            item["disabled"] = disabled
            return True

    def disconnect_ppp_active(self, username: str) -> int:
        with _sim_lock:
            st = self._state()
            if username in st["ppp_active"]:
                del st["ppp_active"][username]
                return 1
            return 0

    def remove_ppp_secret(self, username: str) -> bool:
        with _sim_lock:
            st = self._state()
            st["ppp_active"].pop(username, None)
            return st["ppp_secrets"].pop(username, None) is not None

    def upsert_hotspot_user(
        self,
        *,
        username: str,
        password: str,
        profile: str,
        limit_uptime: str | None = None,
        limit_bytes_total: int | None = None,
        rate_limit: str | None = None,
        disabled: bool = False,
        comment: str = "",
    ) -> str:
        with _sim_lock:
            st = self._state()
            if profile and profile not in st["hotspot_profiles"]:
                st["hotspot_profiles"].append(profile)
            existing = st["hotspot_users"].get(username)
            rid = existing[".id"] if existing else self._next_id(st)
            st["hotspot_users"][username] = {
                ".id": rid,
                "name": username,
                "password": password,
                "profile": profile,
                "limit-uptime": limit_uptime or "",
                "limit-bytes-total": limit_bytes_total or 0,
                "disabled": disabled,
                "comment": comment,
            }
            return rid

    def set_hotspot_user_disabled(self, username: str, disabled: bool) -> bool:
        with _sim_lock:
            st = self._state()
            item = st["hotspot_users"].get(username)
            if not item:
                return False
            item["disabled"] = disabled
            return True

    def remove_hotspot_user(self, username: str) -> bool:
        with _sim_lock:
            st = self._state()
            st["hotspot_active"].pop(username, None)
            return st["hotspot_users"].pop(username, None) is not None

    def upsert_ip_binding(
        self,
        *,
        mac_address: str,
        address: str | None = None,
        to_address: str | None = None,
        server: str | None = None,
        binding_type: str = "regular",
        disabled: bool = False,
        comment: str = "",
        old_mac: str | None = None,
    ) -> str:
        with _sim_lock:
            st = self._state()
            mac = mac_address.upper()
            old_m = old_mac.upper() if old_mac else None
            existing_key = None
            if address:
                for k, v in st["ip_bindings"].items():
                    if v.get("address") == address or v.get("to-address") == address:
                        existing_key = k
                        break
            if existing_key is None and old_m and old_m in st["ip_bindings"]:
                existing_key = old_m
            if existing_key is None and mac in st["ip_bindings"]:
                existing_key = mac
            existing = st["ip_bindings"].pop(existing_key, None) if existing_key else None
            rid = existing[".id"] if existing else self._next_id(st)
            st["ip_bindings"][mac] = {
                ".id": rid,
                "mac-address": mac,
                "address": address or "",
                "to-address": to_address or address or "",
                "server": server or "hotspot1",
                "type": binding_type,
                "disabled": disabled,
                "comment": comment,
            }
            return rid

    def set_ip_binding_disabled(self, mac_address: str, disabled: bool) -> bool:
        with _sim_lock:
            st = self._state()
            item = st["ip_bindings"].get(mac_address.upper())
            if not item:
                return False
            item["disabled"] = disabled
            return True

    def remove_ip_binding(self, mac_address: str) -> bool:
        with _sim_lock:
            st = self._state()
            return st["ip_bindings"].pop(mac_address.upper(), None) is not None

    def get_ip_bindings(self) -> list[dict[str, Any]]:
        with _sim_lock:
            st = self._state()
            return [
                {
                    "id": v.get(".id"),
                    "mac_address": (v.get("mac-address") or "").upper(),
                    "address": v.get("address") or "",
                    "to_address": v.get("to-address") or "",
                    "server": v.get("server") or "",
                    "type": v.get("type") or "regular",
                    "disabled": bool(v.get("disabled", False)),
                    "comment": v.get("comment") or "",
                }
                for v in st["ip_bindings"].values()
            ]

    def get_dhcp_leases(self) -> list[dict[str, Any]]:
        with _sim_lock:
            st = self._state()
            return [
                {
                    "id": v.get(".id"),
                    "mac_address": (v.get("mac-address") or "").upper(),
                    "address": v.get("address") or "",
                    "server": v.get("server") or "",
                    "dynamic": bool(v.get("dynamic", False)),
                    "disabled": bool(v.get("disabled", False)),
                    "comment": v.get("comment") or "",
                }
                for v in st["dhcp_leases"].values()
            ]

    def get_arp_entries(self) -> list[dict[str, Any]]:
        with _sim_lock:
            st = self._state()
            return [
                {
                    "id": v.get(".id"),
                    "mac_address": (v.get("mac-address") or "").upper(),
                    "address": v.get("address") or "",
                    "interface": v.get("interface") or "",
                    "dynamic": bool(v.get("dynamic", False)),
                    "disabled": bool(v.get("disabled", False)),
                    "comment": v.get("comment") or "",
                }
                for v in st["arp_entries"].values()
            ]

    def upsert_dhcp_static_lease(
        self,
        *,
        mac_address: str,
        address: str,
        server: str | None = None,
        disabled: bool = False,
        comment: str = "",
        old_mac: str | None = None,
    ) -> str:
        with _sim_lock:
            st = self._state()
            mac = mac_address.upper()
            old_m = old_mac.upper() if old_mac else None
            existing_key = None
            for k, v in st["dhcp_leases"].items():
                if v.get("address") == address:
                    existing_key = k
                    break
            if existing_key is None and old_m and old_m in st["dhcp_leases"]:
                existing_key = old_m
            if existing_key is None and mac in st["dhcp_leases"]:
                existing_key = mac
            existing = st["dhcp_leases"].pop(existing_key, None) if existing_key else None
            rid = existing[".id"] if existing else self._next_id(st)
            st["dhcp_leases"][mac] = {
                ".id": rid,
                "mac-address": mac,
                "client-id": f"1:{mac.lower()}",
                "address": address,
                "server": server or (existing.get("server") if existing else "dhcp-hotspot"),
                "dynamic": False,
                "disabled": disabled,
                "comment": comment,
            }
            return rid

    def remove_dhcp_lease(self, mac_address: str) -> bool:
        with _sim_lock:
            st = self._state()
            return st["dhcp_leases"].pop(mac_address.upper(), None) is not None

    def upsert_static_arp(
        self,
        *,
        mac_address: str,
        address: str,
        interface: str | None = None,
        disabled: bool = False,
        comment: str = "",
        old_mac: str | None = None,
    ) -> str:
        with _sim_lock:
            st = self._state()
            mac = mac_address.upper()
            old_m = old_mac.upper() if old_mac else None
            existing_key = None
            for k, v in st["arp_entries"].items():
                if v.get("address") == address:
                    existing_key = k
                    break
            if existing_key is None and old_m and old_m in st["arp_entries"]:
                existing_key = old_m
            if existing_key is None and mac in st["arp_entries"]:
                existing_key = mac
            existing = st["arp_entries"].pop(existing_key, None) if existing_key else None
            rid = existing[".id"] if existing else self._next_id(st)
            iface = interface or (existing.get("interface") if existing else "bridge-hotspot")
            st["arp_entries"][mac] = {
                ".id": rid,
                "mac-address": mac,
                "address": address,
                "interface": iface,
                "dynamic": False,
                "disabled": disabled,
                "comment": comment,
            }
            return rid

    def remove_arp_entry(self, mac_address: str) -> bool:
        with _sim_lock:
            st = self._state()
            return st["arp_entries"].pop(mac_address.upper(), None) is not None

    def upsert_simple_queue(
        self,
        *,
        name: str,
        target: str,
        max_limit: str,
        parent: str | None = None,
        disabled: bool = False,
        comment: str = "",
    ) -> str:
        with _sim_lock:
            st = self._state()
            key = target.split("/")[0]
            existing = st["simple_queues"].get(key)
            rid = existing[".id"] if existing else self._next_id(st)
            st["simple_queues"][key] = {
                ".id": rid,
                "name": name,
                "target": target if "/" in target else f"{target}/32",
                "max-limit": max_limit,
                "parent": parent or "none",
                "disabled": disabled,
                "comment": comment,
            }
            return rid

    def remove_simple_queue(self, target_ip: str | None, name: str | None = None) -> bool:
        with _sim_lock:
            st = self._state()
            if target_ip:
                key = target_ip.split("/")[0]
                if st["simple_queues"].pop(key, None) is not None:
                    return True
            if name:
                for k, v in list(st["simple_queues"].items()):
                    if v.get("name") == name:
                        del st["simple_queues"][k]
                        return True
            return False

    def ping_host(self, ip_address: str, count: int = 2, mac_address: str | None = None) -> dict[str, Any]:
        with _sim_lock:
            st = self._state()
            offline_ips = st.get("offline_ips") or set()
            if ip_address in offline_ips:
                return {"online": False, "latency_ms": None, "method": "icmp"}
            return {"online": True, "latency_ms": 3, "method": "icmp"}

    def get_neighbors(self) -> list[dict[str, Any]]:
        with _sim_lock:
            st = self._state()
            return list(st.get("neighbors") or [])


# --------------------------------------------------------------------------- Real librouteros Client
class RealMikroTikClient(MikroTikClient):
    """Production MikroTik RouterOS API client powered by librouteros."""

    is_simulation = False

    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        use_ssl: bool = False,
        timeout: int = 5,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.use_ssl = use_ssl
        self.timeout = timeout

    def _connect(self):
        try:
            import librouteros
        except ImportError as exc:  # pragma: no cover
            raise MikroTikError("Library librouteros belum terpasang") from exc

        kwargs: dict[str, Any] = {
            "username": self.username,
            "password": self.password,
            "host": self.host,
            "port": self.port,
            "timeout": self.timeout,
        }
        if self.use_ssl:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            kwargs["ssl_wrapper"] = ctx.wrap_socket
        try:
            return librouteros.connect(**kwargs)
        except (OSError, socket.timeout, Exception) as exc:
            raise MikroTikError(f"Gagal terhubung ke router {self.host}:{self.port} ({exc})") from exc

    def _run(self, fn):
        api = self._connect()
        try:
            return fn(api)
        except MikroTikError:
            raise
        except Exception as exc:
            raise MikroTikError(f"Perintah RouterOS gagal: {exc}") from exc
        finally:
            try:
                api.close()
            except Exception:  # noqa: BLE001
                pass

    def test_connection(self) -> dict[str, Any]:
        def _op(api):
            res_list = list(api.path("system", "resource"))
            id_list = list(api.path("system", "identity"))
            res = res_list[0] if res_list else {}
            ident = id_list[0] if id_list else {}
            return {
                "identity": ident.get("name", self.host),
                "routeros_version": res.get("version"),
                "board_name": res.get("board-name"),
                "uptime": res.get("uptime"),
                "cpu_load": int(res.get("cpu-load", 0) or 0),
                "memory_free": int(res.get("free-memory", 0) or 0),
                "memory_total": int(res.get("total-memory", 0) or 0),
                "simulation": False,
            }

        return self._run(_op)

    def get_interfaces(self) -> list[dict[str, Any]]:
        def _op(api):
            out = []
            for row in api.path("interface"):
                out.append(
                    {
                        "name": row.get("name", ""),
                        "type": row.get("type", ""),
                        "running": bool(row.get("running", False)),
                        "rx_byte": int(row.get("rx-byte", 0) or 0),
                        "tx_byte": int(row.get("tx-byte", 0) or 0),
                    }
                )
            return out

        return self._run(_op)

    def get_ppp_active(self) -> list[dict[str, Any]]:
        def _op(api):
            return [
                {
                    "id": row.get(".id"),
                    "name": row.get("name", ""),
                    "address": row.get("address", ""),
                    "uptime": row.get("uptime", ""),
                    "caller_id": row.get("caller-id", ""),
                    "service": row.get("service", ""),
                }
                for row in api.path("ppp", "active")
            ]

        return self._run(_op)

    def get_hotspot_active(self) -> list[dict[str, Any]]:
        def _op(api):
            return [
                {
                    "id": row.get(".id"),
                    "user": row.get("user", ""),
                    "address": row.get("address", ""),
                    "mac_address": row.get("mac-address", ""),
                    "uptime": row.get("uptime", ""),
                    "bytes_in": int(row.get("bytes-in", 0) or 0),
                    "bytes_out": int(row.get("bytes-out", 0) or 0),
                }
                for row in api.path("ip", "hotspot", "active")
            ]

        return self._run(_op)

    def get_ppp_profiles(self) -> list[str]:
        return self._run(lambda api: [r.get("name", "") for r in api.path("ppp", "profile") if r.get("name")])

    def get_hotspot_profiles(self) -> list[str]:
        return self._run(
            lambda api: [r.get("name", "") for r in api.path("ip", "hotspot", "user", "profile") if r.get("name")]
        )

    def upsert_ppp_secret(
        self,
        *,
        username: str,
        password: str,
        profile: str,
        remote_address: str | None = None,
        caller_id: str | None = None,
        disabled: bool = False,
        comment: str = "",
    ) -> str:
        def _op(api):
            path = api.path("ppp", "secret")
            existing = next((r for r in path if r.get("name") == username), None)
            params: dict[str, Any] = {
                "name": username,
                "password": password,
                "profile": profile,
                "service": "pppoe",
                "disabled": disabled,
                "comment": comment,
            }
            if remote_address:
                params["remote-address"] = remote_address
            if caller_id:
                params["caller-id"] = caller_id
            if existing:
                params[".id"] = existing[".id"]
                path.update(**params)
                return str(existing[".id"])
            return str(path.add(**params))

        return self._run(_op)

    def set_ppp_secret_disabled(self, username: str, disabled: bool) -> bool:
        def _op(api):
            path = api.path("ppp", "secret")
            existing = next((r for r in path if r.get("name") == username), None)
            if not existing:
                return False
            path.update(**{".id": existing[".id"], "disabled": disabled})
            return True

        return self._run(_op)

    def disconnect_ppp_active(self, username: str) -> int:
        def _op(api):
            path = api.path("ppp", "active")
            ids = [r[".id"] for r in path if r.get("name") == username and r.get(".id")]
            if ids:
                path.remove(*ids)
            return len(ids)

        return self._run(_op)

    def remove_ppp_secret(self, username: str) -> bool:
        def _op(api):
            self.disconnect_ppp_active(username)
            path = api.path("ppp", "secret")
            existing = next((r for r in path if r.get("name") == username), None)
            if not existing:
                return False
            path.remove(existing[".id"])
            return True

        return self._run(_op)

    def upsert_hotspot_user(
        self,
        *,
        username: str,
        password: str,
        profile: str,
        limit_uptime: str | None = None,
        limit_bytes_total: int | None = None,
        rate_limit: str | None = None,
        disabled: bool = False,
        comment: str = "",
    ) -> str:
        def _op(api):
            # Ensure Hotspot User Profile exists on MikroTik before adding user
            prof_name = (profile or "default").strip() or "default"
            prof_path = api.path("ip", "hotspot", "user", "profile")
            existing_profs = {r.get("name") for r in prof_path if r.get("name")}
            if prof_name not in existing_profs:
                prof_params: dict[str, Any] = {"name": prof_name}
                if rate_limit and rate_limit not in ("0/0", "0"):
                    prof_params["rate-limit"] = rate_limit
                prof_path.add(**prof_params)

            path = api.path("ip", "hotspot", "user")
            existing = next((r for r in path if r.get("name") == username), None)
            params: dict[str, Any] = {
                "name": username,
                "password": password,
                "profile": prof_name,
                "disabled": disabled,
                "comment": comment,
            }
            if limit_uptime:
                params["limit-uptime"] = limit_uptime
            if limit_bytes_total and limit_bytes_total > 0:
                params["limit-bytes-total"] = int(limit_bytes_total)
            if existing:
                params[".id"] = existing[".id"]
                path.update(**params)
                return str(existing[".id"])
            return str(path.add(**params))

        return self._run(_op)

    def set_hotspot_user_disabled(self, username: str, disabled: bool) -> bool:
        def _op(api):
            path = api.path("ip", "hotspot", "user")
            existing = next((r for r in path if r.get("name") == username), None)
            if not existing:
                return False
            path.update(**{".id": existing[".id"], "disabled": disabled})
            return True

        return self._run(_op)

    def remove_hotspot_user(self, username: str) -> bool:
        def _op(api):
            path = api.path("ip", "hotspot", "user")
            existing = next((r for r in path if r.get("name") == username), None)
            if not existing:
                return False
            path.remove(existing[".id"])
            return True

        return self._run(_op)

    def upsert_ip_binding(
        self,
        *,
        mac_address: str,
        address: str | None = None,
        to_address: str | None = None,
        server: str | None = None,
        binding_type: str = "regular",
        disabled: bool = False,
        comment: str = "",
        old_mac: str | None = None,
    ) -> str:
        def _op(api):
            path = api.path("ip", "hotspot", "ip-binding")
            rows = list(path)
            mac = mac_address.upper()
            old_m = old_mac.upper() if old_mac else None
            existing = None
            if address:
                existing = next(
                    (r for r in rows if r.get("address") == address or r.get("to-address") == address),
                    None,
                )
            if existing is None and old_m:
                existing = next((r for r in rows if (r.get("mac-address") or "").upper() == old_m), None)
            if existing is None:
                existing = next((r for r in rows if (r.get("mac-address") or "").upper() == mac), None)
            params: dict[str, Any] = {
                "mac-address": mac,
                "type": binding_type,
                "disabled": disabled,
                "comment": comment,
            }
            if address:
                params["address"] = address
                params["to-address"] = to_address or address
            elif to_address:
                params["to-address"] = to_address
            if server:
                params["server"] = server
            elif not existing:
                # Auto-detect first Hotspot server (e.g. hotspot1) if available
                hs_servers = list(api.path("ip", "hotspot"))
                if hs_servers and hs_servers[0].get("name"):
                    params["server"] = hs_servers[0]["name"]
            if existing:
                params[".id"] = existing[".id"]
                path.update(**params)
                return str(existing[".id"])
            return str(path.add(**params))

        return self._run(_op)

    def set_ip_binding_disabled(self, mac_address: str, disabled: bool) -> bool:
        def _op(api):
            path = api.path("ip", "hotspot", "ip-binding")
            mac = mac_address.upper()
            existing = next((r for r in path if (r.get("mac-address") or "").upper() == mac), None)
            if not existing:
                return False
            path.update(**{".id": existing[".id"], "disabled": disabled})
            return True

        return self._run(_op)

    def remove_ip_binding(self, mac_address: str) -> bool:
        def _op(api):
            path = api.path("ip", "hotspot", "ip-binding")
            mac = mac_address.upper()
            existing = next((r for r in path if (r.get("mac-address") or "").upper() == mac), None)
            if not existing:
                return False
            path.remove(existing[".id"])
            return True

        return self._run(_op)

    def get_ip_bindings(self) -> list[dict[str, Any]]:
        def _op(api):
            return [
                {
                    "id": str(r.get(".id") or ""),
                    "mac_address": (r.get("mac-address") or "").upper(),
                    "address": r.get("address") or "",
                    "to_address": r.get("to-address") or "",
                    "server": r.get("server") or "",
                    "type": r.get("type") or "regular",
                    "disabled": bool(r.get("disabled", False)),
                    "comment": r.get("comment") or "",
                }
                for r in api.path("ip", "hotspot", "ip-binding")
                if r.get("mac-address")
            ]

        return self._run(_op)

    def get_dhcp_leases(self) -> list[dict[str, Any]]:
        def _op(api):
            return [
                {
                    "id": str(r.get(".id") or ""),
                    "mac_address": (r.get("mac-address") or "").upper(),
                    "address": r.get("address") or "",
                    "server": r.get("server") or "",
                    "dynamic": bool(r.get("dynamic", False)),
                    "disabled": bool(r.get("disabled", False)),
                    "comment": r.get("comment") or "",
                }
                for r in api.path("ip", "dhcp-server", "lease")
                if r.get("mac-address")
            ]

        return self._run(_op)

    def get_arp_entries(self) -> list[dict[str, Any]]:
        def _op(api):
            return [
                {
                    "id": str(r.get(".id") or ""),
                    "mac_address": (r.get("mac-address") or "").upper(),
                    "address": r.get("address") or "",
                    "interface": r.get("interface") or "",
                    "dynamic": bool(r.get("dynamic", False)),
                    "disabled": bool(r.get("disabled", False)),
                    "comment": r.get("comment") or "",
                }
                for r in api.path("ip", "arp")
                if r.get("mac-address")
            ]

        return self._run(_op)

    def upsert_dhcp_static_lease(
        self,
        *,
        mac_address: str,
        address: str,
        server: str | None = None,
        disabled: bool = False,
        comment: str = "",
        old_mac: str | None = None,
    ) -> str:
        def _op(api):
            path = api.path("ip", "dhcp-server", "lease")
            rows = list(path)
            mac = mac_address.upper()
            old_m = old_mac.upper() if old_mac else None
            client_id = f"1:{mac.lower()}"
            existing = next((r for r in rows if r.get("address") == address), None)
            if existing is None and old_m:
                existing = next((r for r in rows if (r.get("mac-address") or "").upper() == old_m), None)
            if existing is None:
                existing = next((r for r in rows if (r.get("mac-address") or "").upper() == mac), None)
            if existing:
                rid = str(existing[".id"])
                if existing.get("dynamic"):
                    list(path("make-static", **{".id": rid}))
                params: dict[str, Any] = {
                    ".id": rid,
                    "mac-address": mac,
                    "address": address,
                    "client-id": client_id,
                    "disabled": disabled,
                    "comment": comment,
                }
                if server:
                    params["server"] = server
                path.update(**params)
                return rid
            params = {
                "mac-address": mac,
                "client-id": client_id,
                "address": address,
                "disabled": disabled,
                "comment": comment,
            }
            if server:
                params["server"] = server
            return str(path.add(**params))

        return self._run(_op)

    def remove_dhcp_lease(self, mac_address: str) -> bool:
        def _op(api):
            path = api.path("ip", "dhcp-server", "lease")
            mac = mac_address.upper()
            ids = [r[".id"] for r in path if (r.get("mac-address") or "").upper() == mac and r.get(".id")]
            if ids:
                path.remove(*ids)
                return True
            return False

        return self._run(_op)

    def upsert_static_arp(
        self,
        *,
        mac_address: str,
        address: str,
        interface: str | None = None,
        disabled: bool = False,
        comment: str = "",
        old_mac: str | None = None,
    ) -> str:
        def _op(api):
            path = api.path("ip", "arp")
            rows = list(path)
            mac = mac_address.upper()
            old_m = old_mac.upper() if old_mac else None
            existing = next((r for r in rows if r.get("address") == address), None)
            if existing is None and old_m:
                existing = next((r for r in rows if (r.get("mac-address") or "").upper() == old_m), None)
            if existing is None:
                existing = next((r for r in rows if (r.get("mac-address") or "").upper() == mac), None)
            iface = interface or (existing.get("interface") if existing else None)
            if not iface:
                ifaces = list(api.path("interface"))
                bridge = next((i.get("name") for i in ifaces if i.get("type") == "bridge" and i.get("running")), None)
                iface = bridge or (ifaces[0].get("name") if ifaces else "bridge")

            if existing:
                rid = str(existing[".id"])
                if existing.get("dynamic"):
                    list(path("make-static", **{".id": rid}))
                path.update(
                    **{
                        ".id": rid,
                        "address": address,
                        "mac-address": mac,
                        "interface": iface,
                        "disabled": disabled,
                        "comment": comment,
                    }
                )
                return rid

            return str(
                path.add(
                    **{
                        "address": address,
                        "mac-address": mac,
                        "interface": iface,
                        "disabled": disabled,
                        "comment": comment,
                    }
                )
            )

        return self._run(_op)

    def remove_arp_entry(self, mac_address: str) -> bool:
        def _op(api):
            path = api.path("ip", "arp")
            mac = mac_address.upper()
            ids = [
                r[".id"]
                for r in path
                if (r.get("mac-address") or "").upper() == mac and not r.get("dynamic") and r.get(".id")
            ]
            if ids:
                path.remove(*ids)
                return True
            return False

        return self._run(_op)

    def upsert_simple_queue(
        self,
        *,
        name: str,
        target: str,
        max_limit: str,
        parent: str | None = None,
        disabled: bool = False,
        comment: str = "",
    ) -> str:
        def _op(api):
            path = api.path("queue", "simple")
            ip_only = target.split("/")[0]
            cidr = target if "/" in target else f"{ip_only}/32"
            existing = next(
                (
                    r
                    for r in path
                    if (r.get("target") or "").split("/")[0] == ip_only or (r.get("name") or "") == name
                ),
                None,
            )
            params: dict[str, Any] = {
                "name": name,
                "target": cidr,
                "max-limit": max_limit,
                "disabled": disabled,
                "comment": comment,
            }
            if parent:
                params["parent"] = parent
            if existing:
                params[".id"] = existing[".id"]
                path.update(**params)
                return str(existing[".id"])
            return str(path.add(**params))

        return self._run(_op)

    def remove_simple_queue(self, target_ip: str | None, name: str | None = None) -> bool:
        def _op(api):
            path = api.path("queue", "simple")
            ip_only = target_ip.split("/")[0] if target_ip else None
            ids = [
                r[".id"]
                for r in path
                if r.get(".id")
                and (
                    (ip_only and (r.get("target") or "").split("/")[0] == ip_only)
                    or (name and r.get("name") == name)
                )
            ]
            if ids:
                path.remove(*ids)
                return True
            return False

        return self._run(_op)

    @staticmethod
    def _parse_ping_rows(rows: list[dict[str, Any]]) -> tuple[bool, int | None]:
        received = 0
        best_ms: int | None = None
        for row in rows:
            try:
                received = max(received, int(row.get("received") or 0))
            except (TypeError, ValueError):
                pass
            if row.get("status") in ("timeout", "host unreachable", "net unreachable", "no route to host"):
                continue
            rtt = str(row.get("time") or row.get("avg-rtt") or row.get("min-rtt") or "").strip()
            if not rtt:
                continue
            if "ms" in rtt:
                try:
                    ms = int(rtt.split("ms", 1)[0])
                    best_ms = ms if best_ms is None else min(best_ms, ms)
                except ValueError:
                    best_ms = best_ms if best_ms is not None else 1
            elif "us" in rtt:
                best_ms = 1
        if received > 0 or best_ms is not None:
            return True, (best_ms if best_ms is not None else 1)
        return False, None

    def ping_host(self, ip_address: str, count: int = 2, mac_address: str | None = None) -> dict[str, Any]:
        """Detect online status of any device under MikroTik (ICMP ping + Layer-2 ARP ping for TP-Link/Totolink + live tables)."""
        ip_clean = (ip_address or "").split("/")[0].strip()
        mac_clean = (mac_address or "").replace("-", ":").upper().strip()

        def _op(api):
            # 1. Standard ICMP /ping via RouterOS API
            try:
                rows = list(api("/ping", address=ip_clean, count=count))
                ok, ms = self._parse_ping_rows(rows)
                if ok:
                    return {"online": True, "latency_ms": ms, "method": "icmp"}
            except Exception as exc:
                log.debug("ICMP ping %s error: %s", ip_clean, exc)

            # 2. Look up ARP entry (also gives interface for Layer-2 ARP Ping, which TP-Link/Totolink cannot block!)
            arp_iface: str | None = None
            arp_reachable = False
            try:
                for r in api.path("ip", "arp"):
                    r_ip = str(r.get("address") or "").strip()
                    r_mac = str(r.get("mac-address") or "").upper().strip()
                    if (ip_clean and r_ip == ip_clean) or (mac_clean and r_mac == mac_clean):
                        if r.get("interface"):
                            arp_iface = str(r["interface"])
                        st = str(r.get("status") or "").lower()
                        if st in ("reachable", "delay", "probe") or (
                            not st and bool(r.get("complete")) and not bool(r.get("invalid")) and not bool(r.get("disabled"))
                        ):
                            arp_reachable = True
                        break
            except Exception as exc:
                log.debug("ARP lookup %s error: %s", ip_clean, exc)

            # 2b. Layer-2 ARP Ping (works even when TP-Link 840N / Totolink blocks WAN ICMP ping!)
            if arp_iface and ip_clean:
                try:
                    arp_rows = list(api("/ping", address=ip_clean, count=2, **{"arp-ping": True, "interface": arp_iface}))
                    ok, ms = self._parse_ping_rows(arp_rows)
                    if ok:
                        return {"online": True, "latency_ms": ms, "method": "arp-ping"}
                except Exception as exc:
                    log.debug("ARP ping %s on %s error: %s", ip_clean, arp_iface, exc)

            # 3. Check live Hotspot Host / Hotspot Active / PPP Active tables
            try:
                for r in api.path("ip", "hotspot", "host"):
                    r_ip = str(r.get("address") or "").strip()
                    r_to = str(r.get("to-address") or "").strip()
                    r_mac = str(r.get("mac-address") or "").upper().strip()
                    if (ip_clean and (r_ip == ip_clean or r_to == ip_clean)) or (mac_clean and r_mac == mac_clean):
                        return {"online": True, "latency_ms": 1, "method": "hotspot-host"}
            except Exception:
                pass

            try:
                for r in api.path("ppp", "active"):
                    if ip_clean and str(r.get("address") or "").strip() == ip_clean:
                        return {"online": True, "latency_ms": 1, "method": "ppp-active"}
            except Exception:
                pass

            if arp_reachable:
                return {"online": True, "latency_ms": 1, "method": "arp-table"}

            return {"online": False, "latency_ms": None, "method": "none"}

        return self._run(_op)

    def get_neighbors(self) -> list[dict[str, Any]]:
        def _op(api):
            rows = []
            for r in api.path("ip", "neighbor"):
                addr = str(r.get("address") or r.get("address4") or "").strip()
                if not addr:
                    continue
                rows.append(
                    {
                        "identity": str(r.get("identity") or r.get("board") or addr).strip(),
                        "address": addr,
                        "mac_address": str(r.get("mac-address") or "").strip().upper() or None,
                        "interface": str(r.get("interface") or "").strip(),
                        "platform": str(r.get("platform") or "").strip(),
                    }
                )
            return rows

        return self._run(_op)


def get_mikrotik_client(router: Router) -> MikroTikClient:
    """Return either SimulatedMikroTikClient (sim:// / mock:// / MIKROTIK_SIMULATION) or RealMikroTikClient."""
    settings = get_settings()
    host = (router.host or "").strip()
    if settings.mikrotik_simulation or settings.is_testing or host.startswith(("sim://", "mock://")):
        key = f"router:{router.id or host}"
        return SimulatedMikroTikClient(key, router_name=router.name)
    pwd = decrypt_secret(router.password_encrypted) or ""
    return RealMikroTikClient(
        host=host,
        port=router.api_port or (8729 if router.use_ssl else 8728),
        username=router.username,
        password=pwd,
        use_ssl=bool(router.use_ssl),
        timeout=settings.mikrotik_timeout,
    )
