"""
IVACS V-TRACE License Plate OCR Engine (Enhanced Multi-Variant + Consensus Voting)
Uses EasyOCR with:
  - Automatic Indian plate type classification (PRIVATE_WHITE, COMMERCIAL_YELLOW, EV_GREEN, etc.)
  - HSV-based HSRP blue 'IND' strip detection & removal
  - Two-line Indian plate detection & stitching (motorcycles / autos / heavy trucks)
  - 7+ contrast/illumination preprocessing variants (CLAHE, Otsu, Adaptive, Inverted, Sharpened, Gamma)
  - Early-exit fast path on high-confidence exact Indian registration match
  - Multi-variant weighted consensus voting
  - Strict positional slot disambiguation (Standard, 1-digit RTO, 3-letter series, BH-Series)
"""

import re
import logging
from collections import defaultdict
from typing import Dict, Any, Optional, List, Tuple
import numpy as np
import cv2
import easyocr
import torch
from backend.config import OCR_CONF_THRESHOLD, FORCE_CPU

logger = logging.getLogger("vtrace.plate_ocr")


class PlateOCR:
    """Optical Character Recognition for license plate crops using EasyOCR."""

    # Valid Indian State/UT Codes (including legacy OR/UA/TG aliases avoided unless valid)
    INDIAN_STATE_CODES = {
        "AN", "AP", "AR", "AS", "BR", "CG", "CH", "DD", "DL", "DN",
        "GA", "GJ", "HP", "HR", "JH", "JK", "KA", "KL", "LA", "LD",
        "MH", "ML", "MN", "MP", "MZ", "NL", "OD", "PB", "PY", "RJ",
        "SK", "TN", "TR", "TS", "TG", "UK", "UP", "WB"
    }

    ALPHA_TO_DIGIT = {
        "O": "0", "D": "0", "Q": "0",
        "I": "1", "L": "1",
        "Z": "2",
        "S": "5",
        "G": "6",
        "T": "7",
        "B": "8",
    }
    DIGIT_TO_ALPHA = {
        "0": "O",
        "1": "I",
        "2": "Z",
        "5": "S",
        "6": "G",
        "7": "T",
        "8": "B",
    }

    def __init__(self, languages: list = None, conf_thresh: float = OCR_CONF_THRESHOLD):
        self.conf_thresh = conf_thresh
        self.languages = languages or ["en"]
        self.use_gpu = torch.cuda.is_available() and not FORCE_CPU
        logger.info(f"Initializing EasyOCR reader (gpu={self.use_gpu}, languages={self.languages})")
        self.reader = easyocr.Reader(self.languages, gpu=self.use_gpu)

    @staticmethod
    def classify_plate_type(plate_crop: np.ndarray) -> str:
        """
        Classifies Indian license plate category from HSV color distribution:
          - PRIVATE_WHITE (black text on white)
          - COMMERCIAL_YELLOW (black text on yellow)
          - EV_GREEN (white/yellow text on green)
          - RENTAL_BLACK (yellow text on black)
          - TEMP_RED (white text on red)
        """
        if plate_crop is None or not isinstance(plate_crop, np.ndarray) or plate_crop.size == 0:
            return "UNKNOWN"
        if plate_crop.ndim != 3:
            return "PRIVATE_WHITE"

        hsv = cv2.cvtColor(plate_crop, cv2.COLOR_BGR2HSV)
        h_ch, s_ch, v_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]

        yellow_ratio = float(np.mean((h_ch >= 16) & (h_ch <= 38) & (s_ch > 75) & (v_ch > 95)))
        green_ratio = float(np.mean((h_ch >= 38) & (h_ch <= 86) & (s_ch > 65) & (v_ch > 45)))
        red_ratio = float(np.mean(((h_ch <= 10) | (h_ch >= 170)) & (s_ch > 95) & (v_ch > 75)))
        white_ratio = float(np.mean((s_ch < 60) & (v_ch > 140)))
        black_ratio = float(np.mean(v_ch < 65))

        if green_ratio >= 0.30:
            return "EV_GREEN"
        if yellow_ratio >= 0.30:
            return "COMMERCIAL_YELLOW"
        if red_ratio >= 0.32:
            return "TEMP_RED"
        if black_ratio >= 0.45 and yellow_ratio >= 0.06:
            return "RENTAL_BLACK"
        if white_ratio >= 0.25:
            return "PRIVATE_WHITE"
        return "UNKNOWN"

    @staticmethod
    def _strip_hsrp_blue_band(img_bgr_or_gray: np.ndarray, color_ref_bgr: Optional[np.ndarray] = None) -> Optional[np.ndarray]:
        """Detects the left blue 'IND' HSRP strip using HSV mask and crops it cleanly."""
        ref = color_ref_bgr if color_ref_bgr is not None else (img_bgr_or_gray if img_bgr_or_gray.ndim == 3 else None)
        if ref is None or ref.size == 0:
            return None
        h, w = ref.shape[:2]
        if w / max(1, h) < 2.2:
            return None
        left_band_max = max(6, int(w * 0.18))
        hsv = cv2.cvtColor(ref[:, :left_band_max], cv2.COLOR_BGR2HSV)
        blue_mask = (hsv[:, :, 0] >= 95) & (hsv[:, :, 0] <= 135) & (hsv[:, :, 1] > 80) & (hsv[:, :, 2] > 55)
        col_blue_fraction = np.mean(blue_mask, axis=0)
        blue_cols = np.where(col_blue_fraction > 0.30)[0]
        if len(blue_cols) > 0:
            cut_x = min(int(w * 0.18), int(blue_cols[-1]) + 3)
            if w - cut_x > int(w * 0.65):
                return img_bgr_or_gray[:, cut_x:]
        # Geometric fallback for wide landscape plates
        if w / max(1, h) >= 2.5:
            cut_x = int(w * 0.12)
            if cut_x > 5:
                return img_bgr_or_gray[:, cut_x:]
        return None

    @staticmethod
    def _apply_gamma(gray: np.ndarray, gamma: float = 0.6) -> np.ndarray:
        """Brightens dark/nighttime CCTV crops (gamma < 1.0 brightens shadows)."""
        inv_gamma = max(0.1, float(gamma))
        table = np.array([((i / 255.0) ** inv_gamma) * 255 for i in np.arange(256)], dtype=np.uint8)
        return cv2.LUT(gray, table)

    def preprocess_plate(self, plate_crop: np.ndarray) -> np.ndarray:
        """Enhance plate crop contrast and resolution for OCR readability."""
        if plate_crop is None or plate_crop.size == 0:
            return plate_crop

        h, w = plate_crop.shape[:2]
        if h < 50 or w < 120:
            scale = max(2.0, 60.0 / max(1, h))
            plate_crop = cv2.resize(plate_crop, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC)

        gray = cv2.cvtColor(plate_crop, cv2.COLOR_BGR2GRAY) if len(plate_crop.shape) == 3 else plate_crop
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        enhanced = clahe.apply(gray)
        return cv2.bilateralFilter(enhanced, 7, 50, 50)

    def _preprocess_variants(self, plate_crop: np.ndarray) -> List[np.ndarray]:
        """Return multi-contrast crops for white, yellow, green EV, shadowed, HSRP, and blurred plates."""
        if plate_crop is None or plate_crop.size == 0:
            return []
        h, w = plate_crop.shape[:2]

        # Upscale factor for optimal EasyOCR character height (~160-200px)
        scale = max(3.0, min(6.0, max(160.0 / max(1, h), 360.0 / max(1, w))))
        resized = cv2.resize(
            plate_crop,
            (max(1, int(w * scale)), max(1, int(h * scale))),
            interpolation=cv2.INTER_CUBIC
        )
        gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY) if resized.ndim == 3 else resized
        mean_lum = float(np.mean(gray))

        # Variant 1: CLAHE + Bilateral Noise Filtering
        clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(gray)
        denoised = cv2.bilateralFilter(clahe, 5, 35, 35)

        # Variant 2: High Contrast Otsu Binarization
        otsu = cv2.threshold(denoised, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]

        # Variant 3: Adaptive Gaussian Thresholding
        adaptive = cv2.adaptiveThreshold(
            denoised, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY, 31, 7
        )

        # Variant 4: Inverted Binarization (for green EV, black rental, dark backgrounds)
        inverted = cv2.bitwise_not(otsu)

        # Variant 5: Unsharp Mask Sharpening
        kernel_sharp = np.array([[0, -1, 0], [-1, 5, -1], [0, -1, 0]], dtype=np.float32)
        sharpened = cv2.filter2D(denoised, -1, kernel_sharp)

        variants: List[np.ndarray] = [resized, denoised, otsu, adaptive, inverted, sharpened]

        # Variant 6: Gamma boost for low-light / shadowed nighttime CCTV frames
        if mean_lum < 110.0:
            gamma_boosted = self._apply_gamma(gray, gamma=0.55)
            gamma_clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8)).apply(gamma_boosted)
            variants.append(gamma_clahe)

        # Variant 7: HSV-guided HSRP blue 'IND' strip crop
        hsrp_crop = self._strip_hsrp_blue_band(denoised, color_ref_bgr=resized if resized.ndim == 3 else None)
        if hsrp_crop is not None and hsrp_crop.size > 0:
            variants.append(hsrp_crop)

        return variants

    @staticmethod
    def _order_ocr_tokens_reading_order(results: list, crop_height: int) -> List[Any]:
        """
        Orders OCR boxes in human reading order, supporting BOTH single-line plates
        and two-line Indian motorcycle/auto/truck plates.
        """
        if len(results) <= 1:
            return results

        items_with_center = []
        for item in results:
            pts = item[0]
            cx = sum(p[0] for p in pts) / 4.0
            cy = sum(p[1] for p in pts) / 4.0
            bh = max(p[1] for p in pts) - min(p[1] for p in pts)
            items_with_center.append((cx, cy, bh, item))

        ys = [c[1] for c in items_with_center]
        avg_h = max(10.0, float(np.mean([c[2] for c in items_with_center])))

        # If vertical spread exceeds ~0.85 * avg char height, treat as a two-line plate
        if (max(ys) - min(ys)) > max(avg_h * 0.85, crop_height * 0.25):
            mid_y = (max(ys) + min(ys)) / 2.0
            top_row = sorted([c for c in items_with_center if c[1] <= mid_y], key=lambda c: c[0])
            bottom_row = sorted([c for c in items_with_center if c[1] > mid_y], key=lambda c: c[0])
            return [c[3] for c in top_row + bottom_row]

        items_with_center.sort(key=lambda c: c[0])
        return [c[3] for c in items_with_center]

    def _is_strict_indian_plate(self, text: Optional[str]) -> bool:
        if not text:
            return False
        if re.match(r"^([A-Z]{2})(\d{1,2})([A-Z]{1,3})(\d{4})$", text):
            return text[:2] in self.INDIAN_STATE_CODES
        if re.match(r"^(\d{2})BH(\d{4})([A-Z]{1,2})$", text):
            return True
        return False

    def recognize(self, plate_crop: np.ndarray) -> Dict[str, Any]:
        """
        Extracts license plate text from ROI using multi-variant binarization,
        reading-order stitching (1- or 2-line), consensus voting, and slot-guided repair.
        """
        if plate_crop is None or not isinstance(plate_crop, np.ndarray) or plate_crop.size == 0:
            return {
                "raw_text": "",
                "normalized_text": None,
                "ocr_confidence": 0.0,
                "plate_type": "UNKNOWN",
                "variants_evaluated": 0,
            }

        plate_type = self.classify_plate_type(plate_crop)

        try:
            candidates: List[Tuple[float, str, float, Optional[str], bool]] = []
            vote_weights: Dict[str, float] = defaultdict(float)
            variants = self._preprocess_variants(plate_crop)
            evaluated = 0

            for variant in variants:
                evaluated += 1
                results = self.reader.readtext(
                    variant,
                    detail=1,
                    paragraph=False,
                    allowlist="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
                )
                if not results:
                    continue

                ordered = self._order_ocr_tokens_reading_order(results, variant.shape[0])
                pieces = [item[1].strip() for item in ordered if item[1].strip()]
                confidences = [float(item[2]) for item in ordered if item[1].strip()]
                if not pieces:
                    continue

                raw_text = " ".join(pieces)
                avg_confidence = float(np.mean(confidences))
                normalized = self._normalize_plate(raw_text, avg_confidence)
                strict_match = self._is_strict_indian_plate(normalized)

                if normalized:
                    vote_weights[normalized] += (avg_confidence * (1.8 if strict_match else 1.0))

                quality = (4.0 if strict_match else (2.0 if normalized else 0.0)) + avg_confidence
                candidates.append((quality, raw_text, avg_confidence, normalized, strict_match))

                # Early-exit fast path for clean high-confidence Indian plate reads
                if strict_match and avg_confidence >= 0.90 and evaluated >= 2:
                    break

            if not candidates:
                return {
                    "raw_text": "",
                    "normalized_text": None,
                    "ocr_confidence": 0.0,
                    "plate_type": plate_type,
                    "variants_evaluated": evaluated,
                }

            # Consensus boost: reward normalized plates agreed upon by multiple variants
            best_tuple = max(
                candidates,
                key=lambda item: item[0] + (vote_weights.get(item[3], 0.0) * 0.45 if item[3] else 0.0)
            )
            _, raw_text, avg_confidence, normalized_text, strict_match = best_tuple

            consensus_bonus = 0.0
            if normalized_text and vote_weights[normalized_text] > avg_confidence * 1.8:
                consensus_bonus = 0.06
            final_conf = min(
                0.999,
                round(avg_confidence * (1.15 if strict_match else (1.05 if normalized_text else 1.0)) + consensus_bonus, 3)
            )

            return {
                "raw_text": raw_text,
                "normalized_text": normalized_text,
                "ocr_confidence": final_conf,
                "plate_type": plate_type,
                "variants_evaluated": evaluated,
            }

        except Exception as e:
            logger.error(f"Error during OCR recognition: {e}")
            return {
                "raw_text": "",
                "normalized_text": None,
                "ocr_confidence": 0.0,
                "plate_type": plate_type,
                "variants_evaluated": 0,
            }

    def _normalize_plate(self, raw_text: str, confidence: float) -> Optional[str]:
        """
        Normalize plate string with positional slot disambiguation.
        Handles:
          - Standard Indian format: AA 00 AA 0000 / AA 00 A 0000
          - 1-digit RTO format: AA 0 AA 0000
          - Delhi/3-letter series format: DL 01 CAB 1234
          - Bharat Series (BH) format: 22 BH 1234 AA
        """
        minimum_confidence = max(0.12, self.conf_thresh * 0.50)

        cleaned_raw = (raw_text or "").upper()
        cleaned_raw = re.sub(r"\b(IND|INDIA)\b", "", cleaned_raw)
        cleaned = re.sub(r"[^A-Z0-9]", "", cleaned_raw)

        # Handle glued 'IND' prefix on 12-13 char reads (e.g. INDTN01AB1234)
        if len(cleaned) >= 12 and cleaned.startswith("IND"):
            cleaned = cleaned[3:]

        if confidence < minimum_confidence or len(cleaned) < 4 or len(cleaned) > 12:
            return None

        # Pattern 1: Standard Indian Format (1-2 digit RTO, 1-3 series letters, 4 digits)
        std_match = re.match(r"^([A-Z]{2})(\d{1,2})([A-Z]{1,3})(\d{4})$", cleaned)
        if std_match and std_match.group(1) in self.INDIAN_STATE_CODES:
            return cleaned

        # Pattern 2: Bharat Series (BH) Format (e.g., 22BH1234A, 22BH1234AA)
        bh_match = re.match(r"^(\d{2})BH(\d{4})([A-Z]{1,2})$", cleaned)
        if bh_match:
            return cleaned

        a2d = self.ALPHA_TO_DIGIT
        d2a = self.DIGIT_TO_ALPHA

        # Step 2a: Positional repair for BH-series plates (e.g., 2ZBH1234A)
        if 9 <= len(cleaned) <= 10:
            bh_chars = list(cleaned)
            bh_chars[0] = a2d.get(bh_chars[0], bh_chars[0])
            bh_chars[1] = a2d.get(bh_chars[1], bh_chars[1])
            bh_chars[2] = d2a.get(bh_chars[2], bh_chars[2])
            bh_chars[3] = d2a.get(bh_chars[3], bh_chars[3])
            if bh_chars[2] == "B" and bh_chars[3] == "H":
                for i in range(4, 8):
                    bh_chars[i] = a2d.get(bh_chars[i], bh_chars[i])
                for i in range(8, len(bh_chars)):
                    bh_chars[i] = d2a.get(bh_chars[i], bh_chars[i])
                bh_cand = "".join(bh_chars)
                if re.match(r"^(\d{2})BH(\d{4})([A-Z]{1,2})$", bh_cand):
                    return bh_cand

        # Step 2b: Positional repair for standard Indian plates (8 to 11 chars)
        if 8 <= len(cleaned) <= 11:
            chars = list(cleaned)
            chars[0] = d2a.get(chars[0], chars[0])
            chars[1] = d2a.get(chars[1], chars[1])
            possible_state = f"{chars[0]}{chars[1]}"

            if possible_state in self.INDIAN_STATE_CODES:
                # Try both 2-digit RTO (prefer when len >= 9) and 1-digit RTO
                rto_lengths = (2, 1) if len(chars) >= 9 else (1,)
                for rto_len in rto_lengths:
                    cand = list(chars)
                    # RTO slots: numeric
                    for i in range(2, 2 + rto_len):
                        cand[i] = a2d.get(cand[i], cand[i])
                    # Last 4 slots: numeric
                    for i in range(len(cand) - 4, len(cand)):
                        cand[i] = a2d.get(cand[i], cand[i])
                    # Series slots (between RTO and last 4 digits): alphabetic
                    series_start = 2 + rto_len
                    series_end = len(cand) - 4
                    if 1 <= (series_end - series_start) <= 3:
                        for i in range(series_start, series_end):
                            if not cand[i].isalpha():
                                cand[i] = d2a.get(cand[i], cand[i])
                        candidate = "".join(cand)
                        if re.match(r"^([A-Z]{2})(\d{1,2})([A-Z]{1,3})(\d{4})$", candidate):
                            return candidate

        # Step 3: Embedded registration regex search in noisy OCR text
        plate_pattern = r"([A-Z0125678]{2})[\s\-]*([0-9ODQILZSBGT]{1,2})[\s\-]*([A-Z0125678]{1,3})[\s\-]*([0-9ODQILZSBGT]{4})"
        match = re.search(plate_pattern, cleaned_raw)
        if match:
            raw_state, raw_rto, raw_series, raw_num = match.groups()
            s0 = d2a.get(raw_state[0], raw_state[0])
            s1 = d2a.get(raw_state[1], raw_state[1])
            state_candidate = f"{s0}{s1}"
            if state_candidate in self.INDIAN_STATE_CODES:
                clean_rto = "".join(a2d.get(c, c) for c in raw_rto)
                clean_num = "".join(a2d.get(c, c) for c in raw_num)
                clean_series = "".join(d2a.get(c, c) if not c.isalpha() else c for c in raw_series)
                final = f"{state_candidate}{clean_rto}{clean_series}{clean_num}"
                if re.match(r"^([A-Z]{2})(\d{1,2})([A-Z]{1,3})(\d{4})$", final):
                    return final

        # Step 4: Tightened fallback for valid non-standard / international plates
        # Require higher confidence and mixed alphanumeric content to suppress junk reads
        if (
            confidence >= max(0.35, self.conf_thresh)
            and re.match(r"^[A-Z0-9]{5,11}$", cleaned)
            and any(c.isalpha() for c in cleaned)
            and any(c.isdigit() for c in cleaned)
        ):
            return cleaned

        return None
