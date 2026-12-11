from __future__ import annotations

import io
import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import app as app_module
from src.knight_billing import KnightBillingClient


def _sample_render_form(enable_narration: bool = False) -> dict:
    return {
        "title_line_1": "Top 3",
        "title_line_2": "Test Clips",
        "enable_narration": "true" if enable_narration else "false",
        "use_intermissions": "false",
        "output_width": "720",
        "output_height": "1280",
        "fps": "30",
        "captions_json": json.dumps(["Clip one text", "Clip two text", "Clip three text"]),
        "clips": [
            (io.BytesIO(b"fake mp4 bytes 1"), "clip1.mp4"),
            (io.BytesIO(b"fake mp4 bytes 2"), "clip2.mp4"),
            (io.BytesIO(b"fake mp4 bytes 3"), "clip3.mp4"),
        ],
    }


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("VIDEOFORGE_BILLING_MODE", "knight")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "")
    monkeypatch.setattr(app_module, "STRIPE_SECRET_KEY", "")
    monkeypatch.setattr(app_module, "ALLOW_SHARED_ELEVENLABS_KEY", True)
    monkeypatch.setenv("ELEVENLABS_API_KEY", "mock_el_key_for_unit_test")
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def test_billing_config_knight_mode_and_version(client):
    res = client.get("/api/billing/config")
    assert res.status_code == 200
    data = res.get_json()
    assert data["billing_mode"] == "knight"
    assert data["stripe_configured"] is True
    assert data["app_version"] == "0.5.0"
    assert data["free_trial_credits"] == 3


def test_narration_requires_paid_only_402(client, monkeypatch: pytest.MonkeyPatch):
    mock_kb = MagicMock(spec=KnightBillingClient)
    mock_kb.reserve.return_value = {
        "ok": False,
        "http_status": 402,
        "payment_required": True,
        "error": "Paid credits required for narration.",
        "paid_credits": 0,
    }
    monkeypatch.setattr(app_module, "knight_billing", mock_kb)

    res = client.post("/api/render", data=_sample_render_form(enable_narration=True), content_type="multipart/form-data")
    assert res.status_code == 402
    data = res.get_json()
    assert data["payment_required"] is True
    mock_kb.reserve.assert_called_once()
    assert mock_kb.reserve.call_args.kwargs["require_paid_only"] is True
    mock_kb.commit.assert_not_called()


