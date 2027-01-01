"""
IVACS V-TRACE FastAPI Backend Application (Hardened & Enhanced)
Exposes REST API endpoints for CCTV vehicle/plate detection, live image scanning,
watchlist management, tamper-evident audit logging, Parivahan/VAHAN resources,
and background demo/YouTube streaming.
"""

import base64
import csv
import io
import os
import time
import logging
import threading
from typing import Optional, Dict, Any, List
from contextlib import asynccontextmanager

import cv2
import numpy as np
import torch

# Render Free Tier Memory & CPU Thread Optimization (<512MB RAM cap)
try:
    torch.set_num_threads(2)
    torch.set_grad_enabled(False)
except Exception:
    pass

from fastapi import FastAPI, Depends, File, Query, HTTPException, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from backend.security import (
    SecurityHeadersMiddleware,
    RateLimitMiddleware,
    resolve_safe_media_path,
    validate_video_source_path,
    validate_youtube_url,
    validate_uploaded_image_bytes,
    sanitize_csv_cell,
    normalize_plate_input,
    require_admin_key,
)
from backend.video.youtube_manager import youtube_stream_manager
from backend.config import (
    BASE_DIR,
    DEFAULT_DEMO_VIDEO,
    PROCESS_EVERY_N_FRAMES,
    CAMERAS,
    DEFAULT_CAMERA_ID,
    EVIDENCE_DIR,
    DEMO_DIR,
    SCENARIOS_DIR,
    FORCE_CPU,
)
from backend.schemas.detection import (
    DetectionEvent,
    DetectionListResponse,
    DemoStatusResponse,
    HealthResponse,
    ProcessingStatus,
)
from backend.database.database import (
    init_db,
    get_all_detections,
    get_detection_by_id,
    get_latest_detection,
    get_total_detections_count,
    get_all_vehicle_identities,
    get_vehicle_identity_by_id,
    get_identity_observations_for_vehicle,
    get_all_identity_observations,
    get_latest_identity_observation,
    get_identity_observation_by_id,
    get_vehicle_comparison,
    reset_demo_registry_data,
    get_all_permits,
    get_permits_for_plate,
    get_latest_observations_by_camera,
    get_vehicle_history_timeline,
    get_camera_zones,
    get_route_rules,
    add_watchlist_entry,
    get_watchlist,
    get_watchlist_entry,
    remove_watchlist_entry,
    log_audit_event,
    get_audit_log,
    verify_audit_chain,
)
from backend.vehicle_identity.schemas import (
    VehicleIdentity,
    IdentityObservation,
    VehicleIdentityListResponse,
    IdentityObservationListResponse,
    VehicleComparisonResponse,
    ScenarioStatusResponse,
    ScenarioStartRequest,
)
from backend.vehicle_registry import VehicleRegistryService, VehicleRegistryRecord
from backend.vehicle_registry.vahan_registry import get_parivahan_resources
from backend.site_context import SiteContextService, SitePermit
from backend.alerts import (
    AlertService,
    AlertItem,
    AlertType,
    VehicleTrustSnapshot,
    DashboardSummary,
    LiveCameraCard,
)
from backend.demo.scenario_manager import ScenarioManager
from backend.video.mp4_source import MP4Source
from backend.services.frame_processor import FrameProcessor


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("vtrace.api")

DEPLOYED_LINKS = {
    "repository": "https://github.com/jonekavish-dot/VISIONX_CODEAVENGERS_OD-08",
    "frontend_vercel": os.getenv("PUBLIC_FRONTEND_URL", "https://visionx-codeavengers-od-08.vercel.app"),
    "backend_render": os.getenv("PUBLIC_BACKEND_URL", "https://kj9080-ivacs-vtrace-backend.hf.space"),
}


