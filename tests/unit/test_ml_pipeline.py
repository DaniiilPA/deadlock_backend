from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock

from PIL import Image
import pytest

import app.ml.model as model_module
from app.ml.model import ModelPipeline


def _write_jpeg(path: Path, size: tuple[int, int] = (200, 150)) -> Path:
    img = Image.new("RGB", size, color=(120, 160, 200))
    buf = BytesIO()
    img.save(buf, format="JPEG")
    path.write_bytes(buf.getvalue())
    return path


def test_model_pipeline_raises_when_weights_missing_and_mock_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(model_module, "HAS_ML_LIBS", False)
    frame = _write_jpeg(tmp_path / "valid.jpg")
    pipeline = ModelPipeline(
        yolo_path=str(tmp_path / "missing_best.pt"),
        allow_mock_ml=False,
    )
    assert pipeline.yolo_model is None
    with pytest.raises(RuntimeError, match="ALLOW_MOCK_ML=false"):
        pipeline.process_frame(str(frame))


def test_model_pipeline_uses_mock_only_when_explicitly_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(model_module, "HAS_ML_LIBS", False)
    frame = _write_jpeg(tmp_path / "demo.jpg")
    pipeline = ModelPipeline(
        yolo_path=str(tmp_path / "missing_best.pt"),
        allow_mock_ml=True,
    )
    dets, embs = pipeline.process_frame(str(frame))
    assert len(dets) == 2
    assert len(embs) == 2
    assert {d["class"] for d in dets} == {"excavator", "dump_truck"}
    assert all(len(e["vector"]) == 64 for e in embs)


def test_model_pipeline_raises_value_error_on_corrupt_image_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(model_module, "HAS_ML_LIBS", False)
    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_bytes(b"<html><body>Camera login required</body></html>")

    pipeline = ModelPipeline(
        yolo_path=str(tmp_path / "missing_best.pt"),
        allow_mock_ml=True,
    )
    with pytest.raises(ValueError, match="Повреждённое"):
        pipeline.process_frame(str(corrupt))


def test_model_pipeline_clamps_and_skips_degenerate_bboxes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(model_module, "HAS_ML_LIBS", False)
    frame = _write_jpeg(tmp_path / "frame.jpg", size=(200, 150))
    pipeline = ModelPipeline(
        yolo_path=str(tmp_path / "missing_best.pt"),
        allow_mock_ml=False,
    )

    def _fake_box(cls_id: int, conf: float, xyxy: list[float]):
        box = MagicMock()
        box.cls = [MagicMock(item=MagicMock(return_value=cls_id))]
        box.conf = [MagicMock(item=MagicMock(return_value=conf))]
        box.xyxy = [MagicMock(tolist=MagicMock(return_value=xyxy))]
        return box

    fake_result = MagicMock()
    fake_result.names = {0: "Excavator"}
    fake_result.boxes = [
        _fake_box(0, 0.9, [50.0, 50.0, 50.0, 100.0]),  # degenerate width=0 -> skipped
        _fake_box(0, 0.85, [-10.0, -5.0, 250.0, 180.0]),  # out-of-bounds -> clamped to [0, 0, 200, 150]
    ]
    pipeline.yolo_model = MagicMock(return_value=[fake_result])

    dets, embs = pipeline.process_frame(str(frame))
    assert len(dets) == 1
    assert dets[0]["idx"] == 0
    assert dets[0]["class"] == "excavator"
    assert dets[0]["bbox"] == [0, 0, 200, 150]
    assert len(embs) == 1
    assert embs[0]["idx"] == 0
    assert len(embs[0]["vector"]) == 64


def test_extract_embedding_fallback_covers_full_8x8_grayscale_crop(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(model_module, "HAS_ML_LIBS", False)
    # Top half black, bottom half white -> full 8x8 grayscale captures bottom half (unlike old RGB[:64] bug)
    img = Image.new("RGB", (64, 64), color=(0, 0, 0))
    for y in range(32, 64):
        for x in range(64):
            img.putpixel((x, y), (255, 255, 255))

    pipeline = ModelPipeline(yolo_path="nonexistent.pt", allow_mock_ml=False)
    vec = pipeline.extract_embedding(img)
    assert len(vec) == 64
    assert all(v == 0.0 for v in vec[:24])
    assert all(v > 0.1 for v in vec[40:])
