import os
import re
from io import BytesIO
from unittest.mock import AsyncMock

import azure.storage.blob.aio
import azure.storage.filedatalake.aio
import pytest
from azure.core.exceptions import ResourceNotFoundError
from azure.core.pipeline.transport import (
    AioHttpTransportResponse,
    AsyncHttpTransport,
    HttpRequest,
)
from azure.search.documents.aio import SearchClient
from azure.storage.blob.aio import BlobServiceClient
from azure.storage.filedatalake.aio import DataLakeDirectoryClient, DataLakeFileClient
from quart.datastructures import FileStorage

import app
from prepdocslib.embeddings import OpenAIEmbeddings

from .mocks import (
    MockAiohttpClientResponse,
    MockAiohttpClientResponse404,
    MockAsyncPageIterator,
    MockAzureCredential,
    MockBlob,
)

USER_STORAGE_URL = "https://test-userstorage-account.dfs.core.windows.net/test-userstorage-container/OID_X"


def mock_search_documents(monkeypatch, auth_client, documents):
    monkeypatch.setattr(
        auth_client.config[app.CONFIG_SEARCH_CLIENT],
        "search",
        AsyncMock(side_effect=lambda *args, **kwargs: MockAsyncPageIterator(list(documents))),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "requested_path, indexed_name, downloaded_name",
    [
        ("report.pdf", "report.pdf", "report.pdf"),
        ("report.pdf%23draft", "report.pdf", None),
        ("report.pdf%2523draft", "report.pdf", None),
        ("report.pdf%23draft", "report.pdf#draft", "report.pdf#draft"),
        ("report.pdf%23page=2", "report.pdf", "report.pdf"),
        ("report.pdf%23draft%23page=2", "report.pdf", None),
        ("report.pdf%23draft%23page=2", "report.pdf#draft", "report.pdf#draft"),
        ("report.pdf%23page=1%23page=2", "report.pdf", None),
        ("report.pdf%23page=1%23page=2", "report.pdf#page=1", "report.pdf#page=1"),
    ],
)
async def test_content_file_hash_in_filename(auth_client, monkeypatch, requested_path, indexed_name, downloaded_name):
    indexed_filter_name = indexed_name.replace("'", "''")
    indexed_filter = f"(sourcefile eq '{indexed_filter_name}') or (sourcepage eq '{indexed_filter_name}')"

    async def search(*args, **kwargs):
        documents = [{"sourcefile": indexed_name}] if kwargs["filter"] == indexed_filter else []
        return MockAsyncPageIterator(documents)

    search_mock = AsyncMock(side_effect=search)
    monkeypatch.setattr(auth_client.config[app.CONFIG_SEARCH_CLIENT], "search", search_mock)
    download = AsyncMock(return_value=(b"test content", {"content_settings": {"content_type": "application/pdf"}}))
    user_download = AsyncMock()
    monkeypatch.setattr(auth_client.config[app.CONFIG_GLOBAL_BLOB_MANAGER], "download_blob", download)
    monkeypatch.setattr(auth_client.config[app.CONFIG_USER_BLOB_MANAGER], "download_blob", user_download)

    response = await auth_client.get(f"/content/{requested_path}", headers={"Authorization": "Bearer test"})

    search_mock.assert_awaited_once()
    assert search_mock.call_args.kwargs["query_source_authorization"] == "MockToken"
    if downloaded_name is None:
        assert response.status_code == 403
        download.assert_not_awaited()
    else:
        assert response.status_code == 200
        assert await response.get_data() == b"test content"
        download.assert_awaited_once_with(downloaded_name)
    user_download.assert_not_awaited()


