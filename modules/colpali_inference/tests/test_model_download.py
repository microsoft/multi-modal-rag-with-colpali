# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from colpali_inference.download_model import (
    MARKER_FILENAME,
    download_model_from_hf,
)

REVISION = "309474f5f30f6d8631457680ec640557fe8ad573"


class ModelDownloadTests(unittest.TestCase):
    def test_quantized_rollout_preserves_metadata_and_original_cache(self):
        original_id = "TomoroAI/tomoro-colqwen3-embed-4b"
        quantized_id = "TomoroAI/tomoro-ai-colqwen3-embed-4b-awq"
        # Published checkpoint metadata: the name is not the packing format.
        quantization = {
            "quant_method": "auto-round",
            "packing_format": "auto_round:auto_gptq",
            "bits": 4,
            "group_size": 128,
            "sym": True,
            "block_name_to_quantize": "vlm.model.language_model.layers",
        }
        config = {
            "architectures": ["ColQwen3"],
            "embed_dim": 320,
            "text_config": {"tie_word_embeddings": True},
            "quantization_config": quantization,
        }

        def download_snapshot(
            *, repo_id, revision, repo_type, local_dir, ignore_patterns
        ):
            self.assertEqual(repo_id, quantized_id)
            self.assertEqual(revision, REVISION)
            self.assertEqual(repo_type, "model")
            self.assertEqual(ignore_patterns, ["*.py"])
            target = Path(local_dir)
            (target / "config.json").write_text(json.dumps(config), encoding="utf-8")
            (target / "quantization_config.json").write_text(
                json.dumps(quantization), encoding="utf-8"
            )
            (target / "model.safetensors").write_bytes(b"quantized snapshot fixture")

        with tempfile.TemporaryDirectory() as root:
            original = Path(root) / original_id.split("/")[-1]
            original.mkdir()
            (original / MARKER_FILENAME).write_text(original_id, encoding="utf-8")
            (original / "model.safetensors").write_bytes(b"original snapshot fixture")
            with (
                patch.dict(
                    os.environ,
                    {"MODEL_DIRECTORY_PATH": root, "MODEL_REVISION": REVISION},
                ),
                patch(
                    "colpali_inference.download_model.snapshot_download",
                    side_effect=download_snapshot,
                ) as download,
            ):
                os.environ.pop("MODEL_ID", None)
                target = Path(download_model_from_hf())
                self.assertEqual(target, Path(root) / quantized_id.split("/")[-1])
                self.assertEqual(
                    json.loads((target / MARKER_FILENAME).read_text(encoding="utf-8")),
                    {"model_id": quantized_id, "revision": REVISION},
                )
                self.assertEqual(
                    json.loads((target / "config.json").read_text(encoding="utf-8")),
                    {**config, "tie_word_embeddings": True},
                )
                self.assertEqual(
                    json.loads(
                        (target / "quantization_config.json").read_text(
                            encoding="utf-8"
                        )
                    ),
                    quantization,
                )
                self.assertEqual(Path(download_model_from_hf()), target)
                download.assert_called_once()
                self.assertEqual(
                    (target / "model.safetensors").read_bytes(),
                    b"quantized snapshot fixture",
                )
                self.assertEqual(
                    (original / "model.safetensors").read_bytes(),
                    b"original snapshot fixture",
                )
                self.assertEqual(
                    (original / MARKER_FILENAME).read_text(encoding="utf-8"),
                    original_id,
                )

    def test_revision_and_model_changes_replace_stale_snapshots(self):
        model_id = "owner/model"
        for marker in (
            model_id,
            json.dumps({"model_id": model_id, "revision": "0" * 40}),
            json.dumps({"model_id": "other/model", "revision": REVISION}),
        ):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as root:
                target = Path(root) / "model"
                target.mkdir()
                (target / MARKER_FILENAME).write_text(marker, encoding="utf-8")
                (target / "stale.py").write_text("raise RuntimeError('stale code')")

                def snapshot(**kwargs):
                    self.assertFalse((target / "stale.py").exists())
                    (target / "config.json").write_text("{}", encoding="utf-8")

                with (
                    patch.dict(
                        os.environ,
                        {
                            "MODEL_DIRECTORY_PATH": root,
                            "MODEL_ID": model_id,
                            "MODEL_REVISION": REVISION,
                        },
                    ),
                    patch(
                        "colpali_inference.download_model.snapshot_download",
                        side_effect=snapshot,
                    ) as download,
                ):
                    download_model_from_hf()
                    download_model_from_hf()
                download.assert_called_once()

    def test_mutable_or_missing_revision_fails_before_download_or_cache_removal(self):
        for revision in ("", "main", "v1.0", "abc123"):
            with self.subTest(revision=revision), tempfile.TemporaryDirectory() as root:
                target = Path(root) / "model"
                target.mkdir()
                original = target / "original.py"
                original.write_text("original", encoding="utf-8")
                with (
                    patch.dict(
                        os.environ,
                        {
                            "MODEL_DIRECTORY_PATH": root,
                            "MODEL_ID": "owner/model",
                            "MODEL_REVISION": revision,
                        },
                    ),
                    patch(
                        "colpali_inference.download_model.snapshot_download"
                    ) as download,
                ):
                    with self.assertRaisesRegex(ValueError, "MODEL_REVISION"):
                        download_model_from_hf()
                download.assert_not_called()
                self.assertEqual(original.read_text(encoding="utf-8"), "original")

    def test_failed_snapshot_preparation_never_publishes_completion_marker(self):
        with tempfile.TemporaryDirectory() as root:
            with (
                patch.dict(
                    os.environ,
                    {
                        "MODEL_DIRECTORY_PATH": root,
                        "MODEL_ID": "owner/model",
                        "MODEL_REVISION": REVISION,
                    },
                ),
                patch("colpali_inference.download_model.snapshot_download"),
            ):
                with self.assertRaises(FileNotFoundError):
                    download_model_from_hf()
            self.assertFalse((Path(root) / "model" / MARKER_FILENAME).exists())


if __name__ == "__main__":
    unittest.main()
