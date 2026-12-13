from pydantic import ValidationError
import pytest

from app.schemas.monitoring import DetectionItem, EmbeddingItem


def test_detection_and_embedding_item_contracts():
    det = DetectionItem.model_validate(
        {"idx": 0, "class": "excavator", "confidence": 0.92, "bbox": [10, 20, 100, 200]}
    )
    assert det.class_name == "excavator"
    assert det.model_dump(by_alias=True)["class"] == "excavator"

    emb = EmbeddingItem.model_validate({"idx": 0, "vector": [0.1, 0.2, 0.3]})
    assert len(emb.vector) == 3

    with pytest.raises(ValidationError):
        DetectionItem.model_validate(
            {"idx": 0, "class": "excavator", "confidence": 1.5, "bbox": [1, 2, 3]}
        )