# Thread-safe Demo Runner
class DemoRunner:
    def __init__(self):
        self.is_running = False
        self.camera_id = DEFAULT_CAMERA_ID
        self.video_source = DEFAULT_DEMO_VIDEO
        self.current_frame = 0
        self.total_frames = 0
        self.processed_count = 0
        self.detections_count = 0
        self.fps = 0.0
        self.message = "Idle"
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self.lock = threading.Lock()

    def get_status(self) -> DemoStatusResponse:
        with self.lock:
            return DemoStatusResponse(
                is_running=self.is_running,
                camera_id=self.camera_id,
                video_source=self.video_source,
                current_frame=self.current_frame,
                total_frames=self.total_frames,
                processed_count=self.processed_count,
                detections_count=self.detections_count,
                fps=round(self.fps, 1),
                message=self.message,
            )

    def start(self, video_path: Optional[str] = None, camera_id: str = DEFAULT_CAMERA_ID) -> bool:
        with self.lock:
            if self.is_running:
                return False

            self.video_source = video_path or DEFAULT_DEMO_VIDEO
            self.camera_id = camera_id
            self.current_frame = 0
            self.processed_count = 0
            self.detections_count = 0
            self.is_running = True
            self.message = f"Processing started on {self.camera_id}"
            self._stop_event.clear()

            self._thread = threading.Thread(
                target=self._run_pipeline,
                args=(self.video_source, self.camera_id),
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self):
        with self.lock:
            if not self.is_running:
                return
            self._stop_event.set()
            self.message = "Stopping demo runner..."

    def _run_pipeline(self, video_path: str, camera_id: str):
        logger.info(f"DemoRunner started on {video_path} (Camera: {camera_id})")

        is_url = video_path.startswith(("http://", "https://", "rtsp://"))
        if not is_url and not os.path.exists(video_path):
            with self.lock:
                self.is_running = False
                self.message = f"Error: Video source not found at '{video_path}'."
            logger.error(self.message)
            return

        source = MP4Source(video_path, camera_id=camera_id)
        if not source.open():
            with self.lock:
                self.is_running = False
                self.message = f"Failed to connect to video stream: {video_path}"
            return

        with self.lock:
            self.total_frames = source.get_total_frames()

        start_time = time.time()
        frames_since_start = 0

        try:
            for frame_num, frame in source.stream_frames(sample_every_n=PROCESS_EVERY_N_FRAMES):
                if self._stop_event.is_set():
                    logger.info("DemoRunner stop requested by user.")
                    break

                frames_since_start += 1
                now = time.time()
                elapsed = now - start_time
                current_fps = frames_since_start / max(0.001, elapsed)

                events, _ = get_frame_processor().process_frame(
                    frame=frame,
                    frame_number=frame_num,
                    camera_id=camera_id,
                    save_evidence=True,
                )

                det_count = sum(1 for e in events if e.status == ProcessingStatus.DETECTED)

                # Trigger watchlist hit alerts during video processing
                for evt in events:
                    if evt.plate:
                        wl = get_watchlist_entry(evt.plate)
                        if wl:
                            alert_service.create_alert(
                                alert_type=AlertType.WATCHLIST_HIT.value,
                                camera_id=camera_id,
                                zone=evt.zone,
                                plate=evt.plate,
                                vehicle_id=evt.vehicle_id,
                                details=f"{wl.get('category', 'FLAGGED')}: {wl.get('reason', '')}",
                                is_demo=True,
                            )

                with self.lock:
                    self.current_frame = frame_num
                    self.processed_count += 1
                    self.detections_count += det_count
                    self.fps = current_fps
                    self.message = f"Processing frame {frame_num}/{self.total_frames} (Detections: {self.detections_count})"

            with self.lock:
                self.message = f"Finished. Processed {self.processed_count} frames, {self.detections_count} detections."
        except Exception as e:
            logger.error(f"Error in DemoRunner processing loop: {e}", exc_info=True)
            with self.lock:
                self.message = f"Error during processing: {str(e)}"
        finally:
            source.close()
            with self.lock:
                self.is_running = False
            logger.info("DemoRunner loop ended.")


# App Lifecycle & Lazy AI Initialization
init_db()

