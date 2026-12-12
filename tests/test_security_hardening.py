import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.services.email_delivery import EmailDeliveryService


def _login(client: TestClient, username: str, password: str, **extra):
    return client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password, **extra},
    )


def test_xff_ignored_when_trust_proxy_disabled(auth_client: TestClient, seeded_db, fake_redis):
    from app.services.blocklist_manager import BlocklistManager

    BlocklistManager(fake_redis).block_ip("203.0.113.50", ttl=60)
    response = auth_client.post(
        "/api/v1/auth/login",
        json={"username": "demo1", "password": settings.seed_demo1_password},
        headers={"X-Forwarded-For": "203.0.113.50"},
    )
    assert response.status_code == 200


def test_xff_honored_when_trust_proxy_enabled(
    auth_client: TestClient, seeded_db, fake_redis, monkeypatch
):
    from app.services.blocklist_manager import BlocklistManager

    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    BlocklistManager(fake_redis).block_ip("203.0.113.50", ttl=60)
    response = auth_client.post(
        "/api/v1/auth/login",
        json={"username": "demo1", "password": settings.seed_demo1_password},
        headers={"X-Forwarded-For": "203.0.113.50"},
    )
    assert response.status_code == 403
    assert response.json()["status"] == "blocked"


def test_password_spray_triggers_block(
    auth_client: TestClient, seeded_db, monkeypatch
):
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    headers = {"X-Forwarded-For": "203.0.113.99"}
    usernames = ["demo1", "demo2", "admin", "nobody", "guest", "root", "alice", "bob"]

    saw_invalid = False
    for username in usernames:
        response = _login(auth_client, username, "wrong-password", headers=headers)
        if response.status_code == 401:
            saw_invalid = True
            assert response.json()["status"] == "invalid_credentials"
        else:
            assert response.status_code == 403
            assert response.json()["status"] == "blocked"
            break
    else:
        assert saw_invalid

    response = _login(auth_client, "demo1", settings.seed_demo1_password, headers=headers)
    assert response.status_code == 403
    assert response.json()["status"] == "blocked"


def test_mfa_send_rate_limited(auth_client: TestClient, seeded_db, monkeypatch):
    monkeypatch.setattr(settings, "mfa_auto_send", False)
    monkeypatch.setattr(settings, "rate_limit_mfa_send_per_min", 1)
    monkeypatch.setattr(
        EmailDeliveryService,
        "send_login_code",
        lambda self, _to, _otp: (True, None),
    )
    login = _login(auth_client, "demo2", settings.seed_demo2_password)
    challenge_id = login.json()["challenge_id"]

    first = auth_client.post("/api/v1/auth/mfa/send", json={"challenge_id": challenge_id})
    assert first.status_code == 200

    second = auth_client.post("/api/v1/auth/mfa/send", json={"challenge_id": challenge_id})
    assert second.status_code == 429
    assert second.json()["status"] == "rate_limited"


def test_mfa_send_rate_limited_per_user(
    auth_client: TestClient, seeded_db, fake_redis, monkeypatch
):
    from app.db.models import User

    monkeypatch.setattr("app.services.rate_limiter.time.time", lambda: 120.0)
    monkeypatch.setattr(settings, "mfa_always_required", True)
    monkeypatch.setattr(settings, "rate_limit_mfa_send_per_user_per_min", 1)
    monkeypatch.setattr(settings, "rate_limit_mfa_send_per_min", 100)
    monkeypatch.setattr(
        EmailDeliveryService,
        "send_login_code",
        lambda self, _to, _otp: (True, None),
    )

    first = _login(auth_client, "demo2", settings.seed_demo2_password)
    assert first.status_code == 200
    assert first.json()["status"] == "mfa_required"
    assert first.json().get("delivery_targets")

    user = seeded_db.query(User).filter(User.username == "demo2").one()
    first_challenge = first.json()["challenge_id"]
    fake_redis.delete(f"mfa:pending:user:{user.id}")
    fake_redis.delete(f"mfa:challenge:{first_challenge}")
    fake_redis.delete(f"mfa:otp:{first_challenge}")

    second = _login(auth_client, "demo2", settings.seed_demo2_password)
    assert second.status_code == 200
    body = second.json()
    assert body["status"] == "mfa_required"
    assert not body.get("delivery_targets")
    assert "Too many MFA requests" in body["message"]


