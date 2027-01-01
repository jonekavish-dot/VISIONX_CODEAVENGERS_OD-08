"""
Comprehensive tests for IVACS V-TRACE v2.0 security hardening, bug fixes,
enhanced plate detection/OCR, watchlist, tamper-evident audit log, CSV export,
live image scanner, and Parivahan/VAHAN integration resources.
"""

import io
from unittest.mock import MagicMock
import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.app import app
from backend.database.database import init_db, verify_audit_chain
from backend.detection.plate_detector import PlateDetector
from backend.ocr.plate_ocr import PlateOCR
from backend.security import (
    mask_pii_identifier,
    mask_pii_name,
    sanitize_csv_cell,
    validate_youtube_url,
)
from backend.services.frame_processor import FrameProcessor
from backend.schemas.detection import ProcessingStatus
from backend.site_context.context_service import SiteContextService
from backend.vehicle_registry.vahan_registry import VahanVehicleRegistry


client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db():
    init_db()


def test_media_path_traversal_blocked():
    resp = client.get("/api/media?path=../../etc/passwd")
    assert resp.status_code == 403
    resp2 = client.get("/api/media?path=vtrace.db")
    assert resp2.status_code == 403


def test_youtube_url_allowlist_and_ssrf_guard():
    # Reject non-HTTPS and non-YouTube domains
    resp_http = client.post("/api/live/youtube/start", json={"url": "http://www.youtube.com/watch?v=abc"})
    assert resp_http.status_code == 400
    resp_evil = client.post("/api/live/youtube/start", json={"url": "https://169.254.169.254/latest/meta-data/"})
    assert resp_evil.status_code == 400
    # Valid HTTPS YouTube URL passes validator
    assert validate_youtube_url("https://www.youtube.com/watch?v=tmMrGbBOi1U").startswith("https://")


def test_security_headers_present():
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert "no-store" in resp.headers.get("cache-control", "")


def test_demo_start_blocks_arbitrary_local_path():
    resp = client.post("/api/demo/start?video_path=/etc/passwd")
    assert resp.status_code == 403


def test_context_service_datetime_bug_fixed():
    svc = SiteContextService()
    res = svc.evaluate_site_access(
        vehicle_id="V-CTX-TEST",
        plate="TN01AB1234",
        camera_id="CAM-01",
        timestamp=None,
        is_demo=True
    )
    assert "permit" in res and "route" in res
    assert res["zone"] == "GATE_IN"


def test_frame_processor_plate_detected_path_no_crash():
    """Regression test for UnboundLocalError crash in FrameProcessor.process_frame() when a plate IS found."""
    mock_veh_det = MagicMock()
    mock_veh_det.detect.return_value = [{
        "vehicle_class": "car",
        "vehicle_confidence": 0.92,
        "vehicle_bbox": [20, 20, 320, 220],
        "vehicle_index": 1
    }]

    dummy_plate = np.full((50, 180, 3), 240, dtype=np.uint8)
    mock_plate_det = MagicMock()
    mock_plate_det.detect_candidates_in_vehicle.return_value = [{
        "plate_bbox": [80, 150, 260, 200],
        "plate_detection_confidence": 0.91,
        "plate_crop": dummy_plate,
    }]

    mock_ocr = MagicMock()
    mock_ocr.recognize.return_value = {
        "raw_text": "TN 01 AB 1234",
        "normalized_text": "TN01AB1234",
        "ocr_confidence": 0.94,
        "plate_type": "PRIVATE_WHITE",
    }

    mock_id = MagicMock()
    id_res = MagicMock()
    id_res.vehicle_id = "V-REGRESS-1"
    id_res.similarity = 0.97
    id_res.matched = True
    id_res.event_type.value = "SAME_VEHICLE"
    id_res.canonical_plate = "TN01AB1234"
    mock_id.process_vehicle.return_value = id_res

    processor = FrameProcessor(
        vehicle_detector=mock_veh_det,
        plate_detector=mock_plate_det,
        ocr_engine=mock_ocr,
        identity_service=mock_id
    )
    frame = np.full((300, 400, 3), 255, dtype=np.uint8)
    events, annotated = processor.process_frame(frame, frame_number=7, camera_id="CAM-01", save_evidence=False)
    assert len(events) == 1
    assert events[0].status == ProcessingStatus.DETECTED
    assert events[0].plate == "TN01AB1234"
    assert events[0].plate_type == "PRIVATE_WHITE"
    assert events[0].vehicle_color == "WHITE"
    assert annotated is not None