frame_processor: Optional[FrameProcessor] = None
frame_processor_lock = threading.Lock()
demo_runner = DemoRunner()
registry_service = VehicleRegistryService()
context_service = SiteContextService()
alert_service = AlertService(registry_service=registry_service, context_service=context_service)
scenario_manager = ScenarioManager(alert_service=alert_service, lazy_identity=True)


def get_frame_processor() -> FrameProcessor:
    """Load the heavyweight AI pipeline on first use, not during web startup."""
    global frame_processor
    if frame_processor is None:
        with frame_processor_lock:
            if frame_processor is None:
                frame_processor = FrameProcessor()
                scenario_manager.identity_service = frame_processor.identity_service
    return frame_processor


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing IVACS V-TRACE Backend...")
    init_db()
    scenario_manager.alert_service = alert_service
    logger.info("IVACS V-TRACE Backend ready; AI models load lazily on first inference request.")
    yield
    logger.info("Shutting down IVACS V-TRACE Backend...")
    demo_runner.stop()
    scenario_manager.stop_scenario()
    youtube_stream_manager.stop()


app = FastAPI(
    title="IVACS V-TRACE API",
    description="Vehicle Trust, Route & Evidence Engine (Problem Statement OD-08)",
    version="2.0.0",
    lifespan=lifespan,
)

# Security & Rate-Limiting Middleware
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RateLimitMiddleware)

