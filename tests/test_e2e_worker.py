from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import pytest

from src.knight_billing import KnightBillingClient, compute_machine_id


def _resolve_live_worker_url() -> str | None:
    env_url = (os.environ.get("KNIGHT_E2E_WORKER_URL") or "").strip()
    if env_url:
        return env_url.rstrip("/")

    for port in (8788, 8787):
        base = f"http://127.0.0.1:{port}"
        try:
            with urlopen(f"{base}/health", timeout=1.5) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                    if data.get("service") == "knight-account-worker":
                        return f"{base}/api/knight-account"
        except (URLError, TimeoutError, OSError, json.JSONDecodeError):
            continue
    return None


def test_live_local_worker_e2e_videoforge_flow(tmp_path: Path):
    worker_url = _resolve_live_worker_url()
    if not worker_url:
        pytest.skip("Local Knight Account Worker dev:mock server is not running")

    machine_id = compute_machine_id(f"vf-e2e-{uuid.uuid4().hex}")
    session_file = tmp_path / "knight_session.json"
    kb = KnightBillingClient(api_base=worker_url, machine_id=machine_id, session_file=session_file)

    # 1. Claim 3 free non-narrated renders
    trial = kb.claim_trial()
    assert trial.get("ok") is True, trial
    assert int(trial.get("free_trial_remaining", 0)) == 3

    # 2. Narration (require_paid_only=True) MUST be rejected with 402 on trial-only machine
    nar_res = kb.reserve(credits=1, require_paid_only=True)
    assert nar_res.get("ok") is False
    assert nar_res.get("http_status") == 402 or nar_res.get("payment_required") is True

    # 3. Non-narrated render reserve -> release preserves trial count (3)
    res_rel = kb.reserve(credits=1, require_paid_only=False)
    assert res_rel.get("ok") is True and res_rel.get("reservation_id"), res_rel
    rel = kb.release(res_rel["reservation_id"])
    assert rel.get("ok") is True, rel
    st_after_rel = kb.status()
    assert int(st_after_rel.get("free_trial_remaining", 0)) == 3

    # 4. Non-narrated render reserve -> commit consumes 1 trial render (leaving 2)
    res_com = kb.reserve(credits=1, require_paid_only=False)
    assert res_com.get("ok") is True and res_com.get("reservation_id"), res_com
    com = kb.commit(res_com["reservation_id"])
    assert com.get("ok") is True, com
    st_after_com = kb.status()
    assert int(st_after_com.get("free_trial_remaining", 0)) == 2

    # 5. Checkout creation (vf_credits_3) + confirm_session credits 3 paid credits
    chk = kb.create_checkout(
        credits=3,
        email=f"vf-{uuid.uuid4().hex[:8]}@example.com",
        success_url="http://127.0.0.1:5055/?payment=success&session_id={CHECKOUT_SESSION_ID}",
        cancel_url="http://127.0.0.1:5055/?payment=cancel",
    )
    assert chk.get("ok") is True and chk.get("session_id"), chk
    conf = kb.confirm_session(chk["session_id"])
    assert conf.get("ok") is True, conf
    assert int(conf.get("paid_credits", 0)) >= 3

    # 6. Now narration (require_paid_only=True) succeeds and commits 1 paid credit
    nar_ok = kb.reserve(credits=1, require_paid_only=True)
    assert nar_ok.get("ok") is True and nar_ok.get("reservation_id"), nar_ok
    nar_commit = kb.commit(nar_ok["reservation_id"])
    assert nar_commit.get("ok") is True, nar_commit
