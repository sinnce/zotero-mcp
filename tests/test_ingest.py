from unittest.mock import MagicMock

from pyzotero.errors import RequestEntityTooLargeError, ResourceNotFoundError

from zotero_mcp.acquisition.ingest import ingest_paper

DOI = "10.1234/paper"
BYTES = b"%PDF-synthetic"


def test_doi_duplicate_is_found_outside_quick_search():
    zot = MagicMock()
    zot.request.headers = {}
    zot.items.return_value = []  # Zotero quick search can miss a DOI field.
    unrelated = [{"data": {"key": f"ITEM{i}", "DOI": DOI + "-other"}} for i in range(100)]
    match = {"data": {"key": "EXISTING", "DOI": DOI.upper()}}
    zot.top.side_effect = [unrelated, [match]]
    zot.create_items.return_value = {"successful": {"0": {"key": "NEW_ITEM"}}}

    result = ingest_paper(zot, zot, title="Paper", doi=DOI)

    assert result.item_key == "EXISTING"
    zot.create_items.assert_not_called()


def test_failed_pagination_never_authorizes_creation():
    zot = MagicMock()
    zot.request.headers = {}
    zot.top.side_effect = [
        [{"data": {"key": f"ITEM{i}"}} for i in range(100)],
        TimeoutError(),
    ]

    result = ingest_paper(zot, zot, title="Paper", doi=DOI)

    assert result.code == "DUPLICATE_CHECK_FAILED"
    zot.create_items.assert_not_called()


def test_quota_after_child_creation_is_reported_and_retry_reuses_child(tmp_path):
    path = tmp_path / "paper.pdf"
    path.write_bytes(BYTES)
    zot = MagicMock()
    zot.request.headers = {}
    zot.top.return_value = [{"data": {"key": "EXISTING", "DOI": DOI}}]
    zot.children.return_value = []

    # Model the API committing the child row before file authorization.
    def create(items):
        row = items[0]
        assert row["version"] == 0
        assert row["filename"] == path.name
        zot.children.return_value = [{"data": row}]
        return {"successful": {"0": {"key": row["key"]}}}

    zot.create_items.side_effect = create
    zot.file.side_effect = [ResourceNotFoundError(), BYTES]
    zot.upload_attachments.side_effect = [
        RequestEntityTooLargeError(),
        {"success": [{"key": "unused"}]},
    ]

    first = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)
    assert first.attachment_key
    assert first.attachment_status == "failed"
    assert first.attachment_error.code == "ATTACHMENT_QUOTA_EXCEEDED"

    retry = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)
    assert retry.attachment_key == first.attachment_key
    assert retry.attachment_status == "stored"
    zot.create_items.assert_called_once()
    for call in zot.upload_attachments.call_args_list:
        assert call.args[0] == [{"key": first.attachment_key, "filename": "paper.pdf"}]
        assert call.kwargs == {"basedir": str(tmp_path)}


def test_timeout_after_create_and_register_reconciles_without_second_post(tmp_path):
    path = tmp_path / "paper.pdf"
    path.write_bytes(BYTES)
    zot = MagicMock()
    zot.request.headers = {}
    zot.top.return_value = []
    zot.children.return_value = []
    zot.item_template.return_value = {"itemType": "journalArticle"}
    items = {}

    def create(rows):
        row = rows[0]
        assert row["version"] == 0
        items[row["key"]] = {"data": row}
        raise TimeoutError()

    zot.create_items.side_effect = create
    zot.item.side_effect = items.__getitem__
    zot.upload_attachments.side_effect = TimeoutError()
    zot.file.return_value = BYTES

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert result.attachment_status == "stored"
    assert len(items) == zot.create_items.call_count == 2
    assert items[result.attachment_key]["data"]["parentItem"] == result.item_key
    zot.upload_attachments.assert_called_once()


def test_same_name_attachment_with_other_bytes_is_preserved(tmp_path):
    path = tmp_path / "paper.pdf"
    path.write_bytes(BYTES)
    zot = MagicMock()
    zot.request.headers = {}
    zot.top.return_value = [{"data": {"key": "EXISTING", "DOI": DOI}}]
    zot.children.return_value = [
        {
            "data": {
                "key": "ATTACH01",
                "itemType": "attachment",
                "parentItem": "EXISTING",
                "linkMode": "imported_file",
                "filename": path.name,
            }
        }
    ]
    zot.file.return_value = b"%PDF-other"

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    # One PDF per parent: a different existing PDF is an explicit, non-retryable conflict.
    assert result.attachment_error.code == "ATTACHMENT_EXISTS_DIFFERENT_BYTES"
    assert result.attachment_error.recoverable is False
    assert result.attachment_key == "ATTACH01"
    zot.create_items.assert_not_called()
    zot.upload_attachments.assert_not_called()