# CORS Middleware (Configurable via CORS_ALLOW_ORIGINS env var; credentials disabled)
raw_origins = os.getenv("CORS_ALLOW_ORIGINS", "*").strip()
allow_origins = [o.strip() for o in raw_origins.split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# Mount evidence and scenario directories safely
app.mount("/evidence", StaticFiles(directory=str(EVIDENCE_DIR)), name="evidence")
if SCENARIOS_DIR.exists():
    app.mount("/scenarios", StaticFiles(directory=str(SCENARIOS_DIR)), name="scenarios")


# ==================== REQUEST SCHEMAS ====================

class AlertReviewRequest(BaseModel):
    reviewer_note: Optional[str] = Field(default=None, max_length=500)


class WatchlistCreateRequest(BaseModel):
    plate: str = Field(..., min_length=2, max_length=15)
    reason: str = Field(..., min_length=2, max_length=300)
    category: str = Field(default="FLAGGED", max_length=40)
    severity: str = Field(default="CRITICAL", max_length=20)
    added_by: str = Field(default="OPERATOR", max_length=60)


class YouTubeStreamStartRequest(BaseModel):
    url: str


# ==================== CORE SYSTEM & DEPLOYMENT ENDPOINTS ====================

@app.get("/health", response_model=HealthResponse)
@app.get("/api/health", response_model=HealthResponse)
def health_check():
    device = "cuda" if (torch.cuda.is_available() and not FORCE_CPU) else "cpu"
    return HealthResponse(
        status="healthy",
        service="IVACS V-TRACE Engine",
        version="2.0.0",
        runtime_device=device,
        models_loaded=(frame_processor is not None),
    )


@app.get("/api/deployments")
def get_deployment_info():
    """Returns configured repository and cloud deployment links."""
    return {
        **DEPLOYED_LINKS,
        "admin_auth_enabled": bool(os.getenv("VTRACE_ADMIN_API_KEY", "").strip()),
        "registry_backend": os.getenv("REGISTRY_BACKEND", "demo").lower(),
    }


# ==================== DETECTIONS ENDPOINTS ====================

@app.get("/api/detections", response_model=DetectionListResponse)
def get_detections(limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
    total = get_total_detections_count()
    items = get_all_detections(limit=limit, offset=offset)
    return DetectionListResponse(total=total, detections=items)


@app.get("/api/detections/latest", response_model=Optional[DetectionEvent])
def get_latest():
    return get_latest_detection()


@app.get("/api/detections/{detection_id}", response_model=DetectionEvent)
def get_single_detection(detection_id: int):
    evt = get_detection_by_id(detection_id)
    if not evt:
        raise HTTPException(status_code=404, detail=f"Detection event with ID {detection_id} not found.")
    return evt


# ==================== LIVE IMAGE UPLOAD & PLATE SCANNER ====================

@app.post("/api/detect/image")
async def detect_uploaded_image(
    file: UploadFile = File(...),
    camera_id: str = Query(DEFAULT_CAMERA_ID),
):
    """
    Runs the full multi-cue vehicle detection, plate localization, enhanced OCR,
    plate-type & vehicle-color classification, watchlist check, and registry check
    on an uploaded vehicle image (JPEG/PNG/WebP/BMP, max 10 MB).
    """
    data = await file.read()
    validate_uploaded_image_bytes(file.filename or "", data)

    np_arr = np.frombuffer(data, dtype=np.uint8)
    frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
    if frame is None or frame.size == 0:
        raise HTTPException(status_code=400, detail="Could not decode uploaded image.")

    safe_cam = camera_id if camera_id in CAMERAS else DEFAULT_CAMERA_ID
    events, annotated = get_frame_processor().process_frame(
        frame=frame,
        frame_number=0,
        camera_id=safe_cam,
        save_evidence=True,
    )

    enriched = []
    for evt in events:
        wl_match = get_watchlist_entry(evt.plate) if evt.plate else None
        reg_check = registry_service.check_consistency(
            evt.plate,
            observed_class=evt.vehicle_class,
            observed_colour=evt.vehicle_color,
        )
        if wl_match:
            evt.watchlist_hit = True
            alert_service.create_alert(
                alert_type=AlertType.WATCHLIST_HIT.value,
                camera_id=safe_cam,
                zone=evt.zone,
                plate=evt.plate,
                vehicle_id=evt.vehicle_id,
                details=f"{wl_match.get('category', 'FLAGGED')}: {wl_match.get('reason', '')}",
                is_demo=False,
            )
            log_audit_event(
                action="WATCHLIST_HIT",
                actor="IMAGE_SCANNER",
                target=evt.plate,
                details={"camera_id": safe_cam, "vehicle_id": evt.vehicle_id},
            )
        enriched.append({
            "event": evt.model_dump(),
            "registry_check": reg_check.model_dump(),
            "watchlist_match": wl_match,
        })

    ok, buf = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 85])
    preview_b64 = base64.b64encode(buf.tobytes()).decode("ascii") if ok else None

    log_audit_event(
        action="IMAGE_SCAN",
        actor="OPERATOR",
        target=file.filename or "upload",
        details={"camera_id": safe_cam, "vehicles_found": len([e for e in events if e.status != ProcessingStatus.NO_VEHICLE])},
    )

    return {
        "status": "success",
        "camera_id": safe_cam,
        "count": len(enriched),
        "results": enriched,
        "annotated_image_base64": f"data:image/jpeg;base64,{preview_b64}" if preview_b64 else None,
    }


# ==================== DEMO RUNNER & SCENARIOS ====================

@app.post("/api/demo/start")
def start_demo(
    video_path: Optional[str] = None,
    camera_id: str = DEFAULT_CAMERA_ID,
):
    safe_target = validate_video_source_path(video_path or DEFAULT_DEMO_VIDEO)
    safe_cam = camera_id if camera_id in CAMERAS else DEFAULT_CAMERA_ID

    started = demo_runner.start(video_path=safe_target, camera_id=safe_cam)
    if not started:
        raise HTTPException(status_code=409, detail="Demo runner is already active.")

    return {"message": "Demo started successfully", "camera_id": safe_cam, "video_source": os.path.basename(safe_target) if not safe_target.startswith(("http://", "https://", "rtsp://")) else safe_target}


@app.post("/api/demo/stop")
def stop_demo():
    demo_runner.stop()
    return {"message": "Demo stop requested"}


@app.get("/api/demo/status", response_model=DemoStatusResponse)
def get_demo_status():
    return demo_runner.get_status()


@app.get("/api/cameras")
def get_cameras():
    return list(CAMERAS.values())


