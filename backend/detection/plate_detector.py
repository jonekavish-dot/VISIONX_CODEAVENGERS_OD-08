"""
IVACS V-TRACE License Plate Detector (Multi-Cue Enhanced Engine)
Modular plate detection module with vehicle-to-plate association.
Supports dedicated YOLO plate weights (via arg, PLATE_MODEL_PATH env, or models/plate_detector.pt)
and a multi-cue geometric/morphological/color/stroke-density ROI localizer with tilt deskewing
and top-K multi-candidate fallback.
"""

import os
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
import numpy as np
import cv2
import torch
from backend.config import BASE_DIR, PLATE_CONF_THRESHOLD, FORCE_CPU

logger = logging.getLogger("vtrace.plate_detector")

DEFAULT_CUSTOM_PLATE_MODEL = BASE_DIR / "models" / "plate_detector.pt"


class PlateDetector:
    """
    Detects license plates and associates each plate with its enclosing vehicle.
    Automatically loads custom YOLO plate weights when configured.
    """

    def __init__(self, model_path: Optional[str] = None, conf_thresh: float = PLATE_CONF_THRESHOLD):
        self.conf_thresh = conf_thresh
        self.model = None
        self.model_source = "MULTI_CUE_OPENCV"
        self.device = "cuda" if (torch.cuda.is_available() and not FORCE_CPU) else "cpu"

        candidate_paths = []
        if model_path:
            candidate_paths.append(Path(model_path))
        env_path = os.getenv("PLATE_MODEL_PATH", "").strip()
        if env_path:
            candidate_paths.append(Path(env_path))
        if DEFAULT_CUSTOM_PLATE_MODEL.exists():
            candidate_paths.append(DEFAULT_CUSTOM_PLATE_MODEL)

        for path in candidate_paths:
            if path.exists() and path.is_file():
                try:
                    from ultralytics import YOLO
                    self.model = YOLO(str(path))
                    self.model_source = f"YOLO_PLATE:{path.name}"
                    logger.info(f"Loaded dedicated YOLO license plate model from {path}")
                    break
                except Exception as e:
                    logger.warning(f"Could not load custom plate model {path}: {e}")

    @staticmethod
    def _compute_iou(box_a: List[int], box_b: List[int]) -> float:
        ax1, ay1, ax2, ay2 = box_a
        bx1, by1, bx2, by2 = box_b
        ix1, iy1 = max(ax1, bx1), max(ay1, by1)
        ix2, iy2 = min(ax2, bx2), min(ay2, by2)
        inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
        if inter <= 0:
            return 0.0
        area_a = max(1, (ax2 - ax1) * (ay2 - ay1))
        area_b = max(1, (bx2 - bx1) * (by2 - by1))
        return inter / float(area_a + area_b - inter)

    @staticmethod
    def _rectify_tilt(crop: np.ndarray) -> np.ndarray:
        """Applies light deskew correction when a tilted rectangular plate border is detected."""
        if crop is None or crop.size == 0:
            return crop
        h, w = crop.shape[:2]
        if h < 16 or w < 36:
            return crop
        try:
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
            edges = cv2.Canny(gray, 60, 180)
            contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if not contours:
                return crop
            largest = max(contours, key=cv2.contourArea)
            if cv2.contourArea(largest) < (w * h * 0.25):
                return crop
            rect = cv2.minAreaRect(largest)
            angle = rect[2]
            if angle < -45:
                angle = 90 + angle
            # Only correct modest CCTV camera tilt to avoid rotating upright text 90 deg
            if 2.0 <= abs(angle) <= 20.0:
                center = (w / 2.0, h / 2.0)
                rot_mat = cv2.getRotationMatrix2D(center, angle, 1.0)
                return cv2.warpAffine(
                    crop, rot_mat, (w, h),
                    flags=cv2.INTER_CUBIC,
                    borderMode=cv2.BORDER_REPLICATE
                )
        except Exception:
            pass
        return crop

    @staticmethod
    def _plate_color_prior_score(roi_bgr: np.ndarray) -> float:
        """
        Scores how strongly a candidate crop matches common Indian plate color distributions:
        white private, yellow commercial, green EV, black-on-yellow, or blue HSRP IND strip.
        """
        if roi_bgr is None or roi_bgr.size == 0 or roi_bgr.ndim != 3:
            return 0.0
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
        h_ch, s_ch, v_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]

        # White / light reflective background
        white_ratio = float(np.mean((s_ch < 65) & (v_ch > 145)))
        # Commercial yellow background
        yellow_ratio = float(np.mean((h_ch >= 16) & (h_ch <= 38) & (s_ch > 75) & (v_ch > 105)))
        # EV green background
        green_ratio = float(np.mean((h_ch >= 38) & (h_ch <= 85) & (s_ch > 70) & (v_ch > 55)))
        # Dark text pixels (essential contrast cue)
        dark_ratio = float(np.mean(v_ch < 105))
        # Blue HSRP left-strip cue
        left_w = max(1, hsv.shape[1] // 6)
        blue_strip = float(np.mean(
            (h_ch[:, :left_w] >= 95) & (h_ch[:, :left_w] <= 135)
            & (s_ch[:, :left_w] > 85) & (v_ch[:, :left_w] > 60)
        ))

        bg_score = max(white_ratio, yellow_ratio * 1.15, green_ratio * 1.10)
        # Ideal plates have a bright/colored plate surface + dark characters (10% - 55%)
        contrast_score = 1.0 if 0.08 <= dark_ratio <= 0.62 else max(0.0, 1.0 - abs(dark_ratio - 0.30) * 2.0)
        return min(1.0, 0.55 * min(1.0, bg_score * 1.4) + 0.35 * contrast_score + 0.10 * min(1.0, blue_strip * 3.0))

    @staticmethod
    def _stroke_density_score(roi_bgr: np.ndarray) -> float:
        """
        Measures horizontal edge transitions typical of alphanumeric character rows.
        Helps suppress smooth bumper reflections, solid grilles, and sky/road blobs.
        """
        if roi_bgr is None or roi_bgr.size == 0:
            return 0.0
        gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY) if roi_bgr.ndim == 3 else roi_bgr
        h, w = gray.shape[:2]
        if h < 8 or w < 18:
            return 0.0
        # Resize to normalized height for consistent stroke statistics
        norm_w = max(48, min(200, int(w * (32.0 / max(1, h)))))
        norm = cv2.resize(gray, (norm_w, 32), interpolation=cv2.INTER_AREA)
        sobel_x = cv2.Sobel(norm, cv2.CV_32F, 1, 0, ksize=3)
        abs_x = np.abs(sobel_x)
        edge_density = float(np.mean(abs_x > 45.0))
        # Character plates typically exhibit 0.16 - 0.52 vertical edge density
        if 0.14 <= edge_density <= 0.58:
            density_score = 1.0
        else:
            density_score = max(0.0, 1.0 - abs(edge_density - 0.32) * 2.5)

        # Count zero-crossing style intensity transitions across the horizontal midline
        band = norm[8:24, :]
        thresh = cv2.threshold(band.astype(np.uint8), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
        transitions = np.mean(np.sum(np.abs(np.diff(thresh.astype(np.int16), axis=1)) > 128, axis=1))
        # Indian plates have ~6-10 characters -> ~12-32 transitions per scanline
        if 8.0 <= transitions <= 38.0:
            trans_score = 1.0
        else:
            trans_score = max(0.0, 1.0 - abs(transitions - 20.0) / 22.0)

        return 0.55 * density_score + 0.45 * trans_score

    def detect_candidates_in_vehicle(
        self,
        frame: np.ndarray,
        vehicle: Dict[str, Any],
        max_candidates: int = 3
    ) -> List[Dict[str, Any]]:
        """
        Returns up to max_candidates ranked license plate crops inside a vehicle bbox.
        Allows FrameProcessor to fall back to candidate #2/#3 when candidate #1 is unreadable.
        """
        if frame is None or vehicle is None:
            return []

        try:
            vx1, vy1, vx2, vy2 = [int(round(value)) for value in vehicle["vehicle_bbox"]]
        except (KeyError, TypeError, ValueError):
            logger.warning("Vehicle detection has an invalid bounding box: %s", vehicle)
            return []

        h_frame, w_frame = frame.shape[:2]
        vx1, vy1 = max(0, vx1), max(0, vy1)
        vx2, vy2 = min(w_frame, vx2), min(h_frame, vy2)

        v_width = vx2 - vx1
        v_height = vy2 - vy1
        if v_width < 20 or v_height < 20:
            return []

        vehicle_crop = frame[vy1:vy2, vx1:vx2]
        candidates: List[Dict[str, Any]] = []

        # Mode 1: Dedicated YOLO Plate Model if available
        if self.model is not None:
            try:
                results = self.model(vehicle_crop, conf=self.conf_thresh, verbose=False, device=self.device)
                if results and len(results) > 0 and results[0].boxes and len(results[0].boxes) > 0:
                    ranked_boxes = sorted(
                        results[0].boxes,
                        key=lambda item: float(item.conf[0].item()),
                        reverse=True
                    )[:max_candidates]
                    for box in ranked_boxes:
                        conf = float(box.conf[0].item())
                        px1, py1, px2, py2 = box.xyxy[0].cpu().numpy().astype(int)
                        gx1 = max(0, vx1 + px1)
                        gy1 = max(0, vy1 + py1)
                        gx2 = min(w_frame, vx1 + px2)
                        gy2 = min(h_frame, vy1 + py2)
                        raw_crop = frame[gy1:gy2, gx1:gx2]
                        if gx2 > gx1 and gy2 > gy1 and raw_crop.size > 0:
                            candidates.append({
                                "plate_bbox": [gx1, gy1, gx2, gy2],
                                "plate_detection_confidence": round(conf, 3),
                                "vehicle_association": vehicle,
                                "plate_crop": self._rectify_tilt(raw_crop),
                                "source": "YOLO_PLATE"
                            })
                    if candidates:
                        return candidates
            except Exception as e:
                logger.debug(f"YOLO plate detection failed on vehicle crop: {e}")

        # Mode 2: Multi-cue geometric + color + stroke-density ROI localization
        ranked_rois = self._locate_plate_candidates(vehicle_crop, vx1, vy1, w_frame, h_frame, max_candidates=max_candidates)
        for gx1, gy1, gx2, gy2, conf in ranked_rois:
            raw_crop = frame[gy1:gy2, gx1:gx2]
            if raw_crop.size > 0:
                candidates.append({
                    "plate_bbox": [gx1, gy1, gx2, gy2],
                    "plate_detection_confidence": round(conf, 3),
                    "vehicle_association": vehicle,
                    "plate_crop": self._rectify_tilt(raw_crop),
                    "source": "MULTI_CUE_OPENCV"
                })

        return candidates

    def detect_in_vehicle(self, frame: np.ndarray, vehicle: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Detects the top-ranked license plate inside a specific vehicle bounding box."""
        candidates = self.detect_candidates_in_vehicle(frame, vehicle, max_candidates=1)
        return candidates[0] if candidates else None

    def _locate_plate_candidates(
        self,
        vehicle_crop: np.ndarray,
        vx1: int,
        vy1: int,
        w_frame: int,
        h_frame: int,
        max_candidates: int = 3
    ) -> List[Tuple[int, int, int, int, float]]:
        """
        Locates top-K license plate candidates using:
          - Sobel vertical-edge / morphological gradient masks (two scales)
          - Blackhat (dark text on bright plate) & Tophat (light text on dark/EV/rental plate)
          - Bright & yellow/green HSV surface masks
          - Character stroke density + horizontal transition verification
          - Non-maximum suppression (IoU deduplication)
        """
        vh, vw = vehicle_crop.shape[:2]
        if vh < 20 or vw < 20:
            return []

        y_start = int(vh * 0.30)
        y_end = int(vh * 0.98)
        search_roi = vehicle_crop[y_start:y_end, :]
        if search_roi.size == 0:
            return []

        gray = cv2.cvtColor(search_roi, cv2.COLOR_BGR2GRAY)
        gray = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 8)).apply(gray)

        hsv = cv2.cvtColor(search_roi, cv2.COLOR_BGR2HSV) if search_roi.ndim == 3 else None

        masks = []
        # 1. Multi-scale morphological gradient masks
        for kernel_size in ((9, 3), (15, 5)):
            kernel = cv2.getStructuringElement(cv2.MORPH_RECT, kernel_size)
            gradient = cv2.morphologyEx(gray, cv2.MORPH_GRADIENT, kernel)
            masks.append(cv2.threshold(gradient, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1])

        # 2. Blackhat (dark letters on white/yellow plate)
        bh_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (15, 5))
        blackhat = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, bh_kernel)
        masks.append(cv2.threshold(blackhat, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1])

        # 3. Tophat (bright letters on green EV / black rental plate)
        tophat = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, bh_kernel)
        masks.append(cv2.threshold(tophat, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1])

        # 4. Bright Otsu surface mask
        masks.append(cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1])

        # 5. HSV commercial yellow & EV green plate masks
        if hsv is not None:
            yellow_mask = cv2.inRange(hsv, np.array([15, 70, 95]), np.array([38, 255, 255]))
            green_mask = cv2.inRange(hsv, np.array([38, 65, 50]), np.array([86, 255, 255]))
            if np.count_nonzero(yellow_mask) > 150:
                masks.append(yellow_mask)
            if np.count_nonzero(green_mask) > 150:
                masks.append(green_mask)

        raw_scored: List[Tuple[float, List[int], float]] = []

        for mask in masks:
            closed = cv2.morphologyEx(
                mask,
                cv2.MORPH_CLOSE,
                cv2.getStructuringElement(cv2.MORPH_RECT, (max(3, vw // 35), 3))
            )
            contours, _ = cv2.findContours(closed, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
            for c in contours:
                x, y, w, h = cv2.boundingRect(c)
                min_width = max(18, int(vw * 0.08))
                min_height = max(8, int(vh * 0.025))
                if w < min_width or h < min_height:
                    continue

                aspect = float(w) / float(h)
                area = w * h
                rel_area = area / float(max(1, vw * (y_end - y_start)))
                # Allow near-square Indian motorcycle/truck 2-line plates (1.15) up to wide HSRP (7.0)
                if not 1.15 <= aspect <= 7.0 or not 0.003 <= rel_area <= 0.35:
                    continue

                pad_x = max(3, int(w * 0.08))
                pad_y = max(3, int(h * 0.18))
                bx1 = max(0, x - pad_x)
                by1 = max(0, (y + y_start) - pad_y)
                bx2 = min(vw, x + w + pad_x)
                by2 = min(vh, (y + y_start) + h + pad_y)

                cand_crop = vehicle_crop[by1:by2, bx1:bx2]
                if cand_crop.size == 0:
                    continue

                center_dist = abs((x + w / 2.0) - (vw / 2.0)) / max(1.0, vw / 2.0)
                vertical = (y + h / 2.0) / max(1.0, (y_end - y_start))
                aspect_score = max(0.0, 1.0 - abs(aspect - 3.2) / 3.8)
                color_score = self._plate_color_prior_score(cand_crop)
                stroke_score = self._stroke_density_score(cand_crop)

                score = (
                    0.26 * aspect_score
                    + 0.22 * max(0.0, 1.0 - center_dist)
                    + 0.14 * min(1.0, vertical)
                    + 0.20 * color_score
                    + 0.18 * stroke_score
                )
                gx1 = max(0, min(w_frame, vx1 + bx1))
                gy1 = max(0, min(h_frame, vy1 + by1))
                gx2 = max(0, min(w_frame, vx1 + bx2))
                gy2 = max(0, min(h_frame, vy1 + by2))
                if gx2 > gx1 and gy2 > gy1:
                    conf = min(0.96, max(0.45, 0.42 + score * 0.54))
                    raw_scored.append((score, [gx1, gy1, gx2, gy2], conf))

        # Sort descending and apply IoU Non-Maximum Suppression
        raw_scored.sort(key=lambda item: item[0], reverse=True)
        selected: List[Tuple[int, int, int, int, float]] = []
        for _, bbox, conf in raw_scored:
            if any(self._compute_iou(bbox, [s[0], s[1], s[2], s[3]]) > 0.45 for s in selected):
                continue
            selected.append((bbox[0], bbox[1], bbox[2], bbox[3], conf))
            if len(selected) >= max_candidates:
                break

        if selected:
            return selected

        # Last-resort bumper fallback marked strictly low confidence (0.40)
        fb_x1 = max(0, min(w_frame, int(vx1 + vw * 0.20)))
        fb_y1 = max(0, min(h_frame, int(vy1 + vh * 0.58)))
        fb_x2 = max(0, min(w_frame, int(vx1 + vw * 0.80)))
        fb_y2 = max(0, min(h_frame, int(vy1 + vh * 0.92)))
        if (fb_x2 - fb_x1) > 20 and (fb_y2 - fb_y1) > 10:
            return [(fb_x1, fb_y1, fb_x2, fb_y2, 0.40)]

        return []

    def detect_plates(self, frame: np.ndarray, vehicles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Detects license plates across all detected vehicles in the frame."""
        results = []
        if not vehicles:
            return results
        for vehicle in vehicles:
            plate_res = self.detect_in_vehicle(frame, vehicle)
            if plate_res is not None:
                results.append(plate_res)
        return results