def test_mfa_send_route_rate_limited_per_user(auth_client: TestClient, seeded_db, monkeypatch):
    monkeypatch.setattr(settings, "mfa_auto_send", False)
    monkeypatch.setattr(settings, "rate_limit_mfa_send_per_user_per_min", 1)
    monkeypatch.setattr(settings, "rate_limit_mfa_send_per_min", 100)
    monkeypatch.setattr(settings, "rate_limit_mfa_send_per_challenge", 100)
    monkeypatch.setattr(
        EmailDeliveryService,
        "send_login_code",
        lambda self, _to, _otp: (True, None),
    )

    login = _login(auth_client, "demo2", settings.seed_demo2_password)
    challenge_id = login.json()["challenge_id"]

    first = auth_client.post("/api/v1/auth/mfa/send", json={"challenge_id": challenge_id})
    assert first.status_code == 200

    second = auth_client.post("/api/v1/auth/mfa/send", json={"challenge_id": challenge_id})
    assert second.status_code == 429
    assert second.json()["status"] == "rate_limited"
    assert "account" in second.json()["message"].lower()


def test_mfa_send_blocked_ip(auth_client: TestClient, seeded_db, fake_redis, monkeypatch):
    from app.services.blocklist_manager import BlocklistManager

    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    headers = {"X-Forwarded-For": "198.51.100.20"}
    login = auth_client.post(
        "/api/v1/auth/login",
        json={"username": "demo2", "password": settings.seed_demo2_password},
        headers=headers,
    )
    challenge_id = login.json()["challenge_id"]
    BlocklistManager(fake_redis).block_ip("198.51.100.20", ttl=60)
    response = auth_client.post(
        "/api/v1/auth/mfa/send",
        json={"challenge_id": challenge_id},
        headers=headers,
    )
    assert response.status_code == 403
    assert response.json()["status"] == "blocked"


def test_mfa_pending_blocks_login_bypass_with_forged_keystroke(
    auth_client: TestClient, seeded_db
):
    first = _login(auth_client, "demo2", settings.seed_demo2_password)
    assert first.json()["status"] == "mfa_required"
    challenge_id = first.json()["challenge_id"]

    forged = {
        "keystroke": {
            "present": True,
            "timing": {
                "dwell_times": [95, 92, 98],
                "flight_times": [110, 108, 112],
            },
        }
    }
    second = _login(
        auth_client,
        "demo2",
        settings.seed_demo2_password,
        **forged,
    )
    body = second.json()
    assert second.status_code == 200
    assert body["status"] == "mfa_required"
    assert body["challenge_id"] == challenge_id
    assert "session_id" not in second.cookies


def test_mfa_send_rejects_ip_mismatch(auth_client: TestClient, seeded_db, monkeypatch):
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    login_headers = {"X-Forwarded-For": "198.51.100.30"}
    login = auth_client.post(
        "/api/v1/auth/login",
        json={"username": "demo2", "password": settings.seed_demo2_password},
        headers=login_headers,
    )
    challenge_id = login.json()["challenge_id"]
    response = auth_client.post(
        "/api/v1/auth/mfa/send",
        json={"challenge_id": challenge_id},
        headers={"X-Forwarded-For": "198.51.100.31"},
    )
    assert response.status_code == 400
    assert response.json()["status"] == "invalid_challenge"


def test_login_audit_includes_latency(auth_client: TestClient, seeded_db):
    keystroke = {
        "keystroke": {
            "present": True,
            "timing": {
                "dwell_times": [95, 92, 98],
                "flight_times": [110, 108, 112],
            },
        }
    }
    _login(
        auth_client,
        "demo1",
        settings.seed_demo1_password,
        **keystroke,
    )
    admin_login = auth_client.post(
        "/api/v1/auth/login",
        json={
            "username": "admin",
            "password": settings.seed_admin_password,
            **keystroke,
        },
    )
    session_id = admin_login.cookies.get("session_id")
    events = auth_client.get("/admin/api/events", cookies={"session_id": session_id})
    assert events.status_code == 200
    login_events = [e for e in events.json()["events"] if e["event_type"] == "login_success"]
    assert login_events
    assert "latency_ms" in login_events[0]["payload"]


def test_nine_digit_not_auto_provisioned(auth_client: TestClient, seeded_db):
    response = _login(auth_client, "998877665", "SomePass1!")
    assert response.status_code == 401
    assert response.json()["status"] == "invalid_credentials"


def test_register_start_rate_limited(client: TestClient, seeded_db, monkeypatch):
    monkeypatch.setattr(settings, "nycu_oauth_client_id", "test-id")
    monkeypatch.setattr(settings, "nycu_oauth_client_secret", "test-secret")
    monkeypatch.setattr(settings, "rate_limit_register_per_min", 1)
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    headers = {"X-Forwarded-For": "203.0.113.77"}

    first = client.post("/api/v1/auth/register/start", headers=headers)
    assert first.status_code == 200

    second = client.post("/api/v1/auth/register/start", headers=headers)
    assert second.status_code == 429