@pytest.mark.asyncio
async def test_content_file(monkeypatch, mock_env, mock_acs_search, mock_blob_container_client_exists):

    class MockTransport(AsyncHttpTransport):
        async def send(self, request: HttpRequest, **kwargs) -> AioHttpTransportResponse:
            if request.url.endswith("notfound.pdf") or request.url.endswith("userdoc.pdf"):
                raise ResourceNotFoundError(MockAiohttpClientResponse404(request.url, b""))
            else:
                return AioHttpTransportResponse(
                    request,
                    MockAiohttpClientResponse(
                        request.url,
                        b"test content",
                        {
                            "Content-Type": "application/octet-stream",
                            "Content-Range": "bytes 0-27/28",
                            "Content-Length": "28",
                        },
                    ),
                )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def open(self):
            pass

        async def close(self):
            pass

    mock_blob_service_client = BlobServiceClient(
        f"https://{os.environ['AZURE_STORAGE_ACCOUNT']}.blob.core.windows.net",
        credential=MockAzureCredential(),
        transport=MockTransport(),
        retry_total=0,  # Necessary to avoid unnecessary network requests during tests
    )

    quart_app = app.create_app()
    async with quart_app.test_app() as test_app:
        test_app.app.config[app.CONFIG_GLOBAL_BLOB_MANAGER].blob_service_client = mock_blob_service_client

        client = test_app.test_client()
        response = await client.get("/content/notfound.pdf")
        assert response.status_code == 404

        response = await client.get("/content/role_library.pdf")
        assert response.status_code == 200
        assert response.headers["Content-Type"] == "application/pdf"
        assert await response.get_data() == b"test content"

        response = await client.get("/content/role_library.pdf%23page=10")
        assert response.status_code == 200
        assert response.headers["Content-Type"] == "application/pdf"
        assert await response.get_data() == b"test content"


@pytest.mark.asyncio
async def test_content_file_useruploaded_found(monkeypatch, auth_client):
    mock_search_documents(
        monkeypatch, auth_client, [{"sourcefile": "userdoc.pdf", "storageUrl": f"{USER_STORAGE_URL}/userdoc.pdf"}]
    )
    global_download = AsyncMock()
    monkeypatch.setattr(auth_client.config[app.CONFIG_GLOBAL_BLOB_MANAGER], "download_blob", global_download)

    # Track downloaded files
    downloaded_files = []

    # Mock directory client for _ensure_directory method
    class MockDirectoryClient:
        async def get_directory_properties(self):
            # Return dummy properties to indicate directory exists
            return {"name": "test-directory"}

        async def get_access_control(self):
            # Return a dictionary with the owner matching the auth_client's user_oid
            return {"owner": "OID_X"}  # This should match the user_oid in auth_client

        def get_file_client(self, filename):
            # Return a file client for the given filename
            return MockFileClient(filename)

    class MockFileClient:
        def __init__(self, path_name):
            self.path_name = path_name

        async def download_file(self):
            downloaded_files.append(self.path_name)
            return MockBlob()

    # Mock get_directory_client to return our MockDirectoryClient
    monkeypatch.setattr(
        azure.storage.filedatalake.aio.FileSystemClient,
        "get_directory_client",
        lambda *args, **kwargs: MockDirectoryClient(),
    )

    response = await auth_client.get("/content/userdoc.pdf", headers={"Authorization": "Bearer test"})
    assert response.status_code == 200
    assert len(downloaded_files) == 1
    global_download.assert_not_awaited()


@pytest.mark.asyncio
async def test_content_file_useruploaded_notfound(monkeypatch, auth_client):
    mock_search_documents(
        monkeypatch, auth_client, [{"sourcefile": "userdoc.pdf", "storageUrl": f"{USER_STORAGE_URL}/userdoc.pdf"}]
    )

    # Mock directory client for _ensure_directory method
    class MockDirectoryClient:
        async def get_directory_properties(self):
            # Return dummy properties to indicate directory exists
            return {"name": "test-directory"}

        async def get_access_control(self):
            # Return a dictionary with the owner matching the auth_client's user_oid
            return {"owner": "OID_X"}  # This should match the user_oid in auth_client

        def get_file_client(self, filename):
            # Return a file client for the given filename
            return MockFileClient(filename)

    class MockFileClient:
        def __init__(self, path_name):
            self.path_name = path_name

        async def download_file(self):
            # Simulate file not found error
            raise ResourceNotFoundError(MockAiohttpClientResponse404(self.path_name, b""))

    # Mock get_directory_client to return our MockDirectoryClient
    monkeypatch.setattr(
        azure.storage.filedatalake.aio.FileSystemClient,
        "get_directory_client",
        lambda *args, **kwargs: MockDirectoryClient(),
    )

    response = await auth_client.get("/content/userdoc.pdf", headers={"Authorization": "Bearer test"})
    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("global_document_visible", [False, True])
