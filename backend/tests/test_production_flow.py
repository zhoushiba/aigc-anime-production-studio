"""AIGC 生成 / 素材库 / 合成单 / 审核 / 看板 相关用例（覆盖真实生成产物与导出文件）。"""

from __future__ import annotations

import json
import socket
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import SessionLocal
from app.models import GenerationRequestRecord, GenerationTask


def _create_task(client: TestClient, auth: dict[str, str], **overrides) -> dict:
    payload = {
        "prompt": "silver haired girl on a lighthouse, cel shading anime style, cinematic lighting",
        "negative_prompt": "lowres, bad anatomy",
        "kind": "text2image",
        "params": {"steps": 20, "cfg_scale": 6.5},
    }
    payload.update(overrides)
    response = client.post("/api/generation/tasks", headers=auth, json=payload)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_generation_providers(client: TestClient, auth: dict[str, str]) -> None:
    response = client.get("/api/generation/providers", headers=auth)
    assert response.status_code == 200
    providers = {item["name"]: item for item in response.json()["data"]["items"]}
    assert providers["mock"]["available"] is True
    assert providers["mock"]["requires_network"] is False


def test_generation_task_succeeds_and_writes_file(
    client: TestClient, auth: dict[str, str], demo_episode: dict, demo_shots: list[dict]
) -> None:
    shot = demo_shots[0]
    task = _create_task(
        client,
        auth,
        series_id=demo_episode["series_id"],
        episode_id=demo_episode["id"],
        shot_id=shot["id"],
        seed=20240501,
    )
    assert task["status"] == "succeeded", task
    assert task["progress"] == 100
    assert task["asset_id"]
    assert task["duration_ms"] >= 0

    asset = client.get(f"/api/assets/{task['asset_id']}", headers=auth).json()["data"]
    assert asset["status"] == "candidate"
    assert asset["width"] > 0 and asset["height"] > 0
    assert asset["file_size"] > 0
    assert asset["url"].startswith("/media/")

    stored = Path(settings.storage_dir) / asset["file_path"]
    assert stored.exists() and stored.stat().st_size > 1000
    thumb = Path(settings.storage_dir) / asset["thumb_url"].replace("/media/", "")
    assert thumb.exists()

    shot_after = client.get(f"/api/shots/{shot['id']}", headers=auth).json()["data"]
    assert shot_after["asset_id"] == asset["id"]
    assert shot_after["status"] == "generated"


def test_generation_task_detail_is_finished(client: TestClient, auth: dict[str, str]) -> None:
    task = _create_task(client, auth)
    detail = client.get(f"/api/generation/tasks/{task['id']}", headers=auth).json()["data"]
    assert detail["finished"] is True
    assert detail["status"] in ("succeeded", "failed", "timeout")


def test_generation_timeout_marker(client: TestClient, auth: dict[str, str]) -> None:
    # 固定一个独立 seed：V1.1 幂等哈希包含 seed，避免与前面默认请求（seed=None）哈希相同
    task = _create_task(client, auth, params={"force_timeout": True}, seed=20240502)
    assert task["status"] == "timeout"
    assert "超时" in task["error"]


def test_generation_unknown_provider_fails(client: TestClient, auth: dict[str, str]) -> None:
    task = _create_task(client, auth, provider="no_such_provider")
    assert task["status"] == "failed"
    assert task["error"]


def test_cannot_cancel_finished_task(client: TestClient, auth: dict[str, str]) -> None:
    task = _create_task(client, auth)
    response = client.post(f"/api/generation/tasks/{task['id']}/cancel", headers=auth)
    assert response.status_code == 409
    assert response.json()["code"] == 40900


def test_task_retry(client: TestClient, auth: dict[str, str]) -> None:
    task = _create_task(client, auth)
    response = client.post(f"/api/generation/tasks/{task['id']}/retry", headers=auth, json={"params": {"steps": 12}})
    assert response.status_code == 200, response.text
    new_task = response.json()["data"]
    assert new_task["id"] != task["id"]
    assert new_task["params"]["steps"] == 12


def test_assets_list_stats_and_filters(client: TestClient, auth: dict[str, str], demo_episode: dict) -> None:
    listed = client.get("/api/assets", headers=auth, params={"episode_id": demo_episode["id"], "size": 50})
    assert listed.status_code == 200
    data = listed.json()["data"]
    assert data["total"] >= 2

    stats = client.get("/api/assets/stats", headers=auth).json()["data"]
    assert stats["total"] >= 2
    assert stats["selected"] >= 1
    assert stats["avg_rating"] >= 0


