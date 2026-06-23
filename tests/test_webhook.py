"""Unit tests for the webhook handler — covering the early-exit branches
that don't require database state.
"""
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def _payload(status: str = "failed", commit_msg: str = "real commit") -> dict:
    return {
        "object_attributes": {
            "id": 999,
            "status": status,
            "ref": "main",
            "sha": "deadbeef" * 5,
        },
        "project": {"id": 1, "name": "demo"},
        "commit": {"id": "deadbeef", "message": commit_msg},
    }


def test_ignores_non_pipeline_events() -> None:
    resp = client.post(
        "/webhook/gitlab",
        json=_payload(),
        headers={"X-Gitlab-Event": "Push Hook", "X-Gitlab-Token": "x"},
    )
    assert resp.status_code == 202
    assert resp.json()["ignored"] is True
    assert "unsupported event" in resp.json()["reason"]


def test_ignores_non_failed_pipelines() -> None:
    resp = client.post(
        "/webhook/gitlab",
        json=_payload(status="success"),
        headers={"X-Gitlab-Event": "Pipeline Hook", "X-Gitlab-Token": "x"},
    )
    assert resp.status_code == 202
    assert resp.json()["ignored"] is True
    assert "status" in resp.json()["reason"]


def test_loop_guard_skips_own_heal_commits() -> None:
    resp = client.post(
        "/webhook/gitlab",
        json=_payload(commit_msg="auto-fix compile error\n\nX-Self-Healer: true"),
        headers={"X-Gitlab-Event": "Pipeline Hook", "X-Gitlab-Token": "x"},
    )
    assert resp.status_code == 202
    body = resp.json()
    assert body["ignored"] is True
    assert "heal-commit" in body["reason"]


def test_rejects_malformed_payload() -> None:
    bad = {"object_attributes": {"status": "failed"}, "project": {}, "commit": {}}
    resp = client.post(
        "/webhook/gitlab",
        json=bad,
        headers={"X-Gitlab-Event": "Pipeline Hook", "X-Gitlab-Token": "x"},
    )
    assert resp.status_code == 400
