import io
import time
import uuid

import httpx
from PIL import Image
import pytest

BASE_URL = "http://127.0.0.1:8000"


def make_png_bytes() -> bytes:
    img = Image.new("RGB", (64, 64), color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def get_token(username: str, password: str) -> str:
    resp = httpx.post(
        f"{BASE_URL}/auth/token",
        data={"username": username, "password": password},
    )
    assert resp.status_code == 200
    return resp.json()["access_token"]


def test_unauthenticated_returns_401():
    resp = httpx.get(f"{BASE_URL}/requests")
    assert resp.status_code == 401


def test_invalid_input_returns_422():
    token = get_token("admin", "admin123")
    resp = httpx.post(
        f"{BASE_URL}/requests",
        headers={"Authorization": f"Bearer {token}"},
        json={"title": "a", "description": "no"},  # violates min_length
    )
    assert resp.status_code == 422


def test_viewer_cannot_read_other_users_request():
    admin_token = get_token("admin", "admin123")
    viewer_token = get_token("viewer1", "viewer123")

    created = httpx.post(
        f"{BASE_URL}/requests",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"title": "Admin Bracket", "description": "Validate bracket BOM dimensions."},
    )
    assert created.status_code == 201
    req_id = created.json()["id"]

    viewer_get = httpx.get(
        f"{BASE_URL}/requests/{req_id}",
        headers={"Authorization": f"Bearer {viewer_token}"},
    )
    assert viewer_get.status_code == 404


def test_idempotency_and_conflict():
    token = get_token("admin", "admin123")
    req = httpx.post(
        f"{BASE_URL}/requests",
        headers={"Authorization": f"Bearer {token}"},
        json={"title": "Idempotency Test", "description": "Check CAD BOM."},
    ).json()
    req_id = req["id"]
    idem_key = str(uuid.uuid4())
    png = make_png_bytes()

    r1 = httpx.post(
        f"{BASE_URL}/requests/{req_id}/runs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": idem_key},
        files={"file": ("cad.png", png, "image/png")},
        data={"prompt": "Check CAD BOM."},
    )
    assert r1.status_code == 202
    run_id = r1.json()["run_id"]
    assert "status_url" in r1.json()

    # Same key + same payload -> same run_id
    r2 = httpx.post(
        f"{BASE_URL}/requests/{req_id}/runs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": idem_key},
        files={"file": ("cad.png", png, "image/png")},
        data={"prompt": "Check CAD BOM."},
    )
    assert r2.status_code == 202
    assert r2.json()["run_id"] == run_id

    # Same key + different payload -> 409 Conflict
    r3 = httpx.post(
        f"{BASE_URL}/requests/{req_id}/runs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": idem_key},
        files={"file": ("cad.png", png, "image/png")},
        data={"prompt": "DIFFERENT PROMPT"},
    )
    assert r3.status_code == 409


def test_happy_path_reaches_succeeded_with_traceable_steps():
    token = get_token("admin", "admin123")
    req = httpx.post(
        f"{BASE_URL}/requests",
        headers={"Authorization": f"Bearer {token}"},
        json={"title": "Mock CAD Check", "description": "Inspect bracket CAD drawing and BOM."},
    ).json()

    r = httpx.post(
        f"{BASE_URL}/requests/{req['id']}/runs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid.uuid4())},
        files={"file": ("cad.png", make_png_bytes(), "image/png")},
        data={"prompt": "Inspect bracket CAD drawing and BOM."},
    )
    assert r.status_code == 202
    run_id = r.json()["run_id"]

    # Poll until worker finishes
    status_val = None
    for _ in range(20):
        poll = httpx.get(
            f"{BASE_URL}/runs/{run_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        status_val = poll.json()["status"]
        if status_val in ("succeeded", "needs_review", "needs_input", "failed"):
            break
        time.sleep(0.5)

    assert status_val == "succeeded"

    steps = httpx.get(
        f"{BASE_URL}/runs/{run_id}/steps",
        headers={"Authorization": f"Bearer {token}"},
    ).json()
    roles = [s["role"] for s in steps]
    assert "analyzer_prompt" in roles
    assert "planner" in roles
    assert "analyzer_vision" in roles
    assert "reviewer" in roles


def test_missing_info_returns_needs_input():
    token = get_token("admin", "admin123")
    req = httpx.post(
        f"{BASE_URL}/requests",
        headers={"Authorization": f"Bearer {token}"},
        json={"title": "Out of Scope", "description": "Tell me a joke about weather."},
    ).json()

    r = httpx.post(
        f"{BASE_URL}/requests/{req['id']}/runs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid.uuid4())},
        files={"file": ("cad.png", make_png_bytes(), "image/png")},
        data={"prompt": "Tell me a joke about weather."},
    )
    run_id = r.json()["run_id"]

    for _ in range(20):
        poll = httpx.get(
            f"{BASE_URL}/runs/{run_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        if poll.json()["status"] != "queued" and poll.json()["status"] != "running":
            assert poll.json()["status"] == "needs_input"
            return
        time.sleep(0.5)
    pytest.fail("Run did not reach needs_input in time")
