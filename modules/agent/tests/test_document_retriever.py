# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import base64
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agent.document_retriever import DocumentRetriever


class ImageStorageBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.environment = patch.dict(
            os.environ,
            {
                "COLPALI_INFERENCE_ENDPOINT": "http://inference.invalid",
                "DATA_STORAGE_ACCOUNT_NAME": "examplestorage",
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.credential = Mock()
        self.blob_client = Mock()
        self.blob_client.get_blob_client.return_value.download_blob = AsyncMock(
            return_value=Mock(readall=AsyncMock(return_value=b"page-image"))
        )
        self.factory = patch(
            "agent.document_retriever.BlobServiceClient", return_value=self.blob_client
        )
        self.storage = self.factory.start()
        self.addCleanup(self.factory.stop)
        with (
            patch(
                "agent.document_retriever.DefaultAzureCredential",
                return_value=self.credential,
            ),
            patch("agent.document_retriever.AsyncQdrantClient"),
        ):
            self.retriever = DocumentRetriever()

    async def test_only_configured_origin_is_used_including_after_client_caching(self):
        rejected = (
            "http://examplestorage.blob.core.windows.net/pages/page.png",
            "https://otherstorage.blob.core.windows.net/pages/page.png",
            "https://examplestorage.blob.core.windows.net.attacker.invalid/pages/page.png",
            "https://examplestorage.blob.core.windows.net@attacker.invalid/pages/page.png",
            "https://user@examplestorage.blob.core.windows.net/pages/page.png",
            "https://examplestorage.blob.core.windows.net:8443/pages/page.png",
            "https://127.0.0.1/pages/page.png",
            "https://169.254.169.254/metadata/instance",
            "https://examplestorage.blob.core.windows.net/pages/page.png?sig=untrusted",
            "https://examplestorage.blob.core.windows.net/pages/page.png#fragment",
            "https://examplestorage.blob.core.windows.net//page.png",
            "https://examplestorage.blob.core.windows.net/pages/",
        )
        for initialized in (False, True):
            if initialized:
                result = await self.retriever._fetch_image_from_url(
                    "https://examplestorage.blob.core.windows.net/pages/folder/a%20b%23c.png"
                )
                self.assertEqual(result, base64.b64encode(b"page-image").decode())
                self.storage.assert_called_once_with(
                    account_url="https://examplestorage.blob.core.windows.net",
                    credential=self.credential,
                )
                self.blob_client.get_blob_client.assert_called_once_with(
                    container="pages", blob="folder/a b#c.png"
                )
                self.blob_client.reset_mock()
            for url in rejected:
                with self.subTest(initialized=initialized, url=url):
                    self.assertIsNone(await self.retriever._fetch_image_from_url(url))
            self.blob_client.get_blob_client.assert_not_called()
            if not initialized:
                self.storage.assert_not_called()
            self.credential.get_token.assert_not_called()

    def test_missing_storage_account_fails_before_client_initialization(self):
        with (
            patch.dict(os.environ, {"DATA_STORAGE_ACCOUNT_NAME": ""}),
            patch("agent.document_retriever.DefaultAzureCredential") as credential,
            patch("agent.document_retriever.AsyncQdrantClient") as qdrant,
        ):
            with self.assertRaisesRegex(ValueError, "DATA_STORAGE_ACCOUNT_NAME"):
                DocumentRetriever()
        credential.assert_not_called()
        qdrant.assert_not_called()
