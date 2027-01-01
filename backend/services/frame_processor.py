"""
IVACS V-TRACE Frame Processing Pipeline (Fixed & Enhanced)
Coordinates:
  Frame -> Hikvision Normalize -> Vehicle Detection -> Dominant Color Extraction
  -> Multi-Candidate Plate Localization -> Enhanced Multi-Variant OCR + Multi-Frame Consensus
  -> Evidence Storage -> ResNet18 Re-ID Identity Matching -> SQLite Persistence
"""

import cv2
import logging
import numpy as np
from collections import defaultdict, Counter, deque
from datetime import datetime
from typing import List, Tuple, Optional, Dict, Any, Deque

from backend.config import EVIDENCE_DIR, CAMERAS, DEFAULT_CAMERA_ID, OCR_CONF_THRESHOLD
from backend.schemas.detection import DetectionEvent, ProcessingStatus
from backend.detection.vehicle_detector import VehicleDetector
from backend.detection.plate_detector import PlateDetector
from backend.ocr.plate_ocr import PlateOCR
from backend.database.database import insert_detection
from backend.vehicle_identity.identity_service import VehicleIdentityService

logger = logging.getLogger("vtrace.frame_processor")


class FrameProcessor:
    """End-to-end video frame processor for IVACS V-TRACE."""

    def __init__(
        self,
        vehicle_detector: Optional[VehicleDetector] = None,
        plate_detector: Optional[PlateDetector] = None,
        ocr_engine: Optional[PlateOCR] = None,
        identity_service: Optional[VehicleIdentityService] = None,
        consensus_window: int = 5
    ):
        self.vehicle_detector = vehicle_detector or VehicleDetector()
        self.plate_detector = plate_detector or PlateDetector()
        self.ocr_engine = ocr_engine or PlateOCR()
        self.identity_service = identity_service or VehicleIdentityService()
        self.consensus_window = max(1, consensus_window)
        # Rolling plate read history per camera for temporal OCR stabilization
        self._recent_plate_reads: Dict[str, Deque[str]] = defaultdict(lambda: deque(maxlen=self.consensus_window))
        EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def normalize_hikvision_frame(frame: np.ndarray, max_dim: int = 1920) -> np.ndarray:
        """Optimizes high-resolution 4K/1080p Hikvision DVR/NVR frames for multi-vehicle CV processing."""
        if frame is None or frame.size == 0:
            return frame
        h, w = frame.shape[:2]
        if max(h, w) > max_dim:
            scale = max_dim / float(max(h, w))
            new_w, new_h = max(1, int(w * scale)), max(1, int(h * scale))
            return cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_AREA)
        return frame

    @staticmethod
    def estimate_vehicle_color(vehicle_crop: np.ndarray) -> Optional[str]:
        """
        Lightweight HSV dominant body color heuristic (center crop avoids road/sky edges).
        Used for deterministic registry attribute consistency checks. Zero LLM.
        """
        if vehicle_crop is None or not isinstance(vehicle_crop, np.ndarray) or vehicle_crop.size == 0:
            return None
        if vehicle_crop.ndim != 3:
            return None
        h, w = vehicle_crop.shape[:2]
        if h < 16 or w < 16:
            return None

        # Sample central body region (avoid windshields top & tires/road bottom)
        roi = vehicle_crop[int(h * 0.30):int(h * 0.78), int(w * 0.18):int(w * 0.82)]
        if roi.size == 0:
            return None
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        h_ch = hsv[:, :, 0].ravel()
        s_ch = hsv[:, :, 1].ravel()
        v_ch = hsv[:, :, 2].ravel()

        counts = {
            "WHITE": int(np.sum((s_ch < 45) & (v_ch > 180))),
            "SILVER": int(np.sum((s_ch < 45) & (v_ch >= 110) & (v_ch <= 180))),
            "BLACK": int(np.sum(v_ch < 58)),
            "RED": int(np.sum(((h_ch <= 10) | (h_ch >= 170)) & (s_ch > 80) & (v_ch > 60))),
            "ORANGE": int(np.sum((h_ch >= 11) & (h_ch <= 19) & (s_ch > 90) & (v_ch > 75))),
            "YELLOW": int(np.sum((h_ch >= 20) & (h_ch <= 35) & (s_ch > 80) & (v_ch > 90))),
            "GREEN": int(np.sum((h_ch >= 38) & (h_ch <= 86) & (s_ch > 65) & (v_ch > 50))),
            "BLUE": int(np.sum((h_ch >= 92) & (h_ch <= 135) & (s_ch > 75) & (v_ch > 55))),
        }
        best_color, best_count = max(counts.items(), key=lambda kv: kv[1])
        total = max(1, h_ch.size)
        if best_count / float(total) < 0.18:
            return "GREY"
        return best_color

    def _apply_temporal_consensus(self, camera_id: str, candidate_plate: Optional[str]) -> Tuple[Optional[str], int]:
        """Stabilizes flickering frame-to-frame plate OCR reads via rolling majority vote."""
        if not candidate_plate:
            return None, 0
        buf = self._recent_plate_reads[camera_id]
        buf.append(candidate_plate)
        counts = Counter(buf)
        winner, votes = counts.most_common(1)[0]
        if votes >= 2 and votes > counts.get(candidate_plate, 0):
            return winner, votes
        return candidate_plate, counts.get(candidate_plate, 1)

    def process_frame(
        self,
        frame: np.ndarray,
        frame_number: int,
        camera_id: str = DEFAULT_CAMERA_ID,
        save_evidence: bool = True
    ) -> Tuple[List[DetectionEvent], np.ndarray]:
        """
        Executes the full detection, OCR, evidence storage, and identity matching pipeline.
        Returns: (events: List[DetectionEvent], annotated_frame: np.ndarray)
        """
        now_dt = datetime.now()
        timestamp_iso = now_dt.isoformat()
        timestamp_slug = now_dt.strftime("%Y%m%d_%H%M%S_%f")[:19]
        zone = CAMERAS.get(camera_id, CAMERAS[DEFAULT_CAMERA_ID]).zone

        # Guard against corrupt or empty frame
        if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
            dummy_event = DetectionEvent(
                camera_id=camera_id,
                zone=zone,
                timestamp=timestamp_iso,
                frame_number=frame_number,
                status=ProcessingStatus.ERROR
            )
            return [dummy_event], np.zeros((100, 100, 3), dtype=np.uint8)

        frame = self.normalize_hikvision_frame(frame)
        annotated_frame = frame.copy()
        events: List[DetectionEvent] = []

        try:
            # 1. VEHICLE DETECTION
            vehicles = self.vehicle_detector.detect(frame, frame_number=frame_number)

            if not vehicles:
                no_veh_event = DetectionEvent(
                    camera_id=camera_id,
                    zone=zone,
                    timestamp=timestamp_iso,
                    frame_number=frame_number,
                    status=ProcessingStatus.NO_VEHICLE
                )
                self._draw_overlay_header(annotated_frame, camera_id, zone, frame_number, "NO VEHICLE DETECTED")
                return [no_veh_event], annotated_frame

            vh, vw = frame.shape[:2]

            for v_idx, vehicle in enumerate(vehicles):
                vx1, vy1, vx2, vy2 = vehicle["vehicle_bbox"]
                v_class = vehicle["vehicle_class"]
                v_conf = vehicle["vehicle_confidence"]
                v_index = vehicle.get("vehicle_index", v_idx + 1)

                cvx1, cvy1 = max(0, vx1), max(0, vy1)
                cvx2, cvy2 = min(vw, vx2), min(vh, vy2)
                vehicle_crop = frame[cvy1:cvy2, cvx1:cvx2]
                v_color = self.estimate_vehicle_color(vehicle_crop)

                # Always initialize evidence paths before branching
                prefix = f"{camera_id}_{timestamp_slug}_f{frame_number}_v{v_idx}"
                frame_path: Optional[str] = None
                vehicle_crop_path: Optional[str] = None
                plate_crop_path: Optional[str] = None
                annotated_path: Optional[str] = None

                # 2. MULTI-CANDIDATE PLATE DETECTION & ASSOCIATION
                if hasattr(self.plate_detector, "detect_candidates_in_vehicle"):
                    plate_candidates = self.plate_detector.detect_candidates_in_vehicle(frame, vehicle, max_candidates=3)
                else:
                    single = self.plate_detector.detect_in_vehicle(frame, vehicle)
                    plate_candidates = [single] if single else []

                if not plate_candidates:
                    # Draw once before saving annotated evidence
                    self._draw_vehicle_box(annotated_frame, vx1, vy1, vx2, vy2, f"#{v_index} {v_class}", v_conf)

                    if save_evidence and vehicle_crop.size > 0:
                        frame_path = str(EVIDENCE_DIR / f"{prefix}_frame.jpg")
                        vehicle_crop_path = str(EVIDENCE_DIR / f"{prefix}_vehicle.jpg")
                        annotated_path = str(EVIDENCE_DIR / f"{prefix}_annotated.jpg")
                        try:
                            cv2.imwrite(frame_path, frame)
                            cv2.imwrite(vehicle_crop_path, vehicle_crop)
                            cv2.imwrite(annotated_path, annotated_frame)
                        except Exception as err:
                            logger.error(f"Failed to save no-plate evidence images: {err}")

                    id_result = None
                    if self.identity_service and vehicle_crop.size > 0:
                        try:
                            id_result = self.identity_service.process_vehicle(
                                vehicle_crop=vehicle_crop,
                                observed_plate=None,
                                plate_confidence=None,
                                ocr_confidence=0.0,
                                vehicle_class=v_class,
                                camera_id=camera_id,
                                zone=zone,
                                frame_number=frame_number,
                                timestamp=timestamp_iso,
                                vehicle_crop_path=vehicle_crop_path,
                                plate_crop_path=None,
                                frame_path=frame_path
                            )
                        except Exception as id_err:
                            logger.error(f"Error recording no-plate vehicle on frame {frame_number}: {id_err}")

                    event = DetectionEvent(
                        camera_id=camera_id,
                        zone=zone,
                        timestamp=timestamp_iso,
                        frame_number=frame_number,
                        status=ProcessingStatus.NO_PLATE,
                        vehicle_class=v_class,
                        vehicle_confidence=v_conf,
                        vehicle_bbox=[vx1, vy1, vx2, vy2],
                        vehicle_crop_path=vehicle_crop_path,
                        frame_path=frame_path,
                        annotated_frame_path=annotated_path,
                        vehicle_id=id_result.vehicle_id if id_result else None,
                        visual_similarity=id_result.similarity if id_result else None,
                        identity_event=id_result.event_type.value if id_result else None,
                        identity_match_status=(
                            "MATCHED" if id_result and id_result.matched
                            else "UNMATCHED" if id_result else None
                        ),
                        vehicle_color=v_color
                    )
                    try:
                        event.id = insert_detection(event)
                    except Exception as db_err:
                        logger.error(f"Error persisting no-plate detection: {db_err}")
                    events.append(event)
                    continue

                # 3. OCR EXTRACTION WITH MULTI-CANDIDATE FALLBACK
                best_plate_result = plate_candidates[0]
                best_ocr_res: Dict[str, Any] = {"raw_text": "", "normalized_text": None, "ocr_confidence": 0.0, "plate_type": "UNKNOWN"}
                best_score = -1.0

                for cand in plate_candidates:
                    cand_crop = cand.get("plate_crop")
                    if cand_crop is None or cand_crop.size == 0:
                        continue
                    ocr_attempt = self.ocr_engine.recognize(cand_crop)
                    norm_attempt = ocr_attempt.get("normalized_text")
                    conf_attempt = float(ocr_attempt.get("ocr_confidence", 0.0) or 0.0)
                    cand_score = (2.0 if norm_attempt else 0.0) + conf_attempt + float(cand.get("plate_detection_confidence", 0.0)) * 0.25
                    if cand_score > best_score:
                        best_score = cand_score
                        best_plate_result = cand
                        best_ocr_res = ocr_attempt
                    if norm_attempt and conf_attempt >= 0.85:
                        break

                plate_bbox = best_plate_result["plate_bbox"]
                plate_conf = best_plate_result["plate_detection_confidence"]
                plate_crop = best_plate_result["plate_crop"]
                px1, py1, px2, py2 = plate_bbox

                raw_plate = best_ocr_res.get("raw_text", "")
                norm_plate = best_ocr_res.get("normalized_text")
                ocr_conf = float(best_ocr_res.get("ocr_confidence", 0.0) or 0.0)
                plate_type = best_ocr_res.get("plate_type")

                # Multi-frame consensus stabilization
                consensus_votes = 0
                if norm_plate:
                    norm_plate, consensus_votes = self._apply_temporal_consensus(camera_id, norm_plate)

                # Determine initial detection status cleanly
                if norm_plate and ocr_conf >= max(0.15, OCR_CONF_THRESHOLD * 0.5):
                    status = ProcessingStatus.DETECTED
                else:
                    status = ProcessingStatus.PLATE_UNREADABLE

                # 4. SAVE EVIDENCE BEFORE IDENTITY LOGGING so DB observations keep valid crop paths
                if save_evidence and status in (
                    ProcessingStatus.DETECTED,
                    ProcessingStatus.PLATE_UNREADABLE,
                    ProcessingStatus.UNDETECTED_PLATE_RECOVERED
                ):
                    frame_path = str(EVIDENCE_DIR / f"{prefix}_frame.jpg")
                    vehicle_crop_path = str(EVIDENCE_DIR / f"{prefix}_vehicle.jpg")
                    plate_crop_path = str(EVIDENCE_DIR / f"{prefix}_plate.jpg")
                    annotated_path = str(EVIDENCE_DIR / f"{prefix}_annotated.jpg")
                    try:
                        cv2.imwrite(frame_path, frame)
                        if vehicle_crop.size > 0:
                            cv2.imwrite(vehicle_crop_path, vehicle_crop)
                        if plate_crop.size > 0:
                            cv2.imwrite(plate_crop_path, plate_crop)
                    except Exception as err:
                        logger.error(f"Failed to save evidence images: {err}")

                # 5. VEHICLE VISUAL FINGERPRINT & IDENTITY MATCHING (Deep Re-ID Engine)
                id_result = None
                if self.identity_service and vehicle_crop.size > 0:
                    try:
                        id_result = self.identity_service.process_vehicle(
                            vehicle_crop=vehicle_crop,
                            observed_plate=norm_plate,
                            plate_confidence=plate_conf,
                            ocr_confidence=ocr_conf,
                            vehicle_class=v_class,
                            camera_id=camera_id,
                            zone=zone,
                            frame_number=frame_number,
                            timestamp=timestamp_iso,
                            vehicle_crop_path=vehicle_crop_path,
                            plate_crop_path=plate_crop_path,
                            frame_path=frame_path
                        )
                    except Exception as id_err:
                        logger.error(f"Error in identity service on frame {frame_number}: {id_err}")

                v_id = id_result.vehicle_id if id_result else None
                v_sim = id_result.similarity if id_result else None
                v_evt = id_result.event_type.value if id_result else None
                v_match = "MATCHED" if (id_result and id_result.matched) else ("UNMATCHED" if id_result else None)

                # Undetected Vehicle Recovery Logic (Rule D)
                final_plate = norm_plate
                if id_result and v_evt == "PLATE_UNREADABLE_VEHICLE_MATCH":
                    status = ProcessingStatus.UNDETECTED_PLATE_RECOVERED
                    final_plate = id_result.canonical_plate or norm_plate

                # 6. DRAW OVERLAYS & SAVE ANNOTATED FRAME
                color_tag = f" | {v_color}" if v_color else ""
                self._draw_vehicle_box(annotated_frame, vx1, vy1, vx2, vy2, f"#{v_index} {v_class}{color_tag}", v_conf)
                if status == ProcessingStatus.UNDETECTED_PLATE_RECOVERED:
                    display_text = f"[RE-ID] {final_plate or 'VEHICLE'}"
                else:
                    display_text = norm_plate or raw_plate or "UNREADABLE"
                self._draw_plate_box(annotated_frame, px1, py1, px2, py2, display_text, ocr_conf)

                if save_evidence and annotated_path:
                    try:
                        cv2.imwrite(annotated_path, annotated_frame)
                    except Exception as err:
                        logger.error(f"Failed to save annotated frame: {err}")

                # 7. STRUCTURED DETECTION EVENT
                event = DetectionEvent(
                    camera_id=camera_id,
                    zone=zone,
                    timestamp=timestamp_iso,
                    frame_number=frame_number,
                    status=status,
                    vehicle_class=v_class,
                    vehicle_confidence=v_conf,
                    vehicle_bbox=[vx1, vy1, vx2, vy2],
                    plate=final_plate,
                    raw_plate=raw_plate,
                    plate_confidence=plate_conf,
                    ocr_confidence=ocr_conf,
                    plate_bbox=[px1, py1, px2, py2],
                    vehicle_crop_path=vehicle_crop_path,
                    plate_crop_path=plate_crop_path,
                    frame_path=frame_path,
                    annotated_frame_path=annotated_path,
                    vehicle_id=v_id,
                    visual_similarity=v_sim,
                    identity_event=v_evt,
                    identity_match_status=v_match,
                    plate_type=plate_type,
                    vehicle_color=v_color,
                    consensus_votes=consensus_votes or None
                )

                # 8. PERSIST TO SQLITE
                try:
                    event.id = insert_detection(event)
                except Exception as db_err:
                    logger.error(f"Error persisting detection to SQLite: {db_err}")

                events.append(event)

            detected_total = sum(
                1 for e in events
                if e.status in (ProcessingStatus.DETECTED, ProcessingStatus.UNDETECTED_PLATE_RECOVERED)
            )
            self._draw_overlay_header(
                annotated_frame, camera_id, zone, frame_number,
                f"VEHICLES: {len(vehicles)} | DETECTED: {detected_total}"
            )

        except Exception as ex:
            logger.error(f"Unexpected error in frame_processor on frame {frame_number}: {ex}", exc_info=True)
            err_event = DetectionEvent(
                camera_id=camera_id,
                zone=zone,
                timestamp=timestamp_iso,
                frame_number=frame_number,
                status=ProcessingStatus.ERROR
            )
            events.append(err_event)

        return events, annotated_frame

    def _draw_vehicle_box(self, img: np.ndarray, x1: int, y1: int, x2: int, y2: int, v_class: str, conf: float):
        cv2.rectangle(img, (x1, y1), (x2, y2), (0, 255, 0), 2)
        label = f"VEHICLE: {v_class.upper()} {conf:.2f}"
        (w, h), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
        cv2.rectangle(img, (x1, max(0, y1 - 20)), (x1 + w, y1), (0, 255, 0), -1)
        cv2.putText(img, label, (x1, max(12, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 1, cv2.LINE_AA)

    def _draw_plate_box(self, img: np.ndarray, x1: int, y1: int, x2: int, y2: int, plate_text: str, conf: float):
        cv2.rectangle(img, (x1, y1), (x2, y2), (0, 255, 255), 2)
        label = f"PLATE: {plate_text} (OCR: {conf:.2f})"
        (w, h), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
        cv2.rectangle(img, (x1, max(0, y1 - 20)), (x1 + w, y1), (0, 255, 255), -1)
        cv2.putText(img, label, (x1, max(12, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 1, cv2.LINE_AA)

    def _draw_overlay_header(self, img: np.ndarray, camera_id: str, zone: str, frame_num: int, extra: str = ""):
        header_text = f"IVACS V-TRACE | {camera_id} ({zone}) | F#{frame_num} | {extra}"
        cv2.rectangle(img, (0, 0), (img.shape[1], 28), (20, 24, 33), -1)
        cv2.putText(img, header_text, (10, 19), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)