async def test_content_file_user_upload_with_global_document_name(auth_client, monkeypatch, global_document_visible):
    filename = "Quarterly_Report.txt"
    index = [
        {
            "id": "global-document",
            "sourcepage": filename,
            "sourcefile": filename,
            "oids": ["OID_X" if global_document_visible else "OID_Y"],
            "storageUrl": f"https://test-storage-account.blob.core.windows.net/test-storage-container/{filename}",
        }
    ]

    async def mock_search(self, *args, **kwargs):
        assert kwargs["query_source_authorization"] == "MockToken"
        excluded_storage_url = re.search(r" and storageUrl ne '(.*)'$", kwargs["filter"])
        # Return the most recently indexed documents first, so the uploaded file is the first match
        documents = [
            document
            for document in reversed(index)
            if "OID_X" in document["oids"]
            and f"(sourcefile eq '{document['sourcefile']}')" in kwargs["filter"]
            and (excluded_storage_url is None or document["storageUrl"] != excluded_storage_url.group(1))
        ]
        return MockAsyncPageIterator(documents[: kwargs["top"]])

    async def mock_upload_documents(self, documents):
        index.extend(documents)

    async def mock_create_embeddings(self, texts):
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(SearchClient, "search", mock_search)
    monkeypatch.setattr(SearchClient, "upload_documents", mock_upload_documents)
    monkeypatch.setattr(OpenAIEmbeddings, "create_embeddings", mock_create_embeddings)
    monkeypatch.setattr(DataLakeDirectoryClient, "get_directory_properties", AsyncMock(return_value={}))
    monkeypatch.setattr(DataLakeDirectoryClient, "get_access_control", AsyncMock(return_value={"owner": "OID_X"}))
    monkeypatch.setattr(DataLakeFileClient, "upload_data", AsyncMock())
    content_settings = {"content_settings": {"content_type": "text/plain"}}
    global_download = AsyncMock(return_value=(b"global content", content_settings))
    user_download = AsyncMock(return_value=(b"uploaded content", content_settings))
    monkeypatch.setattr(auth_client.config[app.CONFIG_GLOBAL_BLOB_MANAGER], "download_blob", global_download)
    monkeypatch.setattr(auth_client.config[app.CONFIG_USER_BLOB_MANAGER], "download_blob", user_download)

    response = await auth_client.get(f"/content/{filename}", headers={"Authorization": "Bearer test"})
    if global_document_visible:
        assert response.status_code == 200
        assert await response.get_data() == b"global content"
    else:
        assert response.status_code == 403
        global_download.assert_not_awaited()

    response = await auth_client.post(
        "/upload",
        headers={"Authorization": "Bearer test"},
        files={"file": FileStorage(BytesIO(b"uploaded content"), filename=filename)},
    )
    assert response.status_code == 200
    assert index[-1]["sourcefile"] == filename
    assert index[-1]["oids"] == ["OID_X"]
    assert index[-1]["storageUrl"] == f"{USER_STORAGE_URL}/{filename}"

    response = await auth_client.get(f"/content/{filename}", headers={"Authorization": "Bearer test"})
    assert response.status_code == 200
    if global_document_visible:
        assert await response.get_data() == b"global content"
        assert global_download.await_count == 2
        user_download.assert_not_awaited()
    else:
        assert await response.get_data() == b"uploaded content"
        global_download.assert_not_awaited()
        user_download.assert_awaited_once_with(filename, user_oid="OID_X")