def test_enhanced_ocr_plate_classification_and_formats():
    ocr = PlateOCR()
    # Yellow commercial plate classification
    yellow = np.full((60, 200, 3), (20, 220, 240), dtype=np.uint8)
    assert ocr.classify_plate_type(yellow) == "COMMERCIAL_YELLOW"

    # Green EV plate classification
    green = np.full((60, 200, 3), (60, 170, 30), dtype=np.uint8)
    assert ocr.classify_plate_type(green) == "EV_GREEN"

    # 3-letter series (Delhi style), BH-series repair, glued IND prefix
    assert ocr._normalize_plate("DL01CAB1234", 0.90) == "DL01CAB1234"
    assert ocr._normalize_plate("INDTN01AB1234", 0.90) == "TN01AB1234"
    assert ocr._normalize_plate("2ZBH1234A", 0.85) == "22BH1234A"
    # Reject garbage repeated string even with moderate confidence
    assert ocr._normalize_plate("AAAAAAAA", 0.25) is None


def test_plate_detector_multi_candidate_returns_list():
    detector = PlateDetector()
    img = np.full((300, 400, 3), 200, dtype=np.uint8)
    cv2.rectangle(img, (120, 200), (280, 240), (245, 245, 245), -1)
    cv2.putText(img, "TN01AB1234", (128, 228), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (10, 10, 10), 2)
    vehicle = {"vehicle_bbox": [20, 20, 380, 280]}
    cands = detector.detect_candidates_in_vehicle(img, vehicle, max_candidates=3)
    assert len(cands) >= 1
    assert "plate_crop" in cands[0] and cands[0]["plate_crop"].size > 0


def test_watchlist_crud_and_audit_chain():
    plate = "MH99ZZ8888"
    add_r = client.post("/api/watchlist", json={
        "plate": plate,
        "reason": "Unit test flagged vehicle",
        "category": "STOLEN",
        "severity": "CRITICAL"
    })
    assert add_r.status_code == 200
    assert add_r.json()["plate"] == plate

    list_r = client.get("/api/watchlist")
    assert list_r.status_code == 200
    assert any(item["plate"] == plate for item in list_r.json()["items"])

    del_r = client.delete(f"/api/watchlist/{plate}")
    assert del_r.status_code == 200

    audit_r = client.get("/api/audit-log/verify")
    assert audit_r.status_code == 200
    assert audit_r.json()["valid"] is True


def test_missing_documented_endpoints_and_exports():
    assert client.get("/api/site/zones").status_code == 200
    assert client.get("/api/site/routes").status_code == 200
    assert client.get("/api/deployments").status_code == 200
    assert client.get("/api/registry/parivahan/resources").status_code == 200

    alerts_csv = client.get("/api/export/alerts.csv")
    assert alerts_csv.status_code == 200
    assert "text/csv" in alerts_csv.headers["content-type"]

    det_csv = client.get("/api/export/detections.csv")
    assert det_csv.status_code == 200
    assert sanitize_csv_cell("=CMD|' /C calc'!A0").startswith("'")


def test_alert_acknowledge_and_dismiss_workflow():
    # Ensure at least one alert exists via demo scenario
    client.post("/api/demo/scenario/start", json={"scenario": "IDENTITY_MISMATCH"})
    alerts = client.get("/api/alerts?limit=5").json()
    assert len(alerts) >= 1
    aid = alerts[0]["id"]

    ack = client.post(f"/api/alerts/{aid}/acknowledge", json={"reviewer_note": "Checked by guard"})
    assert ack.status_code == 200
    assert ack.json()["review_status"] == "ACKNOWLEDGED"

    dis = client.post(f"/api/alerts/{aid}/dismiss", json={"reviewer_note": "Resolved"})
    assert dis.status_code == 200
    assert dis.json()["review_status"] == "DISMISSED"


def test_image_upload_validation_and_vahan_pii_masking():
    bad = client.post(
        "/api/detect/image",
        files={"file": ("evil.txt", io.BytesIO(b"not an image"), "text/plain")}
    )
    assert bad.status_code == 400

    assert mask_pii_name("Kavish Kumar") == "K**** K****"
    assert mask_pii_identifier("9876543210") == "******3210"

    vahan = VahanVehicleRegistry()
    rec = vahan.map_vahan_payload("TN01AB1234", {
        "rc_owner_name": "Kavish Kumar",
        "rc_maker_model": "TATA MOTORS / STARBUS",
        "rc_vh_class": "bus",
        "rc_color": "WHITE",
        "rc_fuel_desc": "DIESEL",
        "rc_insurance_upto": "2027-12-31",
    })
    assert rec.manufacturer == "TATA MOTORS"
    assert rec.model == "STARBUS"
    assert rec.source == "VAHAN_AUTHORIZED_API"
