from fastapi.testclient import TestClient

from app.main import app


def test_health() -> None:
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_webhook_ignores_unknown_event() -> None:
    client = TestClient(app)
    resp = client.post("/webhook/gitlab", json={})
    assert resp.status_code == 202
    assert resp.json()["ignored"] is True
