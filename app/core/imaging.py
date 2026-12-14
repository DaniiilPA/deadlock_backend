import base64
import io
import os
from PIL import Image, ImageDraw, ImageFont

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def _detect_image_mime(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"BM"):
        return "image/bmp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return "image/jpeg"


def image_file_to_base64(image_path: str) -> str:
    with open(image_path, "rb") as f:
        raw = f.read()
        mime = _detect_image_mime(raw)
        encoded = base64.b64encode(raw).decode("utf-8")
        return f"data:{mime};base64,{encoded}"


def render_annotated_frame(
    image_path: str,
    detections: list[dict],
    class_name_map: dict[str, str],
) -> tuple[str, list[str]]:
    if not os.path.exists(image_path):
        return "", []

    with Image.open(image_path) as img:
        annotated = img.convert("RGB")
        draw = ImageDraw.Draw(annotated)

        try:
            font = ImageFont.truetype(FONT_PATH, 18)
        except OSError:
            font = ImageFont.load_default()

        detected_labels: list[str] = []

        for d in detections:
            bbox = d.get("bbox", [])
            if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                continue

            try:
                x1, x2 = sorted((int(bbox[0]), int(bbox[2])))
                y1, y2 = sorted((int(bbox[1]), int(bbox[3])))
            except (TypeError, ValueError):
                continue
            raw_cls = str(d.get("class") or "").strip().lower()
            if not raw_cls:
                continue

            label_ru = class_name_map.get(raw_cls, raw_cls.capitalize())
            detected_labels.append(label_ru)

            draw.rectangle([x1, y1, x2, y2], outline="#16a34a", width=3)

            text_bbox = draw.textbbox((x1, y1), label_ru, font=font)
            text_w = text_bbox[2] - text_bbox[0]
            text_h = text_bbox[3] - text_bbox[1]
            box_top = max(0, y1 - text_h - 6)

            draw.rectangle([x1, box_top, x1 + text_w + 10, y1], fill="#16a34a")
            draw.text((x1 + 5, box_top + 2), label_ru, fill="#ffffff", font=font)

        buffer = io.BytesIO()
        annotated.save(buffer, format="JPEG", quality=85)
        encoded = base64.b64encode(buffer.getvalue()).decode("utf-8")

        return f"data:image/jpeg;base64,{encoded}", list(dict.fromkeys(detected_labels))