@app.get("/api/site/zones")
def get_site_zones_endpoint():
    return get_camera_zones()


@app.get("/api/site/routes")
def get_site_routes_endpoint():
    return get_route_rules()


# ==================== VEHICLES & IDENTITY ENDPOINTS ====================

@app.get("/api/vehicles", response_model=VehicleIdentityListResponse)
def get_vehicles():
    identities = get_all_vehicle_identities()
    return VehicleIdentityListResponse(total=len(identities), vehicles=identities)


@app.get("/api/vehicles/{vehicle_id}", response_model=VehicleIdentity)
def get_vehicle(vehicle_id: str):
    identity = get_vehicle_identity_by_id(vehicle_id)
    if not identity:
        raise HTTPException(status_code=404, detail=f"Vehicle identity '{vehicle_id}' not found.")
    return identity


@app.get("/api/vehicles/{vehicle_id}/history")
def get_vehicle_history(vehicle_id: str):
    return get_identity_observations_for_vehicle(vehicle_id)


@app.get("/api/vehicles/{vehicle_id}/timeline")
def get_vehicle_timeline(vehicle_id: str):
    timeline = get_vehicle_history_timeline(vehicle_id)
    if not timeline:
        identity = get_vehicle_identity_by_id(vehicle_id)
        if not identity:
            raise HTTPException(status_code=404, detail=f"Vehicle identity '{vehicle_id}' not found.")
    return {
        "vehicle_id": vehicle_id,
        "total_sightings": len(timeline),
        "timeline": timeline,
    }


