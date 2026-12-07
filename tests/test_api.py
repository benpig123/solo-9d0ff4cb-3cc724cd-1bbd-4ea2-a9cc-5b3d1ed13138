"""HTTP 层测试：/health、/docs、/plan 的状态码与错误格式。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import SWAP_EXAMPLE, app

client = TestClient(app)


def test_health():
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "volume-migration-planner"}


def test_docs_available():
    resp = client.get("/docs")
    assert resp.status_code == 200
    assert "swagger" in resp.text.lower()
    openapi = client.get("/openapi.json").json()
    assert "/plan" in openapi["paths"]


def test_root_redirects_to_docs():
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code in (307, 302)
    assert resp.headers["location"] == "/docs"


def test_plan_full_capacity_swap_over_http():
    resp = client.post("/plan", json=SWAP_EXAMPLE)
    assert resp.status_code == 200
    body = resp.json()
    assert body["solvable"] is True
    assert body["summary"]["total_batches"] == 1
    assert len(body["batches"][0]["pods"]) == 2


def test_plan_ready_floor_unsolvable_over_http():
    payload = {
        **SWAP_EXAMPLE,
        "workloads": [
            {"name": "db-a", "current_ready": 1, "min_ready": 1},
            {"name": "db-b", "current_ready": 1, "min_ready": 0},
        ],
    }
    resp = client.post("/plan", json=payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["solvable"] is False
    assert body["batches"] == []
    assert body["blockers"] is not None
    assert any(
        x["workload"] == "db-a" for x in body["blockers"]["stuck_workloads"]
    )


def test_plan_validation_error_returns_422():
    resp = client.post("/plan", json={"pods": [], "nodes": [], "workloads": []})
    assert resp.status_code == 422


def test_plan_business_validation_error_returns_422():
    payload = {
        **SWAP_EXAMPLE,
        "pods": [
            {
                **SWAP_EXAMPLE["pods"][0],
                "target_node": "node-1",  # 源 == 目标
            },
            SWAP_EXAMPLE["pods"][1],
        ],
    }
    resp = client.post("/plan", json=payload)
    assert resp.status_code == 422
    assert "无需迁移" in resp.json()["detail"]
