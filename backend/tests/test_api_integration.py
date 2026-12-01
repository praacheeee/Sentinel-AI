"""
Sentinel AI - FastAPI ASGI Integration, CORS & Non-Blocking Concurrency Tests
Tests the real FastAPI + CORSMiddleware + threadpool ASGI stack, YOLOv8n
inference schema, Vercel CORS headers, error handling, and non-blocking /healthz.
"""

import asyncio
import json
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.main import app
from app.routes import predict as predict_route

VERCEL_ORIGIN = "https://sentinel-ai-6wqc.vercel.app"
SAMPLE_POTHOLE_IMAGE = (
    REPO_ROOT / "backend" / "ai" / "runs" / "comparison" / "model_a" / "test1_annotated.jpg"
)


async def _asgi_request(
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8000),
    }

    sent_once = False

    async def receive():
        nonlocal sent_once
        if not sent_once:
            sent_once = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 500
    response_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message):
        nonlocal status_code, response_headers
        if message["type"] == "http.response.start":
            status_code = message["status"]
            response_headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in message.get("headers", [])
            }
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await app(scope, receive, send)
    return status_code, response_headers, b"".join(chunks)


def _encode_multipart(field_name: str, filename: str, content_type: str, data: bytes) -> tuple[bytes, str]:
    boundary = f"----SentinelTest{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return body, f"multipart/form-data; boundary={boundary}"


def test_healthz_responsive_and_valid_schema():
    t0 = time.perf_counter()
    status, _headers, body = asyncio.run(_asgi_request("GET", "/healthz"))
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert status == 200
    data = json.loads(body)
    assert data["status"] == "ok"
    assert "modelReady" in data
    assert data["potholeClassId"] == 3
    assert elapsed_ms < 500.0


def test_cors_preflight_allows_vercel_origin():
    status, headers, _body = asyncio.run(
        _asgi_request(
            "OPTIONS",
            "/predict",
            headers={
                "Origin": VERCEL_ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
    )
    assert status == 200
    assert headers.get("access-control-allow-origin") == VERCEL_ORIGIN


def test_predict_real_image_schema_and_cors():
    assert SAMPLE_POTHOLE_IMAGE.exists(), f"Missing test image at {SAMPLE_POTHOLE_IMAGE}"

    image_bytes = SAMPLE_POTHOLE_IMAGE.read_bytes()
    body, content_type = _encode_multipart("file", "test1_annotated.jpg", "image/jpeg", image_bytes)

    status, headers, resp_body = asyncio.run(
        _asgi_request(
            "POST",
            "/predict",
            headers={"Origin": VERCEL_ORIGIN, "Content-Type": content_type},
            body=body,
        )
    )

    assert status == 200
    assert headers.get("access-control-allow-origin") == VERCEL_ORIGIN

    data = json.loads(resp_body)
    assert data["status"] == "success"
    assert data["filename"] == "test1_annotated.jpg"
    assert data["width"] == 643
    assert data["height"] == 436
    assert data["count"] == len(data["detections"]) == 4

    summary = data["summary"]
    assert summary["primaryDefect"] == "Pothole"
    assert summary["severity"] == "Medium"
    assert summary["distinctPotholeClusters"] == 1
    assert summary["maxConfidence"] > 10.0

    for det in data["detections"]:
        assert det["damageType"] == "Pothole"
        assert det["rawClass"] == "Pothole"
        assert det["confidence"] >= 10.0
        assert set(det["boundingBox"].keys()) == {"x1", "y1", "x2", "y2"}
        assert set(det["normalizedBox"].keys()) == {"x", "y", "width", "height"}

    timings = data["timings"]
    assert set(timings.keys()) == {"decodeMs", "inferenceMs", "postprocessMs", "totalMs"}
    assert timings["totalMs"] >= 0.0


def test_predict_empty_and_invalid_image_preserves_cors():
    empty_body, empty_ct = _encode_multipart("file", "empty.jpg", "image/jpeg", b"")
    status_empty, headers_empty, _ = asyncio.run(
        _asgi_request(
            "POST",
            "/predict",
            headers={"Origin": VERCEL_ORIGIN, "Content-Type": empty_ct},
            body=empty_body,
        )
    )
    assert status_empty == 400
    assert headers_empty.get("access-control-allow-origin") == VERCEL_ORIGIN

    bad_body, bad_ct = _encode_multipart("file", "bad.jpg", "image/jpeg", b"not-an-image")
    status_bad, headers_bad, _ = asyncio.run(
        _asgi_request(
            "POST",
            "/predict",
            headers={"Origin": VERCEL_ORIGIN, "Content-Type": bad_ct},
            body=bad_body,
        )
    )
    assert status_bad == 400
    assert headers_bad.get("access-control-allow-origin") == VERCEL_ORIGIN


def test_healthz_not_blocked_during_inference(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def slow_detect_damage(image, conf=0.10, iou=0.45):
        started.set()
        release.wait(timeout=3.0)
        return {
            "detections": [],
            "count": 0,
            "timings": {"inferenceMs": 400.0, "postprocessMs": 1.0},
            "summary": {
                "primaryDefect": "No potholes detected",
                "maxConfidence": 0.0,
                "severity": "Low",
                "distinctPotholeClusters": 0,
                "severityAssessmentType": "Provisional Rule-Based Triage",
                "damageCounts": {},
                "assessmentNote": "Test response",
            },
        }

    monkeypatch.setattr(predict_route, "detect_damage", slow_detect_damage)
    image_bytes = SAMPLE_POTHOLE_IMAGE.read_bytes()
    body, content_type = _encode_multipart("file", "test1.jpg", "image/jpeg", image_bytes)

    async def scenario():
        predict_task = asyncio.create_task(
            _asgi_request(
                "POST",
                "/predict",
                headers={"Content-Type": content_type},
                body=body,
            )
        )
        # Wait on worker thread without blocking the event loop
        while not started.is_set():
            await asyncio.sleep(0.01)

        t0 = time.perf_counter()
        hz_status, _, hz_body = await _asgi_request("GET", "/healthz")
        hz_ms = (time.perf_counter() - t0) * 1000

        release.set()
        pred_status, _, _ = await predict_task
        return hz_status, json.loads(hz_body), hz_ms, pred_status

    hz_status, hz_data, hz_ms, pred_status = asyncio.run(scenario())
    assert pred_status == 200
    assert hz_status == 200
    assert hz_data["status"] == "ok"
    assert hz_ms < 100.0, f"/healthz blocked during inference ({hz_ms:.1f}ms)"
