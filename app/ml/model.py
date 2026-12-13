import logging
import os
from typing import Any
import numpy as np
from PIL import Image

from app.core.config import settings
from app.schemas.monitoring import DetectionItem, EmbeddingItem

logger = logging.getLogger("ml_model")

# Guard against compressed JPEG decompression bombs (e.g. >40 MP)
Image.MAX_IMAGE_PIXELS = 40_000_000

try:
    import torch
    import torchvision.models as models
    import torchvision.transforms as transforms
    from ultralytics import YOLO
    HAS_ML_LIBS = True
except ImportError:
    HAS_ML_LIBS = False
    logger.warning("ultralytics/torch не установлены. Режим реального инференса недоступен.")


class ModelPipeline:
    def __init__(
        self,
        yolo_path: str | None = None,
        *,
        allow_mock_ml: bool | None = None,
    ) -> None:
        self.yolo_path = yolo_path if yolo_path is not None else settings.YOLO_MODEL_PATH
        self.allow_mock_ml = (
            allow_mock_ml if allow_mock_ml is not None else settings.ALLOW_MOCK_ML
        )
        self.yolo_model = None
        self.reid_model = None
        self.device = "cuda" if (HAS_ML_LIBS and torch.cuda.is_available()) else "cpu"

        # Загрузка детектора YOLO (Модель 1)
        if HAS_ML_LIBS and os.path.exists(self.yolo_path):
            try:
                self.yolo_model = YOLO(self.yolo_path)
                logger.info(
                    "YOLO модель успешно загружена из '%s' (устройство: %s)",
                    self.yolo_path,
                    self.device,
                )
            except Exception as e:
                logger.error("Не удалось инициализировать YOLO из %s: %s", self.yolo_path, e)
        elif self.allow_mock_ml:
            logger.warning(
                "Файл '%s' не найден, включён демо-эмулятор детекций (ALLOW_MOCK_ML=true)",
                self.yolo_path,
            )
        else:
            logger.error(
                "Веса YOLO '%s' недоступны и ALLOW_MOCK_ML=false — обработка кадров будет отклоняться",
                self.yolo_path,
            )

        # Легковесный экстрактор векторов ReID (Модель 2 на базе MobileNetV3)
        if HAS_ML_LIBS:
            try:
                base_model = models.mobilenet_v3_small(
                    weights=models.MobileNet_V3_Small_Weights.DEFAULT
                )
                base_model.classifier = torch.nn.Identity()
                base_model.eval()
                self.reid_model = base_model.to(self.device)

                self.transform = transforms.Compose([
                    transforms.Resize((224, 224)),
                    transforms.ToTensor(),
                    transforms.Normalize(
                        mean=[0.485, 0.456, 0.406],
                        std=[0.229, 0.224, 0.225],
                    ),
                ])
                logger.info("ReID экстрактор признаков готов (MobileNetV3 -> 576-dim vector)")
            except Exception as e:
                logger.warning(
                    "Не удалось загрузить torchvision MobileNet: %s. Включаем 64-dim фоллбэк.",
                    e,
                )

    def extract_embedding(self, crop_image: Image.Image) -> list[float]:
        """Превращает вырезанную картинку машины в нормализованный вектор признаков."""
        if self.reid_model and HAS_ML_LIBS:
            try:
                tensor = self.transform(crop_image).unsqueeze(0).to(self.device)
                with torch.no_grad():
                    embedding = self.reid_model(tensor).squeeze(0).cpu().numpy()
                norm = float(np.linalg.norm(embedding))
                if norm > 0.0:
                    embedding = embedding / norm
                return [round(float(v), 5) for v in embedding]
            except Exception as exc:
                logger.warning("Сбой MobileNetV3 ReID, переход на 64-dim фоллбэк: %s", exc)

        # Полная 8x8 grayscale-матрица (64 float по всей площади кропа, а не только верхние строки)
        stat = np.asarray(crop_image.convert("L").resize((8, 8)), dtype=np.float32).flatten()
        norm = float(np.linalg.norm(stat)) or 1.0
        return [round(float(v), 5) for v in (stat / norm)]

    def process_frame(self, image_path: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """
        Главный метод инференса:
        Вход: путь к файлу картинки (jpg/png)
        Выход:
          - detection_result: список словарей с боксами и классами
          - embeddings_data: список словарей с векторами признаков
        Поднимает исключение при отсутствии/повреждении кадра или недоступности весов (когда ALLOW_MOCK_ML=False).
        """
        if not os.path.exists(image_path):
            raise FileNotFoundError(f"Кадр не найден по пути: {image_path}")

        try:
            with Image.open(image_path) as raw_image:
                image = raw_image.convert("RGB")
        except Exception as exc:
            raise ValueError(f"Повреждённое или неподдерживаемое изображение {image_path}: {exc}") from exc

        try:
            w, h = image.size
            if w <= 0 or h <= 0:
                raise ValueError(f"Изображение {image_path} имеет нулевые размеры ({w}x{h})")

            detections: list[dict[str, Any]] = []
            embeddings: list[dict[str, Any]] = []

            if self.yolo_model is not None:
                results = self.yolo_model(image, conf=0.30, verbose=False)[0]
                boxes = results.boxes if results.boxes is not None else []
                valid_idx = 0

                for box in boxes:
                    cls_id = int(box.cls[0].item())
                    cls_name = results.names.get(cls_id, f"class_{cls_id}").lower()
                    conf = float(box.conf[0].item())
                    raw_xyxy = [int(v) for v in box.xyxy[0].tolist()]

                    x1 = max(0, min(raw_xyxy[0], w))
                    y1 = max(0, min(raw_xyxy[1], h))
                    x2 = max(0, min(raw_xyxy[2], w))
                    y2 = max(0, min(raw_xyxy[3], h))
                    if x2 <= x1 or y2 <= y1:
                        logger.debug("Пропущен дегенеративный bbox %s (кадр %dx%d)", raw_xyxy, w, h)
                        continue

                    xyxy = [x1, y1, x2, y2]
                    crop = image.crop((x1, y1, x2, y2))
                    vector = self.extract_embedding(crop)

                    detections.append(
                        DetectionItem(
                            idx=valid_idx,
                            class_name=cls_name,
                            confidence=round(conf, 2),
                            bbox=xyxy,
                        ).model_dump(by_alias=True)
                    )
                    embeddings.append(
                        EmbeddingItem(idx=valid_idx, vector=vector).model_dump()
                    )
                    valid_idx += 1

                return detections, embeddings

            if not self.allow_mock_ml:
                raise RuntimeError(
                    f"YOLO модель не загружена (путь: '{self.yolo_path}') и ALLOW_MOCK_ML=false"
                )

            # Явный демо-эмулятор (только при ALLOW_MOCK_ML=true)
            mock_objects = [
                ("excavator", 0.92, [int(w * 0.15), int(h * 0.25), int(w * 0.45), int(h * 0.65)]),
                ("dump_truck", 0.89, [int(w * 0.55), int(h * 0.30), int(w * 0.85), int(h * 0.70)]),
            ]

            for idx, (cls_name, conf, bbox) in enumerate(mock_objects):
                if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
                    continue
                crop = image.crop((bbox[0], bbox[1], bbox[2], bbox[3]))
                vector = self.extract_embedding(crop)
                detections.append(
                    DetectionItem(
                        idx=idx,
                        class_name=cls_name,
                        confidence=conf,
                        bbox=bbox,
                    ).model_dump(by_alias=True)
                )
                embeddings.append(
                    EmbeddingItem(idx=idx, vector=vector).model_dump()
                )

            return detections, embeddings
        finally:
            image.close()
