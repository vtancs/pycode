"""
Fire & smoke detection for video sources.

Works today with a lightweight OpenCV color/motion heuristic (no model
weights required). If `ultralytics` is installed and a trained
fire/smoke YOLO model path is supplied via --model, that backend is
used instead for higher accuracy.

Source can be a local video file, an HTTP(S) stream URL, an RTSP URI,
or a webcam index -- cv2.VideoCapture() handles all of them the same
way, so switching later is just changing --source.
"""

import argparse
import time
from dataclasses import dataclass

import cv2
import numpy as np


@dataclass
class Detection:
    label: str
    confidence: float
    box: tuple[int, int, int, int]  # x1, y1, x2, y2


class ColorMotionFireDetector:
    """Heuristic fire detector: HSV color mask for flame-colored regions,
    filtered by contour size and flicker (frame-to-frame intensity change),
    since fire/flame areas vary brightness rapidly while static orange
    objects do not."""

    def __init__(self, min_area: int = 1500):
        self.min_area = min_area
        self._prev_gray = None

    def detect(self, frame: np.ndarray) -> list[Detection]:
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)

        lower = np.array([0, 90, 140], dtype=np.uint8)
        upper = np.array([35, 255, 255], dtype=np.uint8)
        mask = cv2.inRange(hsv, lower, upper)

        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        mask = cv2.dilate(mask, np.ones((5, 5), np.uint8), iterations=2)

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        flicker = np.zeros_like(gray)
        if self._prev_gray is not None:
            flicker = cv2.absdiff(gray, self._prev_gray)
        self._prev_gray = gray

        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        detections = []
        for c in contours:
            area = cv2.contourArea(c)
            if area < self.min_area:
                continue

            x, y, w, h = cv2.boundingRect(c)
            region_mask = mask[y:y + h, x:x + w]
            color_ratio = cv2.countNonZero(region_mask) / float(w * h)

            region_flicker = flicker[y:y + h, x:x + w]
            flicker_score = float(np.mean(region_flicker)) / 255.0 if region_flicker.size else 0.0

            confidence = min(0.99, 0.55 * color_ratio + 0.45 * min(1.0, flicker_score * 6))
            if confidence < 0.35:
                continue

            detections.append(Detection("fire", confidence, (x, y, x + w, y + h)))

        return detections


class YoloFireDetector:
    """Wraps an ultralytics YOLO model trained on fire/smoke classes."""

    def __init__(self, weights_path: str, conf_threshold: float = 0.5):
        from ultralytics import YOLO  # deferred import, optional dependency

        self.model = YOLO(weights_path)
        self.conf_threshold = conf_threshold

    def detect(self, frame: np.ndarray) -> list[Detection]:
        results = self.model(frame, verbose=False)[0]
        detections = []
        for box in results.boxes:
            label = self.model.names[int(box.cls[0])]
            conf = float(box.conf[0])
            if label not in ("fire", "smoke") or conf < self.conf_threshold:
                continue
            x1, y1, x2, y2 = map(int, box.xyxy[0])
            detections.append(Detection(label, conf, (x1, y1, x2, y2)))
        return detections


def build_detector(model_path: str | None):
    if model_path:
        try:
            return YoloFireDetector(model_path)
        except ImportError:
            print("ultralytics not installed; falling back to color/motion detector")
        except Exception as exc:
            print(f"Could not load YOLO model ({exc}); falling back to color/motion detector")
    return ColorMotionFireDetector()


def send_alert(detections: list[Detection]):
    # Hook for Firebase / webhook / SMS, etc. Kept as a no-op stub so this
    # script runs standalone; wire in a real notifier here when ready.
    labels = ", ".join(f"{d.label} ({d.confidence:.2f})" for d in detections)
    print(f"[ALERT] {time.strftime('%Y-%m-%d %H:%M:%S')} - Fire/smoke detected: {labels}")


def annotate(frame: np.ndarray, detections: list[Detection]) -> np.ndarray:
    for d in detections:
        x1, y1, x2, y2 = d.box
        color = (0, 0, 255) if d.label == "fire" else (180, 180, 180)
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
        cv2.putText(
            frame, f"{d.label.upper()} {d.confidence:.2f}",
            (x1, max(0, y1 - 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2,
        )
    return frame


def run(source: str, model_path: str | None, output_path: str | None, display: bool):
    detector = build_detector(model_path)

    cap = cv2.VideoCapture(source)
    if not cap.isOpened():
        raise RuntimeError(f"Could not open video source: {source}")

    writer = None
    if output_path:
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        writer = cv2.VideoWriter(output_path, fourcc, fps, (width, height))

    frame_count = 0
    alert_cooldown_frames = 0
    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                break
            frame_count += 1

            detections = detector.detect(frame)
            frame = annotate(frame, detections)

            if detections and alert_cooldown_frames == 0:
                send_alert(detections)
                alert_cooldown_frames = int(cap.get(cv2.CAP_PROP_FPS) or 25)
            alert_cooldown_frames = max(0, alert_cooldown_frames - 1)

            if writer:
                writer.write(frame)
            if display:
                cv2.imshow("Fire & Smoke Detection", frame)
                if cv2.waitKey(1) & 0xFF == ord("q"):
                    break
    finally:
        cap.release()
        if writer:
            writer.release()
        if display:
            cv2.destroyAllWindows()

    print(f"Processed {frame_count} frames from {source}")


def parse_args():
    parser = argparse.ArgumentParser(description="Detect fire/smoke in a video file, URL, or RTSP stream.")
    parser.add_argument("--source", required=True, help="Video file path, stream URL, RTSP URI, or webcam index")
    parser.add_argument("--model", default=None, help="Optional path to a trained YOLO fire/smoke .pt model")
    parser.add_argument("--output", default=None, help="Optional path to write the annotated video to")
    parser.add_argument("--display", action="store_true", help="Show the annotated video in a window")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run(args.source, args.model, args.output, args.display)