def test_render_reserve_commit_on_success(client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mock_kb = MagicMock(spec=KnightBillingClient)
    mock_kb.reserve.return_value = {"ok": True, "reservation_id": "res_commit_123", "free_trial_remaining": 2}
    mock_kb.commit.return_value = {"ok": True}
    mock_kb.release.return_value = {"ok": True}
    monkeypatch.setattr(app_module, "knight_billing", mock_kb)

    fake_out = tmp_path / "rendered.mp4"
    fake_out.write_bytes(b"mp4data")

    with patch("src.job_manager.run_render_pipeline", return_value=fake_out):
        res = client.post("/api/render", data=_sample_render_form(enable_narration=False), content_type="multipart/form-data")
        assert res.status_code == 200
        body = res.get_json()
        assert body["reservation_id"] == "res_commit_123"
        job_id = body["job_id"]

        for _ in range(50):
            job = app_module.job_manager.get_job(job_id)
            if job and job.status in {"completed", "failed"}:
                break
            time.sleep(0.05)

    assert mock_kb.reserve.call_args.kwargs["require_paid_only"] is False
    mock_kb.commit.assert_called_once_with("res_commit_123", token="")
    mock_kb.release.assert_not_called()


def test_render_reserve_release_on_job_failure(client, monkeypatch: pytest.MonkeyPatch):
    mock_kb = MagicMock(spec=KnightBillingClient)
    mock_kb.reserve.return_value = {"ok": True, "reservation_id": "res_fail_456"}
    mock_kb.commit.return_value = {"ok": True}
    mock_kb.release.return_value = {"ok": True}
    monkeypatch.setattr(app_module, "knight_billing", mock_kb)

    with patch("src.job_manager.run_render_pipeline", side_effect=RuntimeError("boom")):
        res = client.post("/api/render", data=_sample_render_form(enable_narration=False), content_type="multipart/form-data")
        assert res.status_code == 200
        job_id = res.get_json()["job_id"]

        for _ in range(50):
            job = app_module.job_manager.get_job(job_id)
            if job and job.status in {"completed", "failed"}:
                break
            time.sleep(0.05)

    mock_kb.release.assert_called_once_with("res_fail_456", token="")
    mock_kb.commit.assert_not_called()


def test_render_reserve_release_on_enqueue_failure(client, monkeypatch: pytest.MonkeyPatch):
    mock_kb = MagicMock(spec=KnightBillingClient)
    mock_kb.reserve.return_value = {"ok": True, "reservation_id": "res_enq_789"}
    mock_kb.release.return_value = {"ok": True}
    monkeypatch.setattr(app_module, "knight_billing", mock_kb)

    with patch.object(app_module.job_manager, "create_job", side_effect=RuntimeError("enqueue failed")):
        res = client.post("/api/render", data=_sample_render_form(enable_narration=False), content_type="multipart/form-data")
        assert res.status_code == 500

    mock_kb.release.assert_called_once_with("res_enq_789", token="")


def test_otp_portal_and_checkout_routes_without_local_stripe_key(client, monkeypatch: pytest.MonkeyPatch):
    mock_kb = MagicMock(spec=KnightBillingClient)
    mock_kb.machine_id = "a" * 64
    mock_kb.status.return_value = {"ok": True, "paid_credits": 5, "free_trial_remaining": 3, "credits": 8}
    mock_kb.normalize_status.side_effect = lambda d: {
        "ok": True,
        "billing_mode": "knight",
        "machine_id": "a" * 64,
        "token": d.get("token", ""),
        "credits": d.get("credits", 8),
        "paid_credits": d.get("paid_credits", 5),
        "free_trial_remaining": d.get("free_trial_remaining", 3),
        "free_trial_total": 3,
        "free_trial_claimed": True,
    }
    mock_kb.request_code.return_value = {"ok": True, "email_sent": True, "expires_in_seconds": 600}
    mock_kb.verify_code.return_value = {"ok": True, "token": "kla_test_token", "paid_credits": 5, "free_trial_remaining": 3}
    mock_kb.portal.return_value = {"ok": True, "url": "https://billing.stripe.com/session/mock"}
    mock_kb.create_checkout.return_value = {
        "ok": True,
        "session_id": "cs_test_123",
        "url": "https://checkout.stripe.com/pay/cs_test_123",
        "checkout_url": "https://checkout.stripe.com/pay/cs_test_123",
    }
    mock_kb.confirm_session.return_value = {
        "ok": True,
        "credited": 3,
        "already_processed": False,
        "paid_credits": 8,
        "free_trial_remaining": 3,
    }
    monkeypatch.setattr(app_module, "knight_billing", mock_kb)

    r_status = client.get("/api/billing/status")
    assert r_status.status_code == 200
    assert r_status.get_json()["paid_credits"] == 5

    r_req = client.post("/api/billing/request-code", json={"email": "user@example.com"})
    assert r_req.status_code == 200
    assert r_req.get_json()["email_sent"] is True

    r_ver = client.post("/api/billing/verify-code", json={"email": "user@example.com", "code": "123456"})
    assert r_ver.status_code == 200
    assert r_ver.get_json()["token"] == "kla_test_token"

    r_portal = client.post("/api/billing/portal", json={"email": "user@example.com", "token": "kla_test_token"})
    assert r_portal.status_code == 200
    assert r_portal.get_json()["url"].startswith("https://billing.stripe.com/")

    r_chk = client.post("/api/payments/create-checkout-session", data={"credits": "3", "email": "user@example.com"})
    assert r_chk.status_code == 200
    assert r_chk.get_json()["session_id"] == "cs_test_123"

    r_conf = client.post("/api/payments/confirm-session", data={"session_id": "cs_test_123"})
    assert r_conf.status_code == 200
    assert r_conf.get_json()["credited_credits"] == 3


def test_knight_billing_client_machine_id_and_session_cache(tmp_path: Path):
    session_file = tmp_path / "knight_session.json"
    kb = KnightBillingClient(api_base="http://127.0.0.1:1/api/knight-account", session_file=session_file)
    assert len(kb.machine_id) == 64
    assert all(ch in "0123456789abcdef" for ch in kb.machine_id)
    assert session_file.exists()

    kb._update_session_from_response({"ok": True, "token": "kla_cached_1", "email": "nick@example.com", "paid_credits": 10})
    kb2 = KnightBillingClient(api_base="http://127.0.0.1:1/api/knight-account", session_file=session_file)
    assert kb2.machine_id == kb.machine_id
    assert kb2.cached_token == "kla_cached_1"
    assert kb2.cached_email == "nick@example.com"