@app.get("/api/identity-events", response_model=IdentityObservationListResponse)
def get_identity_events(limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
    items = get_all_identity_observations(limit=limit, offset=offset)
    return IdentityObservationListResponse(total=len(items), observations=items)


@app.get("/api/identity-events/latest", response_model=Optional[IdentityObservation])
def get_latest_identity_event():
    return get_latest_identity_observation()


@app.get("/api/identity-events/{id}", response_model=IdentityObservation)
def get_identity_event_by_id_endpoint(id: int):
    obs = get_identity_observation_by_id(id)
    if not obs:
        raise HTTPException(status_code=404, detail=f"Identity event with ID {id} not found.")
    return obs


@app.get("/api/vehicles/{vehicle_id}/comparison", response_model=VehicleComparisonResponse)
def get_vehicle_comparison_endpoint(vehicle_id: str):
    comp = get_vehicle_comparison(vehicle_id)
    if not comp:
        raise HTTPException(status_code=404, detail=f"Visual comparison data for vehicle '{vehicle_id}' not found.")
    return comp


@app.post("/api/demo/scenario/start", response_model=ScenarioStatusResponse)
def start_demo_scenario(req: ScenarioStartRequest):
    try:
        status = scenario_manager.start_scenario(req.scenario)
        log_audit_event(
            action="DEMO_SCENARIO_RUN",
            actor="OPERATOR",
            target=req.scenario.upper(),
            details={"status": status.status.value},
        )
        return status
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as ex:
        logger.error(f"Failed to execute demo scenario: {ex}", exc_info=True)
        raise HTTPException(status_code=500, detail="Scenario execution failed.")


@app.post("/api/demo/scenario/stop")
def stop_demo_scenario():
    scenario_manager.stop_scenario()
    return {"message": "Demo scenario stopped successfully"}


@app.get("/api/demo/scenario/status", response_model=ScenarioStatusResponse)
def get_demo_scenario_status():
    return scenario_manager.get_scenario_status()


@app.post("/api/demo/reset", dependencies=[Depends(require_admin_key)])
def reset_demo_endpoint():
    deleted_stats = scenario_manager.reset_demo()
    log_audit_event(action="DEMO_RESET", actor="OPERATOR", target="DEMO_RECORDS", details=deleted_stats)
    return {
        "status": "success",
        "message": "Demo scenario data safely reset. Production records and database structure preserved.",
        "deleted_records": deleted_stats,
    }


# ==================== DASHBOARD ENDPOINTS ====================

@app.get("/api/dashboard/summary", response_model=DashboardSummary)
def get_dashboard_summary_endpoint():
    return alert_service.get_dashboard_summary()


@app.get("/api/dashboard/live", response_model=Dict[str, LiveCameraCard])
def get_dashboard_live_endpoint():
    return get_latest_observations_by_camera()


@app.get("/api/dashboard/all")
def get_dashboard_all_endpoint(
    alert_limit: int = Query(15, ge=1, le=100),
    severity: Optional[str] = None,
    alert_type: Optional[str] = None,
):
    device = "cuda" if (torch.cuda.is_available() and not FORCE_CPU) else "cpu"
    health_data = {
        "status": "healthy",
        "service": "IVACS V-TRACE Engine",
        "version": "2.0.0",
        "runtime_device": device,
        "models_loaded": (frame_processor is not None),
    }
    return {
        "health": health_data,
        "summary": alert_service.get_dashboard_summary(),
        "live": get_latest_observations_by_camera(),
        "latest_detection": get_latest_detection(),
        "alerts": alert_service.get_alerts(limit=alert_limit, severity=severity, alert_type=alert_type),
        "youtube": youtube_stream_manager.get_status(),
        "deployments": DEPLOYED_LINKS,
        "watchlist_count": len(get_watchlist(active_only=True)),
    }


@app.get("/api/vehicles/{vehicle_id}/trust-snapshot", response_model=VehicleTrustSnapshot)
def get_vehicle_trust_snapshot_endpoint(vehicle_id: str):
    snapshot = alert_service.get_trust_snapshot(vehicle_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail=f"Trust snapshot for vehicle '{vehicle_id}' not found.")
    return snapshot


# ==================== ALERTS & REVIEW WORKFLOW ====================

@app.get("/api/alerts", response_model=List[AlertItem])
def get_alerts_endpoint(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    plate: Optional[str] = None,
    camera_id: Optional[str] = None,
    zone: Optional[str] = None,
    alert_type: Optional[str] = None,
    severity: Optional[str] = None,
):
    return alert_service.get_alerts(
        limit=limit,
        offset=offset,
        plate=plate,
        camera_id=camera_id,
        zone=zone,
        alert_type=alert_type,
        severity=severity,
    )


@app.get("/api/alerts/{id}", response_model=AlertItem)
def get_alert_by_id_endpoint(id: int):
    al = alert_service.get_alert_by_id(id)
    if not al:
        raise HTTPException(status_code=404, detail=f"Alert with ID {id} not found.")
    return al


@app.post("/api/alerts/{alert_id}/dismiss", response_model=AlertItem, dependencies=[Depends(require_admin_key)])
def dismiss_alert_endpoint(alert_id: int, req: Optional[AlertReviewRequest] = None):
    note = req.reviewer_note if req else None
    updated = alert_service.update_alert_status(alert_id, "DISMISSED", note)
    if not updated:
        raise HTTPException(status_code=404, detail=f"Alert with ID {alert_id} not found.")
    log_audit_event(action="ALERT_DISMISSED", actor="OPERATOR", target=str(alert_id), details={"note": note or ""})
    return updated


@app.post("/api/alerts/{alert_id}/acknowledge", response_model=AlertItem, dependencies=[Depends(require_admin_key)])
def acknowledge_alert_endpoint(alert_id: int, req: Optional[AlertReviewRequest] = None):
    note = req.reviewer_note if req else None
    updated = alert_service.update_alert_status(alert_id, "ACKNOWLEDGED", note)
    if not updated:
        raise HTTPException(status_code=404, detail=f"Alert with ID {alert_id} not found.")
    log_audit_event(action="ALERT_ACKNOWLEDGED", actor="OPERATOR", target=str(alert_id), details={"note": note or ""})
    return updated


# ==================== WATCHLIST / HOTLIST ENDPOINTS ====================

@app.get("/api/watchlist")
def list_watchlist_endpoint():
    items = get_watchlist(active_only=True)
    return {"total": len(items), "items": items}


@app.post("/api/watchlist", dependencies=[Depends(require_admin_key)])
def add_watchlist_endpoint(req: WatchlistCreateRequest):
    clean_plate = normalize_plate_input(req.plate)
    entry = add_watchlist_entry(
        plate=clean_plate,
        reason=req.reason,
        category=req.category,
        severity=req.severity,
        added_by=req.added_by,
    )
    log_audit_event(
        action="WATCHLIST_ADD",
        actor=req.added_by,
        target=clean_plate,
        details={"category": req.category.upper(), "severity": req.severity.upper()},
    )
    return entry


@app.delete("/api/watchlist/{plate}", dependencies=[Depends(require_admin_key)])
def remove_watchlist_endpoint(plate: str):
    clean_plate = normalize_plate_input(plate)
    deleted = remove_watchlist_entry(clean_plate)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Plate '{clean_plate}' not found in watchlist.")
    log_audit_event(action="WATCHLIST_REMOVE", actor="OPERATOR", target=clean_plate)
    return {"status": "success", "removed_plate": clean_plate}


# ==================== TAMPER-EVIDENT AUDIT LOG ====================

@app.get("/api/audit-log")
def get_audit_log_endpoint(limit: int = Query(50, ge=1, le=200)):
    return {"items": get_audit_log(limit=limit), "integrity": verify_audit_chain()}


@app.get("/api/audit-log/verify")
def verify_audit_log_endpoint():
    return verify_audit_chain()


# ==================== REGISTRY & PARIVAHAN RESOURCES ====================

@app.get("/api/registry/parivahan/resources")
def parivahan_resources_endpoint():
    return get_parivahan_resources()


@app.get("/api/registry/vehicle/{plate}", response_model=VehicleRegistryRecord)
def get_registry_vehicle_endpoint(plate: str):
    clean_plate = normalize_plate_input(plate)
    rec = registry_service.get_vehicle_by_plate(clean_plate)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Plate '{clean_plate}' not found in demo vehicle registry.")
    return rec


@app.post("/api/demo/registry/reset", dependencies=[Depends(require_admin_key)])
def reset_demo_registry_endpoint():
    count = reset_demo_registry_data()
    log_audit_event(action="REGISTRY_RESET", actor="OPERATOR", target="DEMO_REGISTRY", details={"reseeded": count})
    return {"status": "success", "message": "Demo vehicle registry reset to seed values.", "reseeded_records": count}


# ==================== PERMITS ====================

@app.get("/api/permits", response_model=List[SitePermit])
def get_all_permits_endpoint(limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
    rows = get_all_permits(limit=limit, offset=offset)
    return [SitePermit(**r) for r in rows]


@app.get("/api/permits/{plate}", response_model=List[SitePermit])
def get_vehicle_permits_endpoint(plate: str):
    clean_plate = normalize_plate_input(plate)
    rows = get_permits_for_plate(clean_plate)
    return [SitePermit(**r) for r in rows]


# ==================== CSV EVIDENCE EXPORTS (Formula-Injection Safe) ====================

@app.get("/api/export/alerts.csv")
def export_alerts_csv(limit: int = Query(200, ge=1, le=1000)):
    rows = alert_service.get_alerts(limit=limit)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "severity", "type", "plate", "vehicle_id", "camera_id", "zone", "review_status", "timestamp", "title", "reason"])
    for a in rows:
        writer.writerow([
            sanitize_csv_cell(a.id),
            sanitize_csv_cell(a.severity),
            sanitize_csv_cell(a.type),
            sanitize_csv_cell(a.plate),
            sanitize_csv_cell(a.vehicle_id),
            sanitize_csv_cell(a.camera_id),
            sanitize_csv_cell(a.zone),
            sanitize_csv_cell(a.review_status),
            sanitize_csv_cell(a.timestamp),
            sanitize_csv_cell(a.title),
            sanitize_csv_cell(a.reason),
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="vtrace_alerts.csv"'},
    )


@app.get("/api/export/detections.csv")
def export_detections_csv(limit: int = Query(200, ge=1, le=1000)):
    rows = get_all_detections(limit=limit)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "camera_id", "zone", "status", "plate", "raw_plate", "plate_type", "vehicle_class", "vehicle_color", "ocr_confidence", "vehicle_id", "identity_event", "timestamp"])
    for d in rows:
        writer.writerow([
            sanitize_csv_cell(d.id),
            sanitize_csv_cell(d.camera_id),
            sanitize_csv_cell(d.zone),
            sanitize_csv_cell(d.status.value if hasattr(d.status, "value") else d.status),
            sanitize_csv_cell(d.plate),
            sanitize_csv_cell(d.raw_plate),
            sanitize_csv_cell(d.plate_type),
            sanitize_csv_cell(d.vehicle_class),
            sanitize_csv_cell(d.vehicle_color),
            sanitize_csv_cell(d.ocr_confidence),
            sanitize_csv_cell(d.vehicle_id),
            sanitize_csv_cell(d.identity_event),
            sanitize_csv_cell(d.timestamp),
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="vtrace_detections.csv"'},
    )


# ==================== SECURE MEDIA ASSET SERVING ====================

@app.get("/api/media")
def get_media_file(path: str = Query(..., description="Relative or safe media path inside evidence/demo")):
    safe_path = resolve_safe_media_path(path)
    if not safe_path.exists() or not safe_path.is_file():
        raise HTTPException(status_code=404, detail="Media file not found.")
    return FileResponse(str(safe_path))


# ==================== PUBLIC YOUTUBE LIVESTREAM ENDPOINTS ====================

@app.post("/api/live/youtube/start")
@app.post("/api/live/youtube/start/")
def start_youtube_stream(req: YouTubeStreamStartRequest):
    safe_url = validate_youtube_url(req.url)
    res = youtube_stream_manager.start(
        url=safe_url,
        frame_processor=frame_processor,
        frame_processor_factory=get_frame_processor,
        alert_service=alert_service,
    )
    return res


@app.post("/api/live/youtube/stop")
@app.post("/api/live/youtube/stop/")
def stop_youtube_stream():
    return youtube_stream_manager.stop()


@app.get("/api/live/youtube/status")
@app.get("/api/live/youtube/status/")
def get_youtube_stream_status():
    return youtube_stream_manager.get_status()


@app.get("/api/live/youtube/frame")
@app.get("/api/live/youtube/frame/")
def get_youtube_stream_frame():
    jpeg_bytes = youtube_stream_manager.get_latest_frame_jpeg()
    if not jpeg_bytes:
        placeholder = np.zeros((360, 640, 3), dtype=np.uint8)
        st = youtube_stream_manager.status
        cv2.putText(placeholder, f"STREAM: {st}", (40, 160), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 255, 255), 2)
        cv2.putText(placeholder, "PUBLIC INTERNET STREAM", (40, 200), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (200, 200, 200), 2)
        cv2.putText(placeholder, "(Not Construction Site CCTV)", (40, 230), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (150, 150, 150), 1)
        _, buf = cv2.imencode(".jpg", placeholder)
        jpeg_bytes = buf.tobytes()
    return Response(
        content=jpeg_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate, max-age=0"},
    )


@app.get("/api/live/youtube/latest")
@app.get("/api/live/youtube/latest/")
def get_youtube_stream_latest():
    status_info = youtube_stream_manager.get_status()
    latest_evt = youtube_stream_manager.get_latest_event()
    return {
        "status": status_info["status"],
        "title": status_info["title"],
        "is_live": status_info["is_live"],
        "stream_type": status_info["stream_type"],
        "label": status_info["label"],
        "latest_event": latest_evt,
    }


# ==================== FRONTEND STATIC APP ====================

FRONTEND_DIST = BASE_DIR / "frontend" / "dist"
if FRONTEND_DIST.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIST), html=True), name="frontend")
