"""IP-based station authorization, profiles (Faturamento/Recepção/Leitura), individual PINs, and HMAC tokens.

Pure Python 3 standard library (`hmac`, `hashlib`, `secrets`, `json`, `ipaddress`).
Configuration lives in `data/shift_config.json` (gitignored so real IPs and PINs
never enter version control). If `data/shift_config.json` does not exist or has
`"enabled": false`, the server runs in open/demo mode without restricting access.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

VALID_SHIFTS = ("Faturamento", "Recepção", "Leitura")
WRITABLE_SHIFTS = ("Faturamento", "Recepção")
VALID_UNLOCK_ACTIONS = {"faturamento", "recepcao", "leitura", "supervisor", "admin"}
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 30
LOCKOUT_BACKOFF_STEPS = (30, 120, 600)  # 30s -> 2min -> 10min
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32

audit_logger = logging.getLogger("cielo.audit")


def is_hashed_pin(stored: str) -> bool:
    s = str(stored or "").strip()
    return s.startswith("scrypt$") or s.startswith("pbkdf2_sha256$")


def hash_pin(pin: str) -> str:
    pin_clean = str(pin or "").strip()
    if not pin_clean:
        return ""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        pin_clean.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_pin(pin: str, stored: str) -> bool:
    pin_clean = str(pin or "").strip()
    stored_clean = str(stored or "").strip()
    if not pin_clean or not stored_clean:
        return False

    if stored_clean.startswith("scrypt$"):
        parts = stored_clean.split("$")
        if len(parts) != 3:
            return False
        try:
            salt = bytes.fromhex(parts[1])
            expected = bytes.fromhex(parts[2])
        except ValueError:
            return False
        actual = hashlib.scrypt(
            pin_clean.encode("utf-8"),
            salt=salt,
            n=SCRYPT_N,
            r=SCRYPT_R,
            p=SCRYPT_P,
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)

    if stored_clean.startswith("pbkdf2_sha256$"):
        parts = stored_clean.split("$")
        if len(parts) != 4:
            return False
        try:
            iters = int(parts[1])
            salt = bytes.fromhex(parts[2])
            expected = bytes.fromhex(parts[3])
        except ValueError:
            return False
        if iters < 10_000:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", pin_clean.encode("utf-8"), salt, iters, dklen=len(expected))
        return hmac.compare_digest(actual, expected)

    return hmac.compare_digest(pin_clean, stored_clean)


def _normalize_ip(ip_raw: str) -> str:
    ip = str(ip_raw or "").strip()
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    try:
        return str(ipaddress.ip_address(ip))
    except ValueError:
        return ip


def _is_localhost(ip: str) -> bool:
    return ip in ("127.0.0.1", "::1", "localhost")


def _default_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "localhost_default_shift": "Leitura",
        "pins": {
            "faturamento": "",
            "recepcao": "",
            "leitura": "",
            "supervisor": "",
            "admin": "",
        },
        "stations": [],
        "session_ttl_hours": 8,
    }


class ShiftAuthManager:
    """Manages IP station gate, profiles (Faturamento/Recepção/Leitura), PIN unlocks, and HMAC tokens."""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        config_filename: str = "shift_config.json",
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / config_filename
        self._lock = threading.RLock()
        self._secret = secrets.token_bytes(32)
        # Active tokens: token_str -> {ip, role, active_shift, expires_at}
        self._sessions: dict[str, dict[str, Any]] = {}
        # Simple brute-force tracker: ip -> {count, strikes, locked_until, last_attempt}
        self._failures: dict[str, dict[str, float]] = {}
        self._config: dict[str, Any] = _default_config()
        self._config_error: str | None = None
        self.reload()

    def _fail_closed_config(self) -> dict[str, Any]:
        cfg = _default_config()
        cfg["enabled"] = True
        cfg["localhost_default_shift"] = None
        return cfg

    def reload(self) -> None:
        with self._lock:
            self._config_error = None
            if not self.config_path.is_file():
                self._config = _default_config()
                return
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("shift_config.json deve conter um objeto JSON na raiz.")
                cfg = self._normalize_config(raw)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                # Fail-Closed: never silently drop into open mode when shift_config.json exists but is corrupt!
                self._config_error = str(exc)
                self._config = self._fail_closed_config()
                audit_logger.error(
                    "AUDIT | event=config_fail_closed path=%s error=%s",
                    self.config_path,
                    self._config_error,
                )
                return

            # Auto-upgrade any legacy plaintext PINs to salted scrypt hashes on disk
            migrated = 0
            pins = cfg.get("pins", {})
            for role_key, pin_val in list(pins.items()):
                if pin_val and not is_hashed_pin(pin_val):
                    pins[role_key] = hash_pin(pin_val)
                    migrated += 1

            self._config = cfg
            if migrated > 0:
                try:
                    self._save_config_unlocked()
                    audit_logger.warning(
                        "AUDIT | event=config_migrated_hashes count=%d path=%s",
                        migrated,
                        self.config_path,
                    )
                except OSError as exc:
                    audit_logger.warning(
                        "AUDIT | event=config_migrate_save_failed count=%d error=%s",
                        migrated,
                        exc,
                    )

    def _normalize_config(self, raw: dict[str, Any]) -> dict[str, Any]:
        cfg = _default_config()
        cfg["enabled"] = bool(raw.get("enabled", False))

        # Support new `localhost_default_shift` ("Leitura", "Faturamento", "Recepção", or null/"" to require registration)
        if "localhost_default_shift" in raw:
            val = raw.get("localhost_default_shift")
            cfg["localhost_default_shift"] = str(val).strip() if val else None
        elif "allow_localhost_faturamento" in raw:
            cfg["localhost_default_shift"] = (
                "Faturamento" if bool(raw.get("allow_localhost_faturamento")) else None
            )
        else:
            cfg["localhost_default_shift"] = "Leitura"

        try:
            ttl = float(raw.get("session_ttl_hours", 8))
            cfg["session_ttl_hours"] = max(0.5, min(ttl, 72.0))
        except (TypeError, ValueError):
            cfg["session_ttl_hours"] = 8.0

        raw_pins = raw.get("pins") if isinstance(raw.get("pins"), dict) else {}
        cfg["pins"] = {
            "faturamento": str(raw_pins.get("faturamento", "") or "").strip(),
            "recepcao": str(raw_pins.get("recepcao", "") or "").strip(),
            "leitura": str(raw_pins.get("leitura", "") or "").strip(),
            "supervisor": str(raw_pins.get("supervisor", "") or "").strip(),
            "admin": str(raw_pins.get("admin", "") or "").strip(),
        }

        stations: list[dict[str, str]] = []
        seen_ips: set[str] = set()
        raw_stations = raw.get("stations")
        if isinstance(raw_stations, list):
            for entry in raw_stations:
                if not isinstance(entry, dict):
                    continue
                ip = _normalize_ip(entry.get("ip", ""))
                shift = str(entry.get("shift", "")).strip()
                label = str(entry.get("label", "")).strip()[:80]
                if not ip or shift not in VALID_SHIFTS or ip in seen_ips:
                    continue
                seen_ips.add(ip)
                stations.append({"ip": ip, "shift": shift, "label": label})

        # Legacy fallback
        legacy_ips = raw.get("faturamento_ips")
        if isinstance(legacy_ips, list):
            for item in legacy_ips:
                ip = _normalize_ip(item if isinstance(item, str) else item.get("ip", ""))
                label = "" if isinstance(item, str) else str(item.get("label", "")).strip()[:80]
                if ip and ip not in seen_ips:
                    seen_ips.add(ip)
                    stations.append({"ip": ip, "shift": "Faturamento", "label": label})

        cfg["stations"] = stations
        return cfg

    def _save_config_unlocked(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".shift_config_",
            suffix=".tmp",
            dir=str(self.data_dir),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                json.dump(self._config, tmp_file, ensure_ascii=False, indent=2)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            try:
                os.chmod(tmp_name, 0o600)
            except OSError:
                pass
            os.replace(tmp_name, self.config_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    @property
    def enabled(self) -> bool:
        with self._lock:
            return bool(self._config.get("enabled", False))

    def _find_station_unlocked(self, client_ip: str) -> dict[str, str] | None:
        for st in self._config.get("stations", []):
            if st["ip"] == client_ip:
                return st
        return None

    def _station_default_shift_unlocked(self, client_ip: str) -> str | None:
        """Return default profile for a known IP, or None if the workstation is unregistered."""
        station = self._find_station_unlocked(client_ip)
        if station is not None:
            return station["shift"]
        if _is_localhost(client_ip):
            host_default = self._config.get("localhost_default_shift")
            if host_default:
                return str(host_default)
        return None

    def _sign_token(self, raw_id: str, client_ip: str) -> str:
        sig = hmac.new(
            self._secret,
            f"{raw_id}:{client_ip}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]
        return f"{raw_id}.{sig}"

    def _prune_expired_unlocked(self, now_ts: float | None = None) -> int:
        now = time.time() if now_ts is None else now_ts
        expired_tokens = [
            tok for tok, sess in self._sessions.items() if float(sess.get("expires_at", 0.0)) <= now
        ]
        for tok in expired_tokens:
            self._sessions.pop(tok, None)

        stale_failure_ttl = LOCKOUT_SECONDS * 20
        strike_reset_ttl = 3600.0
        expired_ips = [
            ip
            for ip, rec in self._failures.items()
            if (
                rec.get("locked_until", 0.0) > 0.0
                and rec["locked_until"] <= now
                and (
                    int(rec.get("strikes", 0)) == 0
                    or (now - rec.get("last_attempt", 0.0)) >= strike_reset_ttl
                )
            )
            or (
                rec.get("locked_until", 0.0) <= 0.0
                and rec.get("last_attempt", 0.0) > 0.0
                and (now - rec["last_attempt"]) >= stale_failure_ttl
            )
        ]
        for ip in expired_ips:
            self._failures.pop(ip, None)

        return len(expired_tokens)

    def prune_expired(self) -> int:
        with self._lock:
            return self._prune_expired_unlocked()

    def _resolve_session_unlocked(
        self,
        client_ip: str,
        token: str | None,
    ) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        sess = self._sessions.get(token)
        if sess is None:
            return None
        if sess["expires_at"] <= time.time():
            self._sessions.pop(token, None)
            return None
        if sess["ip"] != client_ip:
            return None
        raw_id = token.split(".", 1)[0]
        expected = self._sign_token(raw_id, client_ip)
        if not hmac.compare_digest(token, expected):
            return None
        return sess

    def get_context(
        self,
        client_ip_raw: str,
        token: str | None = None,
    ) -> dict[str, Any]:
        client_ip = _normalize_ip(client_ip_raw)
        with self._lock:
            if len(self._sessions) > 20 or len(self._failures) > 20:
                self._prune_expired_unlocked()
            enabled = bool(self._config.get("enabled", False))
            station = self._find_station_unlocked(client_ip)
            default_shift = self._station_default_shift_unlocked(client_ip)

            if not enabled:
                return {
                    "enabled": False,
                    "authorized": True,
                    "registered": True,
                    "client_ip": client_ip,
                    "station": station,
                    "station_label": station["label"] if station else "",
                    "default_shift": default_shift or "Faturamento",
                    "active_shift": default_shift or "Faturamento",
                    "role": "open",
                    "can_write": True,
                    "can_switch_freely": True,
                    "can_override_locks": True,
                    "can_manage_stations": False,
                    "available_shifts": list(VALID_SHIFTS),
                    "expires_at": None,
                }

            sess = self._resolve_session_unlocked(client_ip, token)
            is_registered = default_shift is not None
            role = sess["role"] if sess else "standard"

            # Unregistered workstation: only Admin can enter temporarily without registering;
            # Supervisor can authenticate on the lock screen solely to register the workstation.
            if not is_registered:
                is_admin = role == "admin"
                is_sup = role == "supervisor"
                active_shift = (
                    (sess.get("active_shift") if sess else None) or "Faturamento"
                    if is_admin
                    else None
                )
                return {
                    "enabled": True,
                    "authorized": is_admin,
                    "registered": False,
                    "client_ip": client_ip,
                    "station": None,
                    "station_label": "",
                    "default_shift": None,
                    "active_shift": active_shift,
                    "role": role if (is_admin or is_sup) else "unregistered",
                    "can_write": is_admin,
                    "can_switch_freely": is_admin,
                    "can_override_locks": is_admin,
                    "can_manage_stations": is_admin or is_sup,
                    "available_shifts": list(VALID_SHIFTS),
                    "expires_at": (
                        datetime.datetime.fromtimestamp(sess["expires_at"])
                        .replace(microsecond=0)
                        .isoformat()
                        if sess
                        else None
                    ),
                }

            active_shift = (sess.get("active_shift") if sess else None) or default_shift
            can_write = (active_shift != "Leitura") or (role in ("supervisor", "admin"))
            return {
                "enabled": True,
                "authorized": True,
                "registered": True,
                "client_ip": client_ip,
                "station": station,
                "station_label": station["label"] if station else "",
                "default_shift": default_shift,
                "active_shift": active_shift,
                "role": role,
                "can_write": can_write,
                "can_switch_freely": role == "admin",
                "can_override_locks": role in ("supervisor", "admin"),
                "can_manage_stations": role in ("supervisor", "admin"),
                "available_shifts": list(VALID_SHIFTS),
                "expires_at": (
                    datetime.datetime.fromtimestamp(sess["expires_at"])
                    .replace(microsecond=0)
                    .isoformat()
                    if sess
                    else None
                ),
            }

    @property
    def session_ttl_seconds(self) -> int:
        with self._lock:
            return int(float(self._config.get("session_ttl_hours", 8)) * 3600)

    def require_authorized_read(
        self,
        client_ip_raw: str,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Ensure the requesting workstation is registered (or has Admin override) before serving any data."""
        ctx = self.get_context(client_ip_raw, token)
        if ctx["enabled"] and not ctx["authorized"]:
            audit_logger.warning(
                "AUDIT | event=unauthorized_read ip=%s role=%s",
                ctx["client_ip"],
                ctx["role"],
            )
            raise PermissionError(
                "Computador não cadastrado. Solicite a um Supervisor ou Admin para autorizar esta estação."
            )
        return ctx

    def unlock(
        self,
        client_ip_raw: str,
        *,
        pin: str,
        action: str | None = None,
        current_token: str | None = None,
    ) -> dict[str, Any]:
        client_ip = _normalize_ip(client_ip_raw)
        action_norm = str(action or "").strip().lower()
        pin_str = str(pin or "").strip()

        if action_norm and action_norm != "auto" and action_norm not in VALID_UNLOCK_ACTIONS:
            raise ValueError(
                "Ação inválida. Use 'faturamento', 'recepcao', 'leitura', 'supervisor', 'admin' ou omita para detecção automática."
            )

        with self._lock:
            if not self._config.get("enabled", False):
                ctx = self.get_context(client_ip)
                return {"token": None, "matched": "open", "context": ctx}

            now_ts = time.time()
            self._prune_expired_unlocked(now_ts)
            fail_rec = self._failures.get(client_ip)
            if fail_rec and fail_rec["locked_until"] > now_ts:
                wait_sec = int(fail_rec["locked_until"] - now_ts) + 1
                audit_logger.warning(
                    "AUDIT | event=unlock_blocked ip=%s wait_sec=%d",
                    client_ip,
                    wait_sec,
                )
                raise RuntimeError(
                    f"Muitas tentativas incorretas. Aguarde {wait_sec}s para tentar novamente."
                )

            pins = self._config.get("pins", {})
            effective_action: str | None = None

            if not action_norm or action_norm == "auto":
                for candidate in ("admin", "supervisor", "faturamento", "recepcao", "leitura"):
                    expected = str(pins.get(candidate, "") or "").strip()
                    if expected and pin_str and verify_pin(pin_str, expected):
                        effective_action = candidate
                        break
            else:
                expected = str(pins.get(action_norm, "") or "").strip()
                if not expected:
                    raise PermissionError(f"PIN para '{action_norm}' não está configurado no servidor.")
                if pin_str and verify_pin(pin_str, expected):
                    effective_action = action_norm

            if effective_action is None:
                cur_count = int(fail_rec.get("count", 0)) + 1 if fail_rec else 1
                cur_strikes = int(fail_rec.get("strikes", 0)) if fail_rec else 0
                if cur_count >= MAX_FAILED_ATTEMPTS:
                    next_strikes = cur_strikes + 1
                    lock_duration = LOCKOUT_BACKOFF_STEPS[
                        min(next_strikes - 1, len(LOCKOUT_BACKOFF_STEPS) - 1)
                    ]
                    locked_until = now_ts + lock_duration
                    self._failures[client_ip] = {
                        "count": 0,
                        "strikes": next_strikes,
                        "locked_until": locked_until,
                        "last_attempt": now_ts,
                    }
                    audit_logger.warning(
                        "AUDIT | event=unlock_locked ip=%s strikes=%d duration_sec=%d",
                        client_ip,
                        next_strikes,
                        lock_duration,
                    )
                else:
                    self._failures[client_ip] = {
                        "count": cur_count,
                        "strikes": cur_strikes,
                        "locked_until": 0.0,
                        "last_attempt": now_ts,
                    }
                    audit_logger.warning(
                        "AUDIT | event=unlock_failed ip=%s attempt=%d/%d",
                        client_ip,
                        cur_count,
                        MAX_FAILED_ATTEMPTS,
                    )
                raise PermissionError("PIN incorreto.")

            default_shift = self._station_default_shift_unlocked(client_ip)
            if default_shift is None and effective_action not in ("supervisor", "admin"):
                audit_logger.warning(
                    "AUDIT | event=unlock_rejected_unregistered ip=%s matched=%s",
                    client_ip,
                    effective_action,
                )
                raise PermissionError(
                    "Este computador não está cadastrado. Somente o PIN de Supervisor ou Admin pode autorizar."
                )

            # Valid PIN -> reset failure counter
            self._failures.pop(client_ip, None)

            prev_sess = self._resolve_session_unlocked(client_ip, current_token)

            if effective_action == "admin":
                new_role = "admin"
                new_shift = (
                    (prev_sess["active_shift"] if prev_sess else None)
                    or (default_shift if default_shift and default_shift != "Leitura" else "Faturamento")
                )
            elif effective_action == "supervisor":
                new_role = "supervisor"
                new_shift = (
                    (prev_sess["active_shift"] if prev_sess else None)
                    or default_shift
                    or "Faturamento"
                )
            elif effective_action == "faturamento":
                new_role = prev_sess["role"] if prev_sess and prev_sess["role"] in ("supervisor", "admin") else "shift_override"
                new_shift = "Faturamento"
            elif effective_action == "recepcao":
                new_role = prev_sess["role"] if prev_sess and prev_sess["role"] in ("supervisor", "admin") else "shift_override"
                new_shift = "Recepção"
            else:  # leitura
                new_role = prev_sess["role"] if prev_sess and prev_sess["role"] in ("supervisor", "admin") else "shift_override"
                new_shift = "Leitura"

            if current_token:
                self._sessions.pop(current_token, None)

            ttl_seconds = float(self._config.get("session_ttl_hours", 8)) * 3600.0
            raw_id = secrets.token_urlsafe(18)
            token = self._sign_token(raw_id, client_ip)
            self._sessions[token] = {
                "ip": client_ip,
                "role": new_role,
                "active_shift": new_shift,
                "expires_at": now_ts + ttl_seconds,
            }

            ctx = self.get_context(client_ip, token)
            audit_logger.info(
                "AUDIT | event=unlock_success ip=%s matched=%s role=%s shift=%s",
                client_ip,
                effective_action,
                new_role,
                new_shift,
            )
            return {"token": token, "matched": effective_action, "context": ctx}

    def lock(self, client_ip_raw: str, token: str | None) -> dict[str, Any]:
        client_ip = _normalize_ip(client_ip_raw)
        with self._lock:
            if token:
                self._sessions.pop(token, None)
            audit_logger.info("AUDIT | event=lock_session ip=%s", client_ip)
            return {"context": self.get_context(client_ip, None)}

    def authorize_action(
        self,
        client_ip_raw: str,
        *,
        requested_shift: str,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Validate whether this client IP/token is allowed to write (import/toggle) as `requested_shift`.

        Returns `{shift, lancado_por, allow_override, role}`. Raises PermissionError if unauthorized.
        """
        ctx = self.require_authorized_read(client_ip_raw, token)
        req_shift = str(requested_shift or "").strip()

        if not ctx["enabled"]:
            safe_shift = req_shift if req_shift in WRITABLE_SHIFTS else "Faturamento"
            return {
                "shift": safe_shift,
                "lancado_por": None,
                "allow_override": True,
                "role": "open",
            }

        if not ctx["can_write"]:
            raise PermissionError(
                "Esta estação está no perfil 'Leitura' (somente visualização). Use um PIN de turno, Supervisor ou Admin para editar."
            )

        if ctx["can_switch_freely"]:
            target_shift = req_shift if req_shift in WRITABLE_SHIFTS else (
                ctx["active_shift"] if ctx["active_shift"] in WRITABLE_SHIFTS else "Faturamento"
            )
        else:
            active_shift = ctx["active_shift"]
            if active_shift == "Leitura":
                # Supervisor on a Leitura station acting directly -> uses requested writable shift
                target_shift = req_shift if req_shift in WRITABLE_SHIFTS else "Faturamento"
            else:
                if req_shift and req_shift != active_shift:
                    raise PermissionError(
                        f"Esta estação está travada no turno '{active_shift}'. Use o PIN de '{req_shift}' para trocar de turno."
                    )
                target_shift = active_shift

        # Stamp the workstation's friendly nickname (`lancado_por`) ONLY when acting in the workstation's own shift
        station = ctx.get("station")
        lancado_por: str | None = None
        if station and station.get("label") and station.get("shift") == target_shift:
            lancado_por = station["label"]

        return {
            "shift": target_shift,
            "lancado_por": lancado_por,
            "allow_override": bool(ctx["can_override_locks"]),
            "role": ctx["role"],
        }

    # =========================================================
    # GERENCIAMENTO DE ESTAÇÕES (SUPERVISOR E ADMIN)
    # =========================================================

    def _require_station_manager(self, client_ip_raw: str, token: str | None) -> dict[str, Any]:
        ctx = self.get_context(client_ip_raw, token)
        if not ctx["enabled"]:
            raise PermissionError(
                "O controle de travas por IP/PIN não está ativado (crie data/shift_config.json com enabled=true)."
            )
        if not ctx["can_manage_stations"]:
            raise PermissionError(
                "Acesso negado. Somente Supervisor ou Admin podem gerenciar estações/IPs."
            )
        return ctx

    def list_stations(self, client_ip_raw: str, token: str | None) -> dict[str, Any]:
        with self._lock:
            ctx = self._require_station_manager(client_ip_raw, token)
            return {
                "client_ip": ctx["client_ip"],
                "localhost_default_shift": self._config.get("localhost_default_shift"),
                "available_shifts": list(VALID_SHIFTS),
                "stations": [dict(s) for s in self._config.get("stations", [])],
            }

    def upsert_station(
        self,
        client_ip_raw: str,
        token: str | None,
        *,
        ip: str | None,
        shift: str,
        label: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            ctx = self._require_station_manager(client_ip_raw, token)
            target_ip = _normalize_ip(ip) if ip else ctx["client_ip"]
            if not target_ip:
                raise ValueError("IP inválido.")
            try:
                ipaddress.ip_address(target_ip)
            except ValueError as exc:
                raise ValueError("Endereço IP inválido.") from exc

            clean_shift = str(shift or "").strip()
            if clean_shift not in VALID_SHIFTS:
                raise ValueError(
                    f"Perfil/turno inválido. Valores permitidos: {', '.join(VALID_SHIFTS)}."
                )
            clean_label = str(label or "").strip()[:80]

            stations = self._config.get("stations", [])
            updated = False
            for st in stations:
                if st["ip"] == target_ip:
                    st["shift"] = clean_shift
                    st["label"] = clean_label
                    updated = True
                    break
            if not updated:
                stations.append({"ip": target_ip, "shift": clean_shift, "label": clean_label})

            self._config["stations"] = stations
            self._save_config_unlocked()

            # If this was an unregistered station unlocked by Supervisor solely to register itself,
            # update the session's active_shift to match the newly registered profile.
            if token and target_ip == ctx["client_ip"]:
                sess = self._resolve_session_unlocked(ctx["client_ip"], token)
                if sess is not None and sess["role"] == "supervisor":
                    sess["active_shift"] = clean_shift

            audit_logger.info(
                "AUDIT | event=station_upsert actor_ip=%s actor_role=%s target_ip=%s shift=%s label=%r",
                ctx["client_ip"],
                ctx["role"],
                target_ip,
                clean_shift,
                clean_label,
            )

            return {
                "station": {"ip": target_ip, "shift": clean_shift, "label": clean_label},
                "stations": [dict(s) for s in stations],
                "context": self.get_context(client_ip_raw, token),
            }

    def delete_station(
        self,
        client_ip_raw: str,
        token: str | None,
        *,
        ip: str,
    ) -> dict[str, Any]:
        with self._lock:
            ctx = self._require_station_manager(client_ip_raw, token)
            target_ip = _normalize_ip(ip)
            stations = self._config.get("stations", [])
            before = len(stations)
            stations = [s for s in stations if s["ip"] != target_ip]
            deleted = len(stations) < before
            self._config["stations"] = stations
            if deleted:
                self._save_config_unlocked()
            audit_logger.info(
                "AUDIT | event=station_delete actor_ip=%s actor_role=%s target_ip=%s deleted=%s",
                ctx["client_ip"],
                ctx["role"],
                target_ip,
                deleted,
            )
            return {
                "deleted": deleted,
                "ip": target_ip,
                "stations": [dict(s) for s in stations],
                "context": self.get_context(client_ip_raw, token),
            }