def test_asset_rate_and_rename(client: TestClient, auth: dict[str, str], demo_episode: dict) -> None:
    assets = client.get("/api/assets", headers=auth, params={"episode_id": demo_episode["id"]}).json()["data"]["items"]
    asset = assets[0]
    rated = client.post(f"/api/assets/{asset['id']}/rate", headers=auth, json={"score": 5, "comment": "光影很好"})
    assert rated.status_code == 200
    assert rated.json()["data"]["rating"] == 5

    renamed = client.patch(f"/api/assets/{asset['id']}", headers=auth, json={"title": "灯塔特写 v2"})
    assert renamed.json()["data"]["title"] == "灯塔特写 v2"


def test_asset_revise_creates_new_asset(client: TestClient, auth: dict[str, str], demo_episode: dict) -> None:
    assets = client.get("/api/assets", headers=auth, params={"episode_id": demo_episode["id"]}).json()["data"]["items"]
    asset = assets[0]
    response = client.post(
        f"/api/assets/{asset['id']}/revise",
        headers=auth,
        json={"issues": ["hand_broken", "blurry"], "note": "手部需要修"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert "perfect detailed hands" in data["revision"]["fix_prompt"]
    assert data["revision"]["issues"] == ["hand_broken", "blurry"]
    assert data["task"]["status"] == "succeeded"
    assert data["new_asset"]["id"] != asset["id"]

    history = client.get(f"/api/assets/{asset['id']}/revisions", headers=auth).json()["data"]
    assert history["total"] >= 1


def test_asset_batch_select(client: TestClient, auth: dict[str, str], demo_episode: dict) -> None:
    assets = client.get("/api/assets", headers=auth, params={"episode_id": demo_episode["id"]}).json()["data"]["items"]
    ids = [item["id"] for item in assets[:2]]
    response = client.post("/api/assets/batch", headers=auth, json={"ids": ids, "action": "select"})
    assert response.status_code == 200, response.text
    assert all(item["status"] == "selected" for item in response.json()["data"]["updated"])


def test_timeline_autofill_and_summary(client: TestClient, auth: dict[str, str], demo_episode: dict) -> None:
    response = client.get(f"/api/episodes/{demo_episode['id']}/timeline", headers=auth)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["summary"]["shot_count"] >= 8
    assert data["summary"]["total_duration"] > 0
    assert data["timeline"]["name"]

    refilled = client.post(f"/api/episodes/{demo_episode['id']}/timeline/auto-fill", headers=auth)
    assert refilled.status_code == 200
    assert refilled.json()["data"]["summary"]["shot_count"] >= data["summary"]["shot_count"]


def test_timeline_item_update_and_move(client: TestClient, auth: dict[str, str], demo_episode: dict) -> None:
    items = client.get(f"/api/episodes/{demo_episode['id']}/timeline", headers=auth).json()["data"]["items"]
    item = items[1]
    patched = client.patch(
        f"/api/timeline-items/{item['id']}",
        headers=auth,
        json={"subtitle": "林澈：灯塔还亮着。", "transition": "dissolve", "duration_seconds": 6.5},
    )
    assert patched.status_code == 200
    assert patched.json()["data"]["transition"] == "dissolve"

    moved = client.post(f"/api/timeline-items/{item['id']}/move", headers=auth, json={"direction": "up"})
    assert moved.status_code == 200
    assert [row["seq"] for row in moved.json()["data"]["items"]] == list(
        range(1, len(moved.json()["data"]["items"]) + 1)
    )


def test_export_all_formats(client: TestClient, auth: dict[str, str], demo_episode: dict) -> None:
    csv_resp = client.get(f"/api/episodes/{demo_episode['id']}/export", headers=auth, params={"format": "csv"})
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.headers["content-type"]
    assert "镜号" in csv_resp.content.decode("utf-8-sig")

    json_resp = client.get(f"/api/episodes/{demo_episode['id']}/export", headers=auth, params={"format": "json"})
    assert json_resp.status_code == 200
    assert "shots" in json_resp.json()

    srt_resp = client.get(f"/api/episodes/{demo_episode['id']}/export", headers=auth, params={"format": "srt"})
    assert srt_resp.status_code == 200
    assert "-->" in srt_resp.content.decode("utf-8")

    zip_resp = client.get(f"/api/episodes/{demo_episode['id']}/export", headers=auth, params={"format": "zip"})
    assert zip_resp.status_code == 200
    assert zip_resp.content[:2] == b"PK"


def test_export_job_and_download(client: TestClient, auth: dict[str, str], demo_episode: dict) -> None:
    created = client.post(f"/api/episodes/{demo_episode['id']}/exports", headers=auth, json={"format": "zip"})
    assert created.status_code == 200, created.text
    job = created.json()["data"]
    assert job["payload"]["format"] == "zip"
    assert job["payload"]["shot_count"] >= 8

    downloaded = client.get(f"/api/exports/{job['id']}/download", headers=auth)
    assert downloaded.status_code == 200
    assert downloaded.content[:2] == b"PK"


def test_quality_checklist(client: TestClient, auth: dict[str, str], demo_episode: dict) -> None:
    response = client.get(f"/api/episodes/{demo_episode['id']}/checklist", headers=auth)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["total"] == 8
    first = data["items"][0]
    patched = client.patch(
        f"/api/checklist/{first['id']}", headers=auth, json={"checked": True, "note": "已逐镜头核对发型与瞳色"}
    )
    assert patched.status_code == 200
    assert patched.json()["data"]["checked"] is True
    assert patched.json()["data"]["checked_by"] == "林导"


def test_reviews_pending_and_decide(client: TestClient, auth: dict[str, str]) -> None:
    listed = client.get("/api/reviews", headers=auth, params={"status": "pending"}).json()["data"]
    assert listed["total"] >= 1
    review = listed["items"][0]

    decided = client.post(
        f"/api/reviews/{review['id']}/decide", headers=auth, json={"approve": True, "comment": "分镜节奏可以，进入生成"}
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["data"]["status"] == "approved"
    assert decided.json()["data"]["reviewer_name"] == "林导"

    again = client.post(f"/api/reviews/{review['id']}/decide", headers=auth, json={"approve": False})
    assert again.status_code == 409


def test_review_submit_for_asset(client: TestClient, auth: dict[str, str], demo_episode: dict) -> None:
    asset = client.get("/api/assets", headers=auth, params={"episode_id": demo_episode["id"]}).json()["data"]["items"][0]
    created = client.post(
        "/api/reviews",
        headers=auth,
        json={"target_type": "asset", "target_id": asset["id"], "title": "素材复审", "comment": "请确认手部"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["data"]["status"] == "pending"
    stats = client.get("/api/reviews/stats", headers=auth).json()["data"]
    assert stats["total"] >= 2


def test_generation_stats(client: TestClient, auth: dict[str, str]) -> None:
    stats = client.get("/api/generation/stats", headers=auth).json()["data"]
    assert stats["total"] >= 1
    assert 0 <= stats["success_rate"] <= 100
    assert stats["by_status"]


def test_dashboard_overview_and_trend(client: TestClient, auth: dict[str, str]) -> None:
    overview = client.get("/api/dashboard/overview", headers=auth)
    assert overview.status_code == 200, overview.text
    data = overview.json()["data"]
    assert data["series_total"] >= 1
    assert data["shot_total"] >= 8
    assert data["tasks"]["total"] >= 1
    assert data["assets"]["total"] >= 2
    assert data["series_progress"]
    assert data["recent_tasks"]

    trend = client.get("/api/dashboard/trend", headers=auth, params={"days": 7})
    assert trend.status_code == 200
    items = trend.json()["data"]["items"]
    assert len(items) == 7
    assert items[-1]["total"] >= 1


# ---------------- V1.1：生成幂等 / 素材复用 / 错误分类 ----------------


def _free_tcp_port() -> int:
    """取一个当前空闲的本地端口；套接字关闭后连接会立刻失败，用来模拟复用服务不可达。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _reuse_check_server(response: dict) -> Iterator[tuple[str, list[dict]]]:
    """启动极简 /api/v1/reuse/check 服务：记录请求体并返回固定命中结果。"""
    requests: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定命名
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            requests.append({"path": self.path, "body": body})
            payload = json.dumps(response).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: object, **kwargs: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host}:{port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_idempotency_header_returns_existing_task(client: TestClient, auth: dict[str, str]) -> None:
    key = f"idem-header-{uuid.uuid4().hex}"
    prompt = f"idempotency header {uuid.uuid4().hex}"
    headers = {**auth, "Idempotency-Key": key}
    payload = {"prompt": prompt, "kind": "text2image"}

    first = client.post("/api/v1/generation/tasks", headers=headers, json=payload)
    assert first.status_code == 200, first.text
    first_data = first.json()["data"]
    assert first_data["reused_existing"] is False
    assert first_data["task_id"] == first_data["id"]

    second = client.post("/api/v1/generation/tasks", headers=headers, json=payload)
    assert second.status_code == 200, second.text
    second_data = second.json()["data"]
    assert second_data["id"] == first_data["id"]
    assert second_data["task_id"] == first_data["id"]
    assert second_data["reused_existing"] is True

    with SessionLocal() as db:
        task_count = db.query(GenerationTask).filter(GenerationTask.prompt == prompt).count()
        request_count = db.query(GenerationRequestRecord).filter(GenerationRequestRecord.task_id == first_data["id"]).count()
    assert task_count == 1
    assert request_count == 1


def test_idempotency_body_key_is_supported(client: TestClient, auth: dict[str, str]) -> None:
    key = f"idem-body-{uuid.uuid4().hex}"
    prompt = f"idempotency body {uuid.uuid4().hex}"
    payload = {"prompt": prompt, "kind": "text2image", "idempotency_key": key}

    first = client.post("/api/generation/tasks", headers=auth, json=payload)
    assert first.status_code == 200, first.text
    second = client.post("/api/generation/tasks", headers=auth, json=payload)
    assert second.status_code == 200, second.text

    first_data = first.json()["data"]
    second_data = second.json()["data"]
    assert first_data["reused_existing"] is False
    assert second_data["reused_existing"] is True
    assert second_data["id"] == first_data["id"]


def test_default_hash_dedupes_identical_requests(client: TestClient, auth: dict[str, str]) -> None:
    payload = {
        "prompt": f"default hash dedupe {uuid.uuid4().hex}",
        "negative_prompt": "lowres, bad anatomy",
        "kind": "text2image",
        "seed": 20261211,
        "params": {"steps": 20, "cfg_scale": 6.5},
    }
    first = client.post("/api/generation/tasks", headers=auth, json=payload)
    assert first.status_code == 200, first.text
    second = client.post("/api/generation/tasks", headers=auth, json=payload)
    assert second.status_code == 200, second.text

    first_data = first.json()["data"]
    second_data = second.json()["data"]
    assert first_data["reused_existing"] is False
    assert second_data["reused_existing"] is True
    assert second_data["id"] == first_data["id"]


def test_material_reuse_hit_skips_provider(
    client: TestClient, auth: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt = f"material reuse hit {uuid.uuid4().hex}"
    reused_url = "http://material-hub.test/reuse/paris-beach.png"
    with _reuse_check_server({"hit": True, "asset_url": reused_url, "score": 0.87}) as (base, requests):
        monkeypatch.setattr(settings, "material_hub_url", base)
        # provider 故意给一个不存在的名字：只要命中复用就不会走 provider，任务仍成功
        data = _create_task(client, auth, prompt=prompt, provider="no_such_provider")

    assert data["status"] == "succeeded", data
    assert data["material_asset_url"] == reused_url
    assert data["reuse_score"] == 0.87
    assert data["cost_saved"] == 0.0
    assert data["asset_id"] is None
    assert len(requests) == 1
    assert requests[0]["path"] == "/api/v1/reuse/check"
    assert requests[0]["body"] == {"prompt": prompt, "kind": "text2image", "min_score": 0.35}


def test_material_reuse_unreachable_fails_open(
    client: TestClient, auth: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt = f"material reuse unreachable {uuid.uuid4().hex}"
    monkeypatch.setattr(settings, "material_hub_url", f"http://127.0.0.1:{_free_tcp_port()}")
    monkeypatch.setattr(settings, "material_hub_timeout_ms", 200)

    data = _create_task(client, auth, prompt=prompt)
    assert data["status"] == "succeeded", data
    assert data["material_asset_url"] == ""
    assert data["reuse_score"] is None


def test_timeout_error_class(client: TestClient, auth: dict[str, str]) -> None:
    data = _create_task(
        client,
        auth,
        prompt=f"timeout class {uuid.uuid4().hex}",
        params={"force_timeout": True},
    )
    assert data["status"] == "timeout"
    assert data["error_class"] == "timeout"


def test_invalid_error_class_blocks_retry(client: TestClient, auth: dict[str, str]) -> None:
    data = _create_task(
        client,
        auth,
        prompt=f"invalid class {uuid.uuid4().hex}",
        provider="no_such_provider",
    )
    assert data["status"] == "failed"
    assert data["error_class"] == "invalid"

    response = client.post(f"/api/generation/tasks/{data['id']}/retry", headers=auth, json={"params": {"steps": 12}})
    assert response.status_code == 409
    assert response.json()["code"] == 40900
