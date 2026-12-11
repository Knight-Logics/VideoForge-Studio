"""Unified Knight Account Worker client for VideoForge Studio."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

APP_VERSION = "0.5.0"
DEFAULT_API = "https://knightlogics.com/api/knight-account"

CREDIT_PACK_PLANS = {
    1: "vf_credits_1",
    3: "vf_credits_3",
    10: "vf_credits_10",
}

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _read_windows_machine_guid() -> str:
    if os.name != "nt":
        return ""
    try:
        import winreg  # type: ignore

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
            val, _ = winreg.QueryValueEx(key, "MachineGuid")
            return str(val or "").strip()
    except Exception:
        return ""


def compute_machine_id(seed_override: str = "") -> str:
    """Return a deterministic 64-hex SHA-256 machine identifier."""
    override = (seed_override or os.environ.get("VIDEOFORGE_MACHINE_ID") or "").strip().lower()
    if _HEX64_RE.match(override):
        return override
    if override:
        return hashlib.sha256(f"videoforge:{override}".encode("utf-8")).hexdigest()

    guid = _read_windows_machine_guid()
    raw = guid or f"{platform.node()}:{uuid.getnode()}:{platform.machine()}"
    return hashlib.sha256(f"videoforge:{raw}".encode("utf-8")).hexdigest()


class KnightBillingClient:
    PRODUCT_ID = "videoforge"

    def __init__(
        self,
        api_base: str | None = None,
        machine_id: str = "",
        app_version: str = APP_VERSION,
        session_file: Path | None = None,
    ):
        resolved_api = (
            api_base
            or os.environ.get("KNIGHT_ACCOUNT_API")
            or DEFAULT_API
        ).strip()
        self.api_base = resolved_api.rstrip("/")
        self.app_version = (app_version or APP_VERSION).strip()
        self.session_file = session_file
        self._session_cache = self._load_session()

        if machine_id and _HEX64_RE.match(machine_id.strip().lower()):
            self.machine_id = machine_id.strip().lower()
        elif machine_id:
            self.machine_id = compute_machine_id(machine_id)
        else:
            cached_mid = str(self._session_cache.get("machine_id") or "").strip().lower()
            self.machine_id = cached_mid if _HEX64_RE.match(cached_mid) else compute_machine_id()

        if self._session_cache.get("machine_id") != self.machine_id:
            self._session_cache["machine_id"] = self.machine_id
            self._save_session()

    def _load_session(self) -> dict[str, Any]:
        if not self.session_file or not self.session_file.exists():
            return {}
        try:
            data = json.loads(self.session_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_session(self) -> None:
        if not self.session_file:
            return
        try:
            self.session_file.parent.mkdir(parents=True, exist_ok=True)
            self._session_cache["updated_at"] = datetime.now(timezone.utc).isoformat()
            tmp_path = self.session_file.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(self._session_cache, indent=2), encoding="utf-8")
            os.replace(tmp_path, self.session_file)
        except OSError:
            pass

    @property
    def cached_token(self) -> str:
        return str(self._session_cache.get("token") or "").strip()

    @property
    def cached_email(self) -> str:
        return str(self._session_cache.get("email") or "").strip().lower()

    def _update_session_from_response(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict) or not data.get("ok"):
            return
        changed = False
        token = str(data.get("token") or "").strip()
        if token:
            self._session_cache["token"] = token
            changed = True

        account = data.get("account") if isinstance(data.get("account"), dict) else {}
        email = str(data.get("email") or account.get("email") or "").strip().lower()
        if email:
            self._session_cache["email"] = email
            changed = True

        for key in ("paid_credits", "credits", "free_trial_remaining", "free_trial_total", "recovery_code_hint"):
            if key in data:
                self._session_cache[key] = data[key]
                changed = True
            elif key in account:
                self._session_cache[key] = account[key]
                changed = True

        if changed:
            self._save_session()

    def _post(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "action": action,
            "product_id": self.PRODUCT_ID,
            "machine_id": self.machine_id,
            "app_version": self.app_version,
        }
        if payload:
            for k, v in payload.items():
                if v is not None:
                    body[k] = v

        request = Request(
            self.api_base,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=15) as response:
                raw = response.read().decode("utf-8", errors="replace") or "{}"
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    parsed.setdefault("http_status", int(getattr(response, "status", 200)))
                    self._update_session_from_response(parsed)
                    return parsed
                return {"ok": False, "error": "Invalid JSON response", "http_status": 502}
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace") or "{}"
            try:
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    parsed = {"ok": False, "error": f"HTTP {exc.code}"}
            except json.JSONDecodeError:
                parsed = {"ok": False, "error": f"HTTP {exc.code}"}
            parsed.setdefault("ok", False)
            parsed["http_status"] = int(exc.code)
            if exc.code == 402:
                parsed.setdefault("payment_required", True)
            return parsed
        except (URLError, TimeoutError, OSError) as exc:
            return {"ok": False, "error": str(exc), "offline": True, "http_status": 503}

    def status(self, email: str = "", token: str = "") -> dict[str, Any]:
        resolved_token = (token or self.cached_token).strip()
        resolved_email = (email or self.cached_email).strip().lower()
        payload: dict[str, Any] = {}
        if resolved_token:
            payload["token"] = resolved_token
        if resolved_email:
            payload["email"] = resolved_email
        return self._post("status", payload)

    def claim_trial(self, email: str = "", token: str = "") -> dict[str, Any]:
        resolved_token = (token or self.cached_token).strip()
        resolved_email = (email or self.cached_email).strip().lower()
        payload: dict[str, Any] = {"event_id": uuid.uuid4().hex}
        if resolved_token:
            payload["token"] = resolved_token
        if resolved_email:
            payload["email"] = resolved_email
        return self._post("claim_trial", payload)

    def reserve(
        self,
        credits: int,
        require_paid_only: bool = False,
        token: str = "",
        email: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        resolved_token = (token or self.cached_token).strip()
        resolved_email = (email or self.cached_email).strip().lower()
        payload: dict[str, Any] = {
            "credits": int(credits),
            "require_paid_only": bool(require_paid_only),
            "event_id": uuid.uuid4().hex,
        }
        if resolved_token:
            payload["token"] = resolved_token
        if resolved_email:
            payload["email"] = resolved_email
        if metadata:
            payload["metadata"] = metadata
        return self._post("reserve", payload)

    def commit(self, reservation_id: str, token: str = "") -> dict[str, Any]:
        resolved_token = (token or self.cached_token).strip()
        payload: dict[str, Any] = {"reservation_id": reservation_id}
        if resolved_token:
            payload["token"] = resolved_token
        return self._post("commit", payload)

    def release(self, reservation_id: str, token: str = "") -> dict[str, Any]:
        resolved_token = (token or self.cached_token).strip()
        payload: dict[str, Any] = {"reservation_id": reservation_id}
        if resolved_token:
            payload["token"] = resolved_token
        return self._post("release", payload)

    @staticmethod
    def resolve_plan_id(plan_id: str = "", credits: int | None = None) -> str:
        cleaned = (plan_id or "").strip()
        if cleaned:
            return cleaned
        if credits is not None and int(credits) in CREDIT_PACK_PLANS:
            return CREDIT_PACK_PLANS[int(credits)]
        return "vf_credits_1"

    def create_checkout(
        self,
        plan_id: str = "",
        credits: int | None = None,
        email: str = "",
        token: str = "",
        success_url: str = "",
        cancel_url: str = "",
    ) -> dict[str, Any]:
        resolved_plan = self.resolve_plan_id(plan_id=plan_id, credits=credits)
        resolved_token = (token or self.cached_token).strip()
        resolved_email = (email or self.cached_email).strip().lower()
        payload: dict[str, Any] = {"plan_id": resolved_plan}
        if resolved_email:
            payload["email"] = resolved_email
        if resolved_token:
            payload["token"] = resolved_token
        if success_url:
            payload["success_url"] = success_url
        if cancel_url:
            payload["cancel_url"] = cancel_url
        return self._post("create_checkout", payload)

    def confirm_session(self, session_id: str, token: str = "") -> dict[str, Any]:
        resolved_token = (token or self.cached_token).strip()
        payload: dict[str, Any] = {"session_id": session_id.strip()}
        if resolved_token:
            payload["token"] = resolved_token
        return self._post("confirm_session", payload)

    def request_code(self, email: str) -> dict[str, Any]:
        return self._post("request_code", {"email": email.strip().lower()})

    def verify_code(self, email: str, code: str) -> dict[str, Any]:
        return self._post(
            "verify_code",
            {"email": email.strip().lower(), "code": code.strip()},
        )

    def restore(self, email: str, recovery_code: str = "", token: str = "") -> dict[str, Any]:
        payload: dict[str, Any] = {"email": email.strip().lower()}
        if recovery_code.strip():
            payload["recovery_code"] = recovery_code.strip()
        resolved_token = (token or self.cached_token).strip()
        if resolved_token:
            payload["token"] = resolved_token
        return self._post("restore", payload)

    def portal(
        self,
        email: str,
        recovery_code: str = "",
        token: str = "",
        return_url: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"email": email.strip().lower()}
        if recovery_code.strip():
            payload["recovery_code"] = recovery_code.strip()
        resolved_token = (token or self.cached_token).strip()
        if resolved_token:
            payload["token"] = resolved_token
        if return_url.strip():
            payload["return_url"] = return_url.strip()
        return self._post("portal", payload)

    def event(
        self,
        event_name: str,
        metadata: dict[str, Any] | None = None,
        token: str = "",
    ) -> dict[str, Any]:
        resolved_token = (token or self.cached_token).strip()
        payload: dict[str, Any] = {
            "event_name": event_name,
            "event_id": uuid.uuid4().hex,
        }
        if resolved_token:
            payload["token"] = resolved_token
        if metadata:
            payload["metadata"] = metadata
        return self._post("event", payload)

    def normalize_status(self, data: dict[str, Any]) -> dict[str, Any]:
        account = data.get("account") if isinstance(data.get("account"), dict) else {}
        paid_credits = int(data.get("paid_credits", account.get("paid_credits", 0)) or 0)
        free_trial_remaining = int(
            data.get("free_trial_remaining", account.get("free_trial_remaining", 0)) or 0
        )
        free_trial_total = int(
            data.get("free_trial_total", account.get("free_trial_total", 3)) or 3
        )
        total_credits = int(
            data.get("credits", paid_credits + free_trial_remaining) or (paid_credits + free_trial_remaining)
        )
        email = str(data.get("email") or account.get("email") or self.cached_email or "").strip().lower()
        token = str(data.get("token") or self.cached_token or "").strip()
        return {
            "ok": bool(data.get("ok", True)),
            "billing_mode": "knight",
            "machine_id": self.machine_id,
            "token": token,
            "credits": total_credits,
            "paid_credits": paid_credits,
            "free_trial_total": free_trial_total,
            "free_trial_remaining": free_trial_remaining,
            "free_trial_claimed": bool(
                data.get("free_trial_claimed", free_trial_remaining > 0 or free_trial_total > 0)
            ),
            "free_trial_claim_scope": "machine_account",
            "email": email,
            "email_linked": bool(email),
            "linked_email": email,
            "recovery_code_hint": str(data.get("recovery_code_hint") or account.get("recovery_code_hint") or ""),
        }
