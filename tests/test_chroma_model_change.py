"""Preserve persisted embeddings when a client opens the wrong model."""

import chromadb
import pytest

from zotero_mcp.chroma_client import ChromaClient


class FixtureEmbedding(chromadb.EmbeddingFunction):
    def __init__(self, model_name):
        self.model_name = model_name

    @staticmethod
    def name():
        return "pkb-fixture"

    def get_config(self):
        return {"model_name": self.model_name}

    @staticmethod
    def build_from_config(config):
        return FixtureEmbedding(config["model_name"])

    def __call__(self, input):
        raise AssertionError("fixture must use explicit embeddings")


class OtherEmbedding(FixtureEmbedding):
    @staticmethod
    def name():
        return "pkb-other"


@pytest.mark.parametrize(
    "new_function",
    [FixtureEmbedding("next"), OtherEmbedding("other"), chromadb.utils.embedding_functions.DefaultEmbeddingFunction()],
)
def test_incompatible_open_preserves_index(tmp_path, monkeypatch, new_function):
    original = FixtureEmbedding("original")
    monkeypatch.setattr(ChromaClient, "_create_embedding_function", lambda self: original)
    first = ChromaClient(persist_directory=str(tmp_path))
    first.collection.add(ids=["kept"], embeddings=[[0.0, 1.0]], documents=["sample"])
    first.collection.modify(metadata={"purpose": "fixture"})

    monkeypatch.setattr(ChromaClient, "_create_embedding_function", lambda self: new_function)
    with pytest.raises(ValueError, match="ZOTERO_MCP_CHROMA_DB_PATH"):
        ChromaClient(persist_directory=str(tmp_path))

    monkeypatch.setattr(ChromaClient, "_create_embedding_function", lambda self: original)
    reopened = ChromaClient(persist_directory=str(tmp_path))
    assert reopened.collection.id == first.collection.id
    assert reopened.collection.get(ids=["kept"])["documents"] == ["sample"]


def test_rebuild_in_new_directory_preserves_original(tmp_path, monkeypatch):
    original = FixtureEmbedding("original")
    monkeypatch.setenv("ZOTERO_MCP_CHROMA_DB_PATH", str(tmp_path / "original"))
    monkeypatch.setattr(ChromaClient, "_create_embedding_function", lambda self: original)
    first = ChromaClient()
    first.collection.add(ids=["kept"], embeddings=[[0.0, 1.0]])

    replacement = FixtureEmbedding("replacement")
    monkeypatch.setenv("ZOTERO_MCP_CHROMA_DB_PATH", str(tmp_path / "new"))
    monkeypatch.setattr(ChromaClient, "_create_embedding_function", lambda self: replacement)
    second = ChromaClient()
    assert second.collection.count() == 0
    second.collection.add(ids=["new"], embeddings=[[1.0, 0.0, 0.0]])
    assert first.collection.get()["ids"] == ["kept"]
