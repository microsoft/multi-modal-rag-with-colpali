# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
# ColPali related code taken from: https://github.com/microsoft/dstoolkit-multi-modal-rag-with-colpali
"""
ColVision Model Inference Module (vLLM-backed).

Targets ColQwen3 (TomoroAI/tomoro-ai-colqwen3-embed-4b-awq) via vLLM as a GPU
sidecar.

The shim is CPU-only — it owns the HF processor for tokenization +
patch-grid computation, proxies image/text batches to vLLM over loopback
HTTP using tmpfs-shared file paths for images, and runs hierarchical /
mean-row / mean-column pooling as pure post-processing on the per-token
embeddings vLLM returns.
"""

import asyncio
import base64
import logging
import os
from io import BytesIO
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple, cast

import torch
from colpali_engine.compression.token_pooling import HierarchicalTokenPooler
from colpali_engine.models import ColQwen3Processor
from PIL import Image

from .download_model import _get_target_dir, _needs_download, get_model_revision
from .models import EmbedRequest, EmbedResponse, PoolingType
from .setup_logging import trace_operation
from .vllm_client import VLLMEmbeddingClient, get_client

logger = logging.getLogger(__name__)


class ColPaliInference:
    """
    ColVision model inference handler for embedding generation.

    Loads the packaged ColQwen3 processor (CPU) for tokenization + patch grid
    computation, and the colpali_engine HierarchicalTokenPooler. Forward
    passes are delegated to the vLLM sidecar via VLLMEmbeddingClient.
    """

    def __init__(
        self,
        model_id: Optional[str] = None,
        vllm_client: Optional[VLLMEmbeddingClient] = None,
    ):
        self.processor: Optional[Any] = None
        self._tokenizer_lock = Lock()
        self.hierarchical_pooler: Optional[HierarchicalTokenPooler] = None
        self.is_initialized = False

        self.model_id = model_id or os.getenv(
            "MODEL_ID", "TomoroAI/tomoro-ai-colqwen3-embed-4b-awq"
        )
        self.vllm_client = vllm_client or get_client()

        logger.info("ColPaliInference configured for model: %s", self.model_id)

    def _get_cached_model_path(self) -> str:
        """Resolve the local processor path on the shared PVC."""
        model_directory_path = os.getenv("MODEL_DIRECTORY_PATH")
        if not model_directory_path:
            raise RuntimeError(
                "MODEL_DIRECTORY_PATH is required — the shim loads the processor "
                "from the shared PVC populated by the init container."
            )
        model_path = _get_target_dir(model_directory_path, self.model_id)
        if not os.path.isdir(model_path):
            raise FileNotFoundError(
                f"Processor not found at {model_path}. "
                "Ensure the init container has downloaded the model snapshot."
            )
        if _needs_download(model_path, self.model_id, get_model_revision()):
            raise RuntimeError(
                "Processor snapshot does not match MODEL_ID and MODEL_REVISION. "
                "Run the model downloader before loading processor data."
            )
        logger.info("Using PVC processor path: %s", model_path)
        return model_path

    def initialize(self) -> None:
        """Initialize the processor and pooler. Does not block on vLLM readiness."""
        if self.is_initialized:
            logger.debug("Inference handler already initialized")
            return

        logger.info("Initializing ColQwen3 processor (CPU-only)")
        cached_path = self._get_cached_model_path()

        logger.info("Loading packaged ColQwen3Processor with local checkpoint data")
        self.processor = ColQwen3Processor.from_pretrained(
            cached_path,
            local_files_only=True,
            trust_remote_code=False,
        )
        self._configure_image_cap()

        self.hierarchical_pooler = HierarchicalTokenPooler()
        self.is_initialized = True
        logger.info("ColQwen3 processor initialization complete")

    def _configure_image_cap(self) -> None:
        """Match the vLLM max_pixels override, not the checkpoint's smaller cap."""
        maximum = int(os.getenv("COLPALI_MAX_IMAGE_PIXELS", "4194304"))
        if maximum <= 0:
            raise ValueError("COLPALI_MAX_IMAGE_PIXELS must be a positive integer")
        image_processor = self.processor.image_processor
        image_processor.max_pixels = maximum
        image_processor.size["longest_edge"] = maximum
        logger.info("Configured shim image pixel cap: %s", maximum)

    def base64_to_image(self, base64_string: str) -> Image.Image:
        """Convert a base64 string (optionally data-URI-prefixed) to a PIL Image."""
        try:
            if base64_string.startswith("data:image"):
                base64_string = base64_string.split(",", 1)[1]
            image_data = base64.b64decode(base64_string)
            image = Image.open(BytesIO(image_data))
            if image.mode != "RGB":
                image = image.convert("RGB")
            return image
        except Exception as e:
            logger.error("Failed to decode base64 image: %s", e)
            raise ValueError(f"Invalid base64 image data: {e}")

    def _apply_hierarchical_pooling(
        self,
        embeddings: torch.Tensor,
        pooling_config: Optional[Dict[str, Any]] = None,
    ) -> torch.Tensor:
        """Apply hierarchical token pooling via colpali_engine's helper."""
        if self.hierarchical_pooler is None:
            raise RuntimeError("Hierarchical pooler not initialized")

        effective_config = pooling_config or {"pool_factor": 3}
        pool_factor = effective_config.get("pool_factor", 3)

        pooled_result = self.hierarchical_pooler.pool_embeddings(
            embeddings,
            pool_factor=pool_factor,
            padding=True,
            padding_side="right",
        )

        if torch.is_tensor(pooled_result):
            return pooled_result
        if hasattr(pooled_result, "embeddings") and torch.is_tensor(
            cast(Any, pooled_result).embeddings
        ):
            return cast(Any, pooled_result).embeddings
        if isinstance(pooled_result, (list, tuple)) and pooled_result:
            return torch.stack(list(pooled_result))
        raise TypeError(f"Unexpected type from pool_embeddings: {type(pooled_result)}")

    @staticmethod
    def mean_pool_rows_and_columns(
        image_embedding: torch.Tensor,
        image_tokens_mask: torch.Tensor,
        x_patches: int,
        y_patches: int,
    ) -> Tuple[torch.Tensor, torch.Tensor]:
        """Mean-pool image tokens per grid row and per grid column.

        Qwen2-VL-style processors emit merged image tokens row-major:
        ``y_patches`` rows (height) of ``x_patches`` tokens (width).
        Average visual tokens spatially, retaining contextual prefix/suffix
        vectors separately. Spatial pooling is an application extension.
        """
        image_tokens = image_embedding[image_tokens_mask].view(
            y_patches, x_patches, image_embedding.shape[-1]
        )
        pooled_by_rows = torch.mean(image_tokens, dim=1)
        pooled_by_columns = torch.mean(image_tokens, dim=0)

        image_token_idxs = torch.nonzero(image_tokens_mask, as_tuple=False)
        first_image_token_idx = int(image_token_idxs[0].item())
        last_image_token_idx = int(image_token_idxs[-1].item())

        prefix_tokens = image_embedding[:first_image_token_idx]
        postfix_tokens = image_embedding[last_image_token_idx + 1 :]

        return (
            torch.cat((prefix_tokens, pooled_by_rows, postfix_tokens), dim=0),
            torch.cat((prefix_tokens, pooled_by_columns, postfix_tokens), dim=0),
        )

    def _get_patches(self, image_size: Tuple[int, int]) -> Tuple[int, int]:
        """Get (x_patches, y_patches) for one image via the HF processor (CPU)."""
        if self.processor is None:
            raise RuntimeError("Processor must be initialized before computing patches")

        merge_size = self.processor.image_processor.merge_size
        return self.processor.get_n_patches(
            image_size,
            spatial_merge_size=merge_size,
        )

    def _get_image_token_id(self) -> int:
        """Get the image token ID used to identify image tokens in input_ids."""
        if self.processor is None:
            raise RuntimeError("Processor must be initialized")
        return self.processor.image_token_id

    def _tokenize_texts(self, texts: List[str]) -> Dict[str, torch.Tensor]:
        # Lock in the worker: cancelling its await does not stop tokenization.
        with self._tokenizer_lock:
            if self.processor is None:
                raise RuntimeError("Processor must be initialized")
            return self.processor.process_queries([text.strip() for text in texts])

    def _tokenize_image_prompt(self, image_token_count: int) -> List[int]:
        with self._tokenizer_lock:
            if self.processor is None:
                raise RuntimeError("Processor must be initialized")
            prompt = self.processor.visual_prompt_prefix.replace(
                self.processor.image_token,
                self.processor.image_token * image_token_count,
            )
            return self.processor.tokenizer.encode(prompt, add_special_tokens=False)

    @trace_operation("generate_embeddings")
    async def generate_embeddings(self, request: EmbedRequest) -> EmbedResponse:
        """Main async inference entrypoint called by the FastAPI handler."""
        if not self.is_initialized or self.processor is None:
            raise RuntimeError(
                "Inference handler not initialized. Call initialize() first."
            )

        logger.debug("Processing inference request")

        if request.images:
            return await self._process_images_from_request(request)
        if request.texts:
            return await self._process_texts_from_request(request)
        raise ValueError("Request must contain either 'images' or 'texts' field")

    async def _process_images_from_request(
        self, request: EmbedRequest
    ) -> EmbedResponse:
        """Image embedding path: shim tokenizes + vLLM embeds + shim pools."""
        if request.images is None:
            raise ValueError("Request must contain 'images' field with image content")

        # Decode base64 → PIL.
        images: List[Image.Image] = []
        try:
            for i, image_data in enumerate(request.images):
                try:
                    images.append(self.base64_to_image(image_data))
                except Exception as e:
                    logger.error("Failed to process image at index %s: %s", i, e)
                    raise ValueError(
                        f"Failed to process image at index {i}: {e}"
                    ) from e
            return await self._process_images(request, images)
        finally:
            for image in images:
                image.close()

    async def _process_images(
        self, request: EmbedRequest, images: List[Image.Image]
    ) -> EmbedResponse:
        logger.debug("Processing %d images", len(images))

        pooling_types = set(request.pooling_type)
        # Check the actual vLLM prompt against the installed retrieval processor,
        # not just its length: generic chat templates have different suffixes.
        tokenize_results = await asyncio.gather(
            *(self.vllm_client.tokenize_chat_image(image) for image in images)
        )
        per_image_input_ids = [
            torch.tensor(ids, dtype=torch.long) for ids in tokenize_results
        ]

        # Call vLLM for embeddings (one variable-length tensor per image).
        embeddings_per_image = await self.vllm_client.embed_images(
            images, priority=request.priority
        )

        if len(embeddings_per_image) != len(images):
            raise RuntimeError(
                f"vLLM returned {len(embeddings_per_image)} embeddings for "
                f"{len(images)} images"
            )

        image_token_id = self._get_image_token_id()
        patch_grids: List[Tuple[int, int]] = []
        if self.processor is None:
            raise RuntimeError("Processor must be initialized")
        for embedding, input_ids, image in zip(
            embeddings_per_image, per_image_input_ids, images
        ):
            x_patches, y_patches = self._get_patches(image.size)
            mask = input_ids == image_token_id
            actual = int(mask.sum().item())
            expected = x_patches * y_patches
            if actual == 0 or actual != expected:
                raise RuntimeError(
                    f"Image-token count mismatch: tokenizer reported "
                    f"{actual} image tokens but patch grid expects "
                    f"{x_patches}x{y_patches}={expected}."
                )
            if embedding.shape[0] != input_ids.shape[0]:
                raise RuntimeError(
                    f"Embedding/input_ids length mismatch: "
                    f"{embedding.shape[0]} vs {input_ids.shape[0]}. "
                    "vLLM and shim tokenization are out of sync."
                )
            reference_ids = await asyncio.to_thread(
                self._tokenize_image_prompt, expected
            )
            if input_ids.tolist() != reference_ids:
                raise RuntimeError(
                    "Image prompt mismatch: vLLM tokenization differs from "
                    "the installed model processor's retrieval prompt."
                )
            patch_grids.append((x_patches, y_patches))

        response: Dict[str, Any] = {}

        for pooling_type in pooling_types:
            if pooling_type == PoolingType.MEAN_POOLING:
                logger.debug("Applying mean pooling...")
                pooled_rows_batch: List[List[List[float]]] = []
                pooled_cols_batch: List[List[List[float]]] = []

                for image_embedding, input_ids, (x_patches, y_patches) in zip(
                    embeddings_per_image, per_image_input_ids, patch_grids
                ):
                    image_tokens_mask = input_ids == image_token_id

                    (
                        pooled_by_rows_full,
                        pooled_by_columns_full,
                    ) = self.mean_pool_rows_and_columns(
                        image_embedding, image_tokens_mask, x_patches, y_patches
                    )

                    pooled_rows_batch.append(
                        pooled_by_rows_full.float().numpy().tolist()
                    )
                    pooled_cols_batch.append(
                        pooled_by_columns_full.float().numpy().tolist()
                    )

                response["mean_row_pooled_embeddings"] = pooled_rows_batch
                response["mean_column_pooled_embeddings"] = pooled_cols_batch
                logger.debug("Mean pooling completed")

            elif pooling_type == PoolingType.HIERARCHICAL_POOLING:
                logger.debug("Applying hierarchical pooling...")
                # Apply per-image (sequence lengths vary).
                pooled_per_image = [
                    self._apply_hierarchical_pooling(
                        emb.unsqueeze(0), request.pooling_config
                    )
                    for emb in embeddings_per_image
                ]
                response["hierarchical_pooled_embeddings"] = [
                    pooled.squeeze(0).float().numpy().tolist()
                    for pooled in pooled_per_image
                ]
                logger.debug("Hierarchical pooling completed")

            elif pooling_type == PoolingType.NONE:
                logger.debug("Adding original (un-pooled) embeddings...")
                response["embeddings"] = [
                    emb.float().numpy().tolist() for emb in embeddings_per_image
                ]
                logger.debug("Original embeddings added")

        logger.info("Generated embeddings for %s images", len(request.images))
        return EmbedResponse(**response)

    async def _process_texts_from_request(self, request: EmbedRequest) -> EmbedResponse:
        """Use reference query augmentation, removing only masked batch padding."""
        if request.texts is None:
            raise ValueError("Request must contain 'texts' field with text content")

        logger.debug("Processing %d text queries", len(request.texts))
        batch = await asyncio.to_thread(self._tokenize_texts, list(request.texts))
        input_ids = batch["input_ids"]
        attention_mask = batch["attention_mask"]
        if (
            input_ids.ndim != 2
            or input_ids.shape != attention_mask.shape
            or input_ids.shape[0] != len(request.texts)
            or not torch.all((attention_mask == 0) | (attention_mask == 1))
        ):
            raise RuntimeError("Query input_ids/attention_mask shape or value mismatch")
        token_ids = [
            ids[mask.bool()].tolist() for ids, mask in zip(input_ids, attention_mask)
        ]
        if any(not ids for ids in token_ids):
            raise RuntimeError("Query tokenization produced an empty active sequence")
        embeddings_per_text = await self.vllm_client.embed_token_ids(
            token_ids, priority=request.priority
        )
        if len(embeddings_per_text) != len(token_ids):
            raise RuntimeError("Query embedding batch count mismatch")
        for embedding, ids in zip(embeddings_per_text, token_ids):
            if embedding.shape[0] != len(ids):
                raise RuntimeError(
                    f"Query embedding/token count mismatch: "
                    f"{embedding.shape[0]} vs {len(ids)}"
                )

        final_embeddings = [emb.float().numpy().tolist() for emb in embeddings_per_text]
        logger.info("Generated embeddings for %s text queries", len(request.texts))
        return EmbedResponse(embeddings=final_embeddings)


# Global instance (one per uvicorn worker process)
_inference_instance: Optional[ColPaliInference] = None


def get_inference_instance() -> ColPaliInference:
    """Get or create the per-process inference instance."""
    global _inference_instance
    if _inference_instance is None:
        _inference_instance = ColPaliInference()
    return _inference_instance
