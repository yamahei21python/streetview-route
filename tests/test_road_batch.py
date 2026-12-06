from __future__ import annotations

import json

import numpy as np
from PIL import Image

from streetview_route.jobs import road_batch
from streetview_route.jobs.road_pipeline import PipelineOptions


def test_run_batch_continues_after_broken_image(tmp_path, monkeypatch) -> None:
    images = tmp_path / "images"
    images.mkdir()
    Image.fromarray(np.zeros((4, 6, 3), dtype=np.uint8)).save(images / "ok.jpg")
    (images / "broken.jpg").write_bytes(b"not a jpeg")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "items": [
                    {"seq": 1, "file": "ok.jpg", "lat": 1, "lng": 2},
                    {"seq": 2, "file": "broken.jpg", "lat": 3, "lng": 4},
                ]
            }
        ),
        encoding="utf-8",
    )

    def fake_analyze(_cam, _rgb, item, **_kwargs):
        return {
            "seq": item["seq"],
            "lat": item["lat"],
            "lng": item["lng"],
            "file": item["file"],
            "width": {},
            "overhead": {},
        }

    monkeypatch.setattr(road_batch, "analyze_item", fake_analyze)
    result = road_batch.run_batch(
        manifest_path=manifest,
        images_dir=images,
        out_dir=tmp_path / "out",
        options=PipelineOptions(),
        use_osm=False,
        write_overlay=False,
    )

    assert [record["seq"] for record in result["records"]] == [1, 2]
    assert result["records"][1] == {"seq": 2, "error": "画像を読めない"}