def test_legacy_attachment_without_verifiable_bytes_is_preserved(tmp_path):
    path = tmp_path / "paper.pdf"
    path.write_bytes(BYTES)
    zot = MagicMock()
    zot.request.headers = {}
    zot.top.return_value = [{"data": {"key": "EXISTING", "DOI": DOI}}]
    zot.children.return_value = [
        {
            "data": {
                "key": "ATTACH01",
                "itemType": "attachment",
                "parentItem": "EXISTING",
                "linkMode": "imported_file",
                "filename": "old-download-name.pdf",
            }
        }
    ]
    zot.file.side_effect = ResourceNotFoundError()

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert result.attachment_key == "ATTACH01"
    assert result.attachment_error.code == "ATTACHMENT_CONFLICT"
    zot.create_items.assert_not_called()
    zot.upload_attachments.assert_not_called()


def test_group_api_wire_quota_then_readback(tmp_path):
    import json
    from importlib import import_module
    from urllib.parse import parse_qs

    from pyzotero.zotero import Zotero

    path = tmp_path / "paper.pdf"
    path.write_bytes(BYTES)
    zot = Zotero("123", "group", "fixture-key")
    http = import_module(type(zot.client).__module__.split(".")[0])
    records = []
    authorizations = []
    stored = False
    version = 1

    def reply(body):
        return http.Response(
            200,
            json=body,
            headers={
                "Total-Results": str(len(body)),
                "Last-Modified-Version": str(version),
            },
        )

    def send(request):
        nonlocal stored, version
        route = request.url.path
        method = request.method
        if route == "/groups/123/items/top" and method == "GET":
            assert "q" not in request.url.params
            assert request.url.params["start"] == "0"
            return reply([{"data": {"key": "EXISTING", "itemType": "journalArticle", "DOI": DOI}}])
        if route == "/groups/123/items/EXISTING/children" and method == "GET":
            return reply(records)
        if route == "/groups/123/items" and method == "POST":
            assert not records
            (draft,) = json.loads(request.content)
            assert draft["version"] == 0 and draft["filename"] == "paper.pdf"
            assert draft["parentItem"] == "EXISTING" and draft["linkMode"] == "imported_file"
            version += 1
            records.append({"key": draft["key"], "data": draft})
            return reply({"successful": {"0": records[0]}})
        if records and route == f"/groups/123/items/{records[0]['key']}/file":
            if method == "POST":
                assert request.headers["If-None-Match"] == "*"
                data = parse_qs(request.content.decode())
                assert data["filename"] == ["paper.pdf"]
                assert data["filesize"] == [str(len(BYTES))]
                authorizations.append(data)
                if len(authorizations) == 1:
                    return http.Response(413, text="Quota exceeded")
                stored = True  # Zotero reused bytes already present in the storage service.
                return reply({"exists": 1})
            if method == "GET":
                if not stored:
                    return http.Response(404, text="File not found")
                return http.Response(200, content=BYTES, headers={"Content-Type": "application/pdf"})
        raise AssertionError(f"Unexpected HTTP operation {method} {route}")

    zot.client.close()
    with http.Client(transport=http.MockTransport(send)) as client:
        zot.client = client
        first = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)
        assert first.item_key == "EXISTING"
        assert first.attachment_error.code == "ATTACHMENT_QUOTA_EXCEEDED"
        second = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert second.attachment_status == "stored"
    assert first.attachment_key == second.attachment_key == records[0]["key"]
    assert len(records) == 1
    assert len(authorizations) == 2


def test_title_only_keeps_server_assigned_parent_and_marks_partial_unretryable(tmp_path):
    zot = MagicMock()
    zot.item_template.return_value = {"itemType": "journalArticle"}
    zot.create_items.return_value = {"success": {"0": "PARENT01"}}

    result = ingest_paper(zot, zot, title="Paper", file_path=tmp_path / "missing.pdf")

    assert result.item_key == "PARENT01"
    assert result.attachment_error.code == "ATTACHMENT_FILE_UNAVAILABLE"
    assert not result.attachment_error.recoverable
    assert "key" not in zot.create_items.call_args.args[0][0]
    zot.top.assert_not_called()


def test_arxiv_versions_use_the_same_identifier_across_retries():
    zot = MagicMock()
    zot.request.headers = {}
    zot.top.return_value = []
    zot.item_template.return_value = {"itemType": "journalArticle"}

    def create(items):
        row = items[0]
        zot.top.return_value = [{"data": row}]
        return {"success": {"0": row["key"]}}

    zot.create_items.side_effect = create
    first = ingest_paper(zot, zot, title="Paper", arxiv_id="2401.12345v1")
    retry = ingest_paper(zot, zot, title="Paper", arxiv_id="2401.12345v2")

    assert first.item_key == retry.item_key
    zot.create_items.assert_called_once()


def test_short_header_page_with_remaining_items_refuses_to_write():
    zot = MagicMock()
    zot.request.headers = {"Total-Results": "7", "Last-Modified-Version": "4"}
    zot.top.return_value = []

    result = ingest_paper(zot, zot, title="Paper", doi=DOI)

    assert result.code == "DUPLICATE_CHECK_FAILED"
    zot.create_items.assert_not_called()
