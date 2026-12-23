# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""
Download model files from HuggingFace Hub into the per-replica PVC mount.

The init container runs ``python -m colpali_inference.app download``,
which calls :func:`download_model_from_hf`. The downloaded snapshot lives
at ``${MODEL_DIRECTORY_PATH}/<basename(MODEL_ID)>`` — the same path the
vLLM sidecar serves from and the shim processor loads from.

Required env vars:
    MODEL_DIRECTORY_PATH - PVC mount point (e.g. /mnt/models/offline)
    MODEL_ID             - HuggingFace model ID (e.g. TomoroAI/tomoro-ai-colqwen3-embed-4b-awq)
    MODEL_REVISION       - Immutable HuggingFace commit (40 hex characters)
"""

import json
import logging
import os
import re
import shutil

from huggingface_hub import snapshot_download
from huggingface_hub.utils import validate_repo_id

logger = logging.getLogger(__name__)

MARKER_FILENAME = ".download_complete"


def _patch_config_for_vllm(target_dir: str) -> None:
    """Ensure top-level ``tie_word_embeddings: true`` in ``config.json``.

    ColQwen3 ships ``tie_word_embeddings`` only inside the nested
    ``text_config``. Some vLLM versions do not propagate that to the top
    level when loading the multimodal model, so loading fails with::

        ValueError: Following weights were not initialized from checkpoint:
                    {'language_model.lm_head.weight'}

    Setting the top-level key tells vLLM to share ``lm_head`` weights with
    the input embeddings, matching the model's actual tied-weight design.
    Idempotent — safe to run on already-patched snapshots.
    """
    config_path = os.path.join(target_dir, "config.json")
    if not os.path.isfile(config_path):
        raise FileNotFoundError(f"config.json not found at {config_path}")

    try:
        with open(config_path, "r") as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        logger.error("Failed to read config.json for patching: %s", e)
        raise

    if cfg.get("tie_word_embeddings") is True:
        logger.info("config.json already has top-level tie_word_embeddings=true")
        return

    cfg["tie_word_embeddings"] = True
    tmp_path = config_path + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp_path, config_path)
    logger.info(
        "Patched %s with top-level tie_word_embeddings=true (vLLM lm_head fix)",
        config_path,
    )


def _model_name_from_id(model_id: str) -> str:
    """Extract the local directory name from a HuggingFace model ID.

    Example: ``TomoroAI/tomoro-ai-colqwen3-embed-4b-awq`` -> ``tomoro-ai-colqwen3-embed-4b-awq``.
    """
    return model_id.split("/")[-1]


def _get_target_dir(model_directory_path: str, model_id: str) -> str:
    """Compute the local target directory for a given model."""
    validate_repo_id(model_id)
    return os.path.join(model_directory_path, _model_name_from_id(model_id))


def get_model_revision() -> str:
    revision = os.environ.get("MODEL_REVISION", "")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("MODEL_REVISION must be a 40-character commit SHA")
    return revision


def _needs_download(target_dir: str, model_id: str, revision: str) -> bool:
    """Return True unless the completed snapshot matches the model and revision."""
    marker_path = os.path.join(target_dir, MARKER_FILENAME)
    if not os.path.isfile(marker_path):
        return True
    try:
        with open(marker_path, "r") as f:
            identity = json.load(f)
        return identity != {"model_id": model_id, "revision": revision}
    except OSError, ValueError:
        return True


def _write_marker(target_dir: str, model_id: str, revision: str) -> None:
    """Publish the identity only after download and config patching succeed."""
    marker_path = os.path.join(target_dir, MARKER_FILENAME)
    tmp_path = marker_path + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump({"model_id": model_id, "revision": revision}, f)
    os.replace(tmp_path, marker_path)


def download_model_from_hf() -> str:
    """Download model snapshot from HuggingFace Hub into the shared PVC.

    Returns the local target directory.

    Raises:
        EnvironmentError: If ``MODEL_DIRECTORY_PATH`` is not set.
    """
    model_directory_path = os.environ.get("MODEL_DIRECTORY_PATH")
    model_id = os.environ.get("MODEL_ID", "TomoroAI/tomoro-ai-colqwen3-embed-4b-awq")

    if not model_directory_path:
        raise EnvironmentError(
            "MODEL_DIRECTORY_PATH must be set (PVC mount point for model weights)"
        )

    revision = get_model_revision()
    target_dir = _get_target_dir(model_directory_path, model_id)

    logger.info("Model ID:      %s", model_id)
    logger.info("Revision:      %s", revision)
    logger.info("Target dir:    %s", target_dir)

    if not _needs_download(target_dir, model_id, revision):
        logger.info("Model already present at %s — skipping download", target_dir)
        # Always apply vLLM config patch — idempotent, and ensures existing
        # PVCs get the fix without forcing a re-download.
        _patch_config_for_vllm(target_dir)
        return target_dir

    if os.path.exists(target_dir):
        logger.info("Removing stale model directory: %s", target_dir)
        shutil.rmtree(target_dir)
    os.makedirs(target_dir, exist_ok=True)

    logger.info("Downloading %s from HuggingFace Hub...", model_id)
    snapshot_download(
        repo_id=model_id,
        revision=revision,
        repo_type="model",
        local_dir=target_dir,
        ignore_patterns=["*.py"],
    )
    logger.info("HuggingFace download complete")

    # Apply vLLM config patch before vLLM tries to load the snapshot.
    _patch_config_for_vllm(target_dir)

    _write_marker(target_dir, model_id, revision)
    logger.info("Marker written to %s", target_dir)

    return target_dir
