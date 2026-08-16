"""
ChromaDB client for semantic search functionality.

This module provides persistent vector database storage and embedding functions
for semantic search over Zotero libraries.
"""

import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import chromadb
from chromadb import Documents, EmbeddingFunction, Embeddings
from chromadb.config import Settings

from zotero_mcp._version import __version__
from zotero_mcp.config_paths import get_chroma_db_path
from zotero_mcp.utils import suppress_stdout

logger = logging.getLogger(__name__)
GEMINI_DIRECT_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta"
OPENROUTER_EMBEDDING_ENDPOINT = "https://openrouter.ai/api/v1/embeddings"
EMBEDDING_DESCRIPTOR_SCHEMA_VERSION = "zotero-mcp-embedding-descriptor/1.0.0"
ISOLATED_3072_MODELS = frozenset({"gemini-embedding-001", "gemini-embedding-2-preview"})


class OpenAIEmbeddingFunction(EmbeddingFunction):
    """Custom OpenAI embedding function for ChromaDB."""

    max_input_tokens = 8000  # text-embedding-3-* limit is 8191

    def __init__(
        self, model_name: str = "text-embedding-3-small", api_key: str | None = None, base_url: str | None = None
    ):
        self.model_name = model_name
        self.api_key = api_key or os.getenv("OPENAI_API_KEY")
        self.base_url = base_url or os.getenv("OPENAI_BASE_URL")
        if not self.api_key:
            raise ValueError("OpenAI API key is required")

        try:
            import openai

            client_kwargs = {"api_key": self.api_key}
            if self.base_url:
                client_kwargs["base_url"] = self.base_url
            self.client = openai.OpenAI(**client_kwargs)
        except ImportError:
            raise ImportError("openai package is required for OpenAI embeddings")

    @staticmethod
    def name() -> str:
        return "openai"

    def get_config(self) -> dict[str, Any]:
        return {"model_name": self.model_name, "base_url": self.base_url}

    @staticmethod
    def build_from_config(config: dict[str, Any]) -> "OpenAIEmbeddingFunction":
        return OpenAIEmbeddingFunction(
            model_name=config.get("model_name", "text-embedding-3-small"),
            base_url=config.get("base_url"),
        )

    def __call__(self, input: Documents) -> Embeddings:
        """Generate embeddings using OpenAI API."""
        response = self.client.embeddings.create(model=self.model_name, input=input)
        return [data.embedding for data in response.data]

    def embed_query(self, text: str) -> list[float]:
        """Embed a query string. No special handling needed for OpenAI."""
        return self.__call__([text])[0]

    def truncate(self, text: str, max_tokens: int) -> str:
        """Truncate using tiktoken cl100k_base (correct for OpenAI models)."""
        try:
            import tiktoken

            if not hasattr(self, "_tokenizer"):
                self._tokenizer = tiktoken.get_encoding("cl100k_base")
            tokens = self._tokenizer.encode(text)
            if len(tokens) > max_tokens:
                tokens = tokens[:max_tokens]
                text = self._tokenizer.decode(tokens)
        except ImportError:
            max_chars = max_tokens * 3
            if len(text) > max_chars:
                text = text[:max_chars]
        return text


class GeminiEmbeddingFunction(EmbeddingFunction):
    """Custom Gemini embedding function for ChromaDB using google-genai."""

    max_input_tokens = 2000  # gemini-embedding-001 limit is 2048

    def __init__(
        self, model_name: str = "gemini-embedding-001", api_key: str | None = None, base_url: str | None = None,
        max_attempts: int | None = None
    ):
        self.model_name = model_name
        self.api_key = api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        self.base_url = base_url or os.getenv("GEMINI_BASE_URL")
        # Optional OpenRouter fallback for native free-tier quota exhaustion.
        # OpenRouter serves the same Google embedding models (including preview
        # ones) under the google/ prefix, so vectors stay in the same space.
        self.openrouter_api_key = os.getenv("OPENROUTER_API_KEY")
        self._use_fallback = False
        self._last_native_response = None
        if not self.api_key:
            raise ValueError("Gemini API key is required")

        try:
            from google import genai
            from google.genai import types

            client_kwargs = {"api_key": self.api_key}
            if self.base_url or max_attempts is not None:
                options = {}
                if self.base_url:
                    options["baseUrl"] = self.base_url
                if max_attempts is not None:
                    options["retry_options"] = types.HttpRetryOptions(attempts=max_attempts)
                client_kwargs["http_options"] = types.HttpOptions(**options)
            self.client = genai.Client(**client_kwargs)
            self.types = types
        except ImportError:
            raise ImportError("google-genai package is required for Gemini embeddings")

    @staticmethod
    def name() -> str:
        return "gemini"

    def get_config(self) -> dict[str, Any]:
        return {"model_name": self.model_name, "base_url": self.base_url}

    @staticmethod
    def build_from_config(config: dict[str, Any]) -> "GeminiEmbeddingFunction":
        return GeminiEmbeddingFunction(
            model_name=config.get("model_name", "gemini-embedding-001"),
            base_url=config.get("base_url"),
        )

    @staticmethod
    def _is_quota_error(exc: Exception) -> bool:
        detail = str(exc)
        return "RESOURCE_EXHAUSTED" in detail or "429" in detail

    def _openrouter_embed(self, texts: list[str]) -> list[list[float]]:
        """Embed through OpenRouter's OpenAI-compatible endpoint (same model)."""
        import json as _json
        import urllib.request

        request = urllib.request.Request(
            "https://openrouter.ai/api/v1/embeddings",
            data=_json.dumps(
                {"model": f"google/{self.model_name}", "input": texts}
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.openrouter_api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=120) as response:
            payload = _json.loads(response.read().decode("utf-8"))
        data = payload.get("data")
        if not isinstance(data, list) or len(data) != len(texts):
            raise RuntimeError(
                f"OpenRouter embedding returned {0 if not isinstance(data, list) else len(data)} "
                f"items for {len(texts)} inputs"
            )
        return [item["embedding"] for item in data]

    def _embed_chunk(self, chunk: list[str], task_type: str) -> list[list[float]]:
        """Native Gemini first; on quota exhaustion fall back to OpenRouter."""
        if not self._use_fallback:
            config_kwargs = {"task_type": task_type}
            if task_type == "retrieval_document":
                config_kwargs["title"] = "Zotero library document"
            try:
                response = self.client.models.embed_content(
                    model=self.model_name,
                    contents=chunk,
                    config=self.types.EmbedContentConfig(**config_kwargs),
                )
                self._last_native_response = response
                return [item.values for item in response.embeddings]
            except Exception as exc:
                if not (self._is_quota_error(exc) and self.openrouter_api_key):
                    raise
                logger.warning(
                    "Gemini embedding quota exhausted; falling back to OpenRouter "
                    "for the rest of this run"
                )
                self._use_fallback = True
        return self._openrouter_embed(chunk)

    def __call__(self, input: Documents) -> Embeddings:
        """Generate embeddings using Gemini API with OpenRouter quota fallback.

        Batches up to 100 documents per request (the API maximum) because the
        free-tier quota is counted per request, not per document.
        """
        embeddings = []
        batch_size = 100
        for start in range(0, len(input), batch_size):
            chunk = list(input[start:start + batch_size])
            embeddings.extend(self._embed_chunk(chunk, "retrieval_document"))
        return embeddings

    def embed_query(self, text: str) -> list[float]:
        """Embed a query string using retrieval_query task type."""
        self.last_query_usage = None
        self.last_query_statistics = None
        self._last_native_response = None
        vector = self._embed_chunk([text], "retrieval_query")[0]
        # Usage metadata exists only for the native Gemini route; an OpenRouter
        # fallback leaves both attributes None so callers can tell the routes apart.
        response = self._last_native_response
        if response is not None:
            self.last_query_usage = getattr(response, "usage_metadata", None) or getattr(response, "metadata", None)
            self.last_query_statistics = getattr(response.embeddings[0], "statistics", None)
        return vector

    def truncate(self, text: str, max_tokens: int) -> str:
        """Truncate using character-based estimation for Gemini (~4 chars/token)."""
        max_chars = max_tokens * 4
        if len(text) > max_chars:
            text = text[:max_chars]
        return text


@dataclass(frozen=True, slots=True)
class ResolvedEmbedding:
    """Route-pinned embedding settings for an isolated 3072-d build."""

    provider: str
    route: str
    model_name: str
    endpoint: str
    task_type: str = "RETRIEVAL_DOCUMENT"
    dimension: int = 3072
    producer: str = "zotero-mcp"
    producer_version: str = __version__
    descriptor_schema_version: str = EMBEDDING_DESCRIPTOR_SCHEMA_VERSION
    api_key: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.model_name not in ISOLATED_3072_MODELS:
            raise ValueError(f"isolated embedding model cannot promise 3072 dimensions: {self.model_name}")
        object.__setattr__(self, "endpoint", _sanitize_endpoint(self.endpoint))

    def public_descriptor(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "route": self.route,
            "model_name": self.model_name,
            "endpoint": self.endpoint,
            "task_type": self.task_type,
            "dimension": self.dimension,
            "producer": self.producer,
            "producer_version": self.producer_version,
            "descriptor_schema_version": self.descriptor_schema_version,
        }


class PinnedGemini3072EmbeddingFunction(EmbeddingFunction):
    """Gemini document embeddings with one immutable route and no fallback."""

    max_input_tokens = 2000
    max_attempts = 3

    def __init__(  # pyright: ignore[reportMissingSuperCall]
        self,
        model_name: str,
        api_key: str | None = None,
        *,
        route: str = "gemini-direct",
        endpoint: str = GEMINI_DIRECT_ENDPOINT,
        task_type: str = "RETRIEVAL_DOCUMENT",
        dimension: int = 3072,
        producer: str = "zotero-mcp",
        producer_version: str = __version__,
        descriptor_schema_version: str = EMBEDDING_DESCRIPTOR_SCHEMA_VERSION,
    ) -> None:
        if route != "gemini-direct":
            raise ValueError(f"unsupported isolated embedding route: {route}")
        if model_name not in ISOLATED_3072_MODELS:
            raise ValueError(f"isolated embedding model cannot promise 3072 dimensions: {model_name}")
        if task_type != "RETRIEVAL_DOCUMENT":
            raise ValueError("isolated build task type must be RETRIEVAL_DOCUMENT")
        if dimension != 3072:
            raise ValueError("isolated build dimension must be 3072")
        self.model_name = model_name
        self.route = route
        self.endpoint = _sanitize_endpoint(endpoint)
        self.task_type = task_type
        self.dimension = dimension
        self.producer = producer
        self.producer_version = producer_version
        self.descriptor_schema_version = descriptor_schema_version
        self.api_key = api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        if not self.api_key:
            raise ValueError(f"API key is required for isolated route {route}")

        try:
            from google import genai  # pyright: ignore[reportMissingTypeStubs, reportAttributeAccessIssue]
            from google.genai import types  # pyright: ignore[reportMissingImports]
        except ImportError as exc:
            raise ImportError("google-genai package is required for Gemini embeddings") from exc
        if self.endpoint == GEMINI_DIRECT_ENDPOINT:
            self.client = genai.Client(api_key=self.api_key)
        else:
            http_options = types.HttpOptions(baseUrl=self.endpoint)
            self.client = genai.Client(api_key=self.api_key, http_options=http_options)
        self.types = types

    @staticmethod
    def name() -> str:
        return "zotero_mcp_pinned_gemini_3072"

    def get_config(self) -> dict[str, Any]:
        return {
            "provider": "gemini",
            "route": self.route,
            "model_name": self.model_name,
            "endpoint": self.endpoint,
            "task_type": self.task_type,
            "dimension": self.dimension,
            "producer": self.producer,
            "producer_version": self.producer_version,
            "descriptor_schema_version": self.descriptor_schema_version,
        }

    @staticmethod
    def build_from_config(config: dict[str, Any]) -> "PinnedGemini3072EmbeddingFunction":
        return PinnedGemini3072EmbeddingFunction(
            model_name=config["model_name"],
            route=config["route"],
            endpoint=config["endpoint"],
            task_type=config["task_type"],
            dimension=config["dimension"],
            producer=config["producer"],
            producer_version=config["producer_version"],
            descriptor_schema_version=config["descriptor_schema_version"],
        )

    def __call__(self, input: Documents) -> Embeddings:
        texts = list(input)
        result: list[list[float]] = []
        for start in range(0, len(texts), 100):
            chunk = texts[start:start + 100]
            response: Any | None = None
            for attempt in range(self.max_attempts):
                try:
                    response = self.client.models.embed_content(
                        model=self.model_name,
                        contents=chunk,
                        config=self.types.EmbedContentConfig(
                            task_type="retrieval_document",
                            title="Zotero library document",
                            output_dimensionality=self.dimension,
                        ),
                    )
                    break
                except Exception as exc:
                    if attempt + 1 >= self.max_attempts or not self._is_transient_error(exc):
                        raise
                    time.sleep(2**attempt)
            if response is None:
                raise RuntimeError("Gemini embedding request exhausted without a response")
            result.extend([item.values for item in response.embeddings])
        return result

    @staticmethod
    def _is_transient_error(exc: Exception) -> bool:
        detail = str(exc).upper()
        return any(
            marker in detail
            for marker in ("429", "500", "502", "503", "504", "RESOURCE_EXHAUSTED", "UNAVAILABLE", "DEADLINE_EXCEEDED")
        )

def resolve_isolated_embedding(config_path: str | None = None) -> ResolvedEmbedding:
    """Resolve one explicit Gemini route before collection or network access."""

    config = _load_chroma_config(config_path)
    if config["embedding_model"] != "gemini":
        raise ValueError("isolated recovery currently requires the Gemini 3072 provider")
    details = config["embedding_config"]
    model_name = details.get("model_name", "gemini-embedding-001")
    route = details.get("isolated_route") or os.getenv("ZOTERO_ISOLATED_EMBEDDING_ROUTE")
    direct_key = details.get("api_key") or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if route is None:
        route = "gemini-direct" if direct_key else None
    if route == "gemini-direct":
        endpoint = details.get("base_url") or os.getenv("GEMINI_BASE_URL") or (
            GEMINI_DIRECT_ENDPOINT
        )
        api_key = direct_key
    else:
        raise ValueError("isolated recovery supports only the gemini-direct embedding route")
    if not isinstance(model_name, str) or not model_name.strip():
        raise ValueError("isolated embedding model is unknown")
    if model_name not in ISOLATED_3072_MODELS:
        raise ValueError(f"isolated embedding model cannot promise 3072 dimensions: {model_name}")
    if not api_key:
        raise ValueError(f"API key is required for isolated route {route}")
    return ResolvedEmbedding(
        provider="gemini",
        route=route,
        model_name=model_name,
        endpoint=_sanitize_endpoint(endpoint),
        api_key=api_key,
    )


def create_pinned_embedding_function(resolved: ResolvedEmbedding) -> PinnedGemini3072EmbeddingFunction:
    return PinnedGemini3072EmbeddingFunction(
        model_name=resolved.model_name,
        api_key=resolved.api_key,
        route=resolved.route,
        endpoint=resolved.endpoint,
        task_type=resolved.task_type,
        dimension=resolved.dimension,
        producer=resolved.producer,
        producer_version=resolved.producer_version,
        descriptor_schema_version=resolved.descriptor_schema_version,
    )


def _sanitize_endpoint(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("embedding endpoint must be an absolute HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("embedding endpoint must not contain credentials")
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme.lower(), host, parsed.path or "/", "", ""))


class HuggingFaceEmbeddingFunction(EmbeddingFunction):
    """Custom HuggingFace embedding function for ChromaDB using sentence-transformers."""

    def __init__(self, model_name: str = "Qwen/Qwen3-Embedding-0.6B"):
        self.model_name = model_name

        try:
            from sentence_transformers import SentenceTransformer

            logger.info(f"Loading embedding model: {model_name}")
            self.model = SentenceTransformer(model_name, trust_remote_code=True)
        except ImportError:
            raise ImportError(
                "sentence-transformers package is required for HuggingFace embeddings. Install with: pip install sentence-transformers"
            )

        # Read limit from model metadata; conservative fallback
        self.max_input_tokens = getattr(self.model, "max_seq_length", 500)

    @staticmethod
    def name() -> str:
        return "huggingface"

    def get_config(self) -> dict[str, Any]:
        return {"model_name": self.model_name}

    @staticmethod
    def build_from_config(config: dict[str, Any]) -> "HuggingFaceEmbeddingFunction":
        return HuggingFaceEmbeddingFunction(
            model_name=config.get("model_name", "Qwen/Qwen3-Embedding-0.6B"),
        )

    def __call__(self, input: Documents) -> Embeddings:
        """Generate embeddings using HuggingFace model."""
        embeddings = self.model.encode(input, convert_to_numpy=True)
        return embeddings.tolist()

    def embed_query(self, text: str) -> list[float]:
        """Embed a query string. No special handling needed for HuggingFace."""
        return self.__call__([text])[0]

    def truncate(self, text: str, max_tokens: int) -> str:
        """Truncate using the model's own tokenizer."""
        tokenizer = getattr(self.model, "tokenizer", None)
        if tokenizer is not None:
            encoded = tokenizer.encode(text, add_special_tokens=False)
            if len(encoded) > max_tokens:
                encoded = encoded[:max_tokens]
                text = tokenizer.decode(encoded)
        else:
            max_chars = max_tokens * 2
            if len(text) > max_chars:
                text = text[:max_chars]
        return text


class ChromaClient:
    """ChromaDB client for Zotero semantic search."""

    @classmethod
    def attach_existing(
        cls, path: str, collection_name: str = "zotero_library", *,
        query_embedder: Callable[[str], list[float]] | None = None,
    ) -> "ChromaClient":
        """Attach to a caller-owned scratch copy without creating or deleting collections."""
        if not (Path(path) / "chroma.sqlite3").is_file():
            raise FileNotFoundError("attach_existing requires an existing persistent Chroma database")
        instance = cls.__new__(cls)
        instance.persist_directory = str(path)
        instance.collection_name = collection_name
        instance.embedding_function = None
        instance.query_embedder = query_embedder
        instance.client = chromadb.PersistentClient(
            path=str(path), settings=Settings(anonymized_telemetry=False, allow_reset=False)
        )
        instance.collection = instance.client.get_collection(name=collection_name, embedding_function=None)
        return instance

    def __init__(
        self,
        collection_name: str = "zotero_library",
        persist_directory: str | None = None,
        embedding_model: str = "default",
        embedding_config: dict[str, Any] | None = None,
    ):
        """
        Initialize ChromaDB client.

        Args:
            collection_name: Name of the ChromaDB collection
            persist_directory: Directory to persist the database
            embedding_model: Model to use for embeddings ('default', 'openai', 'gemini', 'qwen', 'embeddinggemma', or HuggingFace model name)
            embedding_config: Configuration for the embedding model
        """
        self.collection_name = collection_name
        self.embedding_model = embedding_model
        self.embedding_config = embedding_config or {}

        # Set up persistent directory
        if persist_directory is None:
            # Use user's config directory by default
            chroma_db_path = get_chroma_db_path()
            chroma_db_path.parent.mkdir(parents=True, exist_ok=True)
            persist_directory = str(chroma_db_path)

        self.persist_directory = persist_directory

        # Initialize ChromaDB client with stdout suppression
        with suppress_stdout():
            self.client = chromadb.PersistentClient(
                path=self.persist_directory, settings=Settings(anonymized_telemetry=False, allow_reset=True)
            )

            # Set up embedding function
            self.embedding_function = self._create_embedding_function()

            recovery = (
                "Keep the original index as a backup. To rebuild, set "
                "ZOTERO_MCP_CHROMA_DB_PATH to a new empty directory and run zotero-mcp update-db."
            )
            try:
                self.collection = self.client.get_or_create_collection(
                    name=self.collection_name, embedding_function=self.embedding_function
                )
            except ValueError as error:
                if "embedding function conflict" not in str(error).lower():
                    raise
                raise ValueError(f"Cannot open collection {self.collection_name!r}. {error}. {recovery}") from error

            # Chroma checks provider names but can accept different models of the
            # same provider, and treats the default embedding function as a wildcard.
            configuration = getattr(self.collection, "configuration_json", None)
            if configuration is None and hasattr(self.client, "_sysdb"):
                rows = self.client._sysdb.get_collections(name=self.collection_name)
                if rows:
                    configuration = json.loads(getattr(rows[0], "config_json_str", None) or "{}")
            stored = (configuration or {}).get("embedding_function") or {}
            stored_name = stored.get("name")
            configured_name = self.embedding_function.name() if hasattr(self.embedding_function, "name") else None
            stored_model = (stored.get("config") or {}).get("model_name")
            configured_model = getattr(self.embedding_function, "model_name", None)
            if ((stored_name and configured_name and stored_name != configured_name)
                    or (stored_model and configured_model and stored_model != configured_model)):
                raise ValueError(
                    f"Cannot open collection {self.collection_name!r}: stored embedding "
                    f"{stored_name!r} ({stored_model!r}) differs from configured "
                    f"{configured_name!r} ({configured_model!r}). {recovery}"
                )

    def _create_embedding_function(self) -> EmbeddingFunction:
        """Create the appropriate embedding function based on configuration."""
        if self.embedding_model == "openai":
            model_name = self.embedding_config.get("model_name", "text-embedding-3-small")
            api_key = self.embedding_config.get("api_key")
            base_url = self.embedding_config.get("base_url")
            return OpenAIEmbeddingFunction(model_name=model_name, api_key=api_key, base_url=base_url)

        elif self.embedding_model == "gemini":
            model_name = self.embedding_config.get("model_name", "gemini-embedding-001")
            api_key = self.embedding_config.get("api_key")
            base_url = self.embedding_config.get("base_url")
            return GeminiEmbeddingFunction(model_name=model_name, api_key=api_key, base_url=base_url)

        elif self.embedding_model == "qwen":
            model_name = self.embedding_config.get("model_name", "Qwen/Qwen3-Embedding-0.6B")
            return HuggingFaceEmbeddingFunction(model_name=model_name)

        elif self.embedding_model == "embeddinggemma":
            model_name = self.embedding_config.get("model_name", "google/embeddinggemma-300m")
            return HuggingFaceEmbeddingFunction(model_name=model_name)

        elif self.embedding_model not in ["default", "openai", "gemini"]:
            # Treat any other value as a HuggingFace model name
            return HuggingFaceEmbeddingFunction(model_name=self.embedding_model)

        else:
            # Use ChromaDB's default embedding function (all-MiniLM-L6-v2)
            ef = chromadb.utils.embedding_functions.DefaultEmbeddingFunction()
            ef.max_input_tokens = 256  # all-MiniLM-L6-v2 max_seq_length
            return ef

    @property
    def embedding_max_tokens(self) -> int:
        """Maximum input tokens supported by the configured embedding model."""
        return getattr(self.embedding_function, "max_input_tokens", 8000)

    def truncate_text(self, text: str, max_tokens: int | None = None) -> str:
        """Truncate text using the embedding function's model-aware tokenizer.

        Falls back to tiktoken cl100k_base or character estimation if the
        embedding function does not provide a truncate method.
        """
        if max_tokens is None:
            max_tokens = self.embedding_max_tokens
        if hasattr(self.embedding_function, "truncate"):
            return self.embedding_function.truncate(text, max_tokens)
        # Fallback for default ChromaDB embedding function
        try:
            import tiktoken

            enc = tiktoken.get_encoding("cl100k_base")
            tokens = enc.encode(text)
            if len(tokens) > max_tokens:
                tokens = tokens[:max_tokens]
                text = enc.decode(tokens)
        except Exception:
            max_chars = max_tokens * 2
            if len(text) > max_chars:
                text = text[:max_chars]
        return text

    def add_documents(self, documents: list[str], metadatas: list[dict[str, Any]], ids: list[str]) -> None:
        """
        Add documents to the collection.

        Args:
            documents: List of document texts to embed
            metadatas: List of metadata dictionaries for each document
            ids: List of unique IDs for each document
        """
        try:
            self.collection.add(documents=documents, metadatas=metadatas, ids=ids)
            logger.info(f"Added {len(documents)} documents to ChromaDB collection")
        except Exception as e:
            logger.error(f"Error adding documents to ChromaDB: {e}")
            raise

    def upsert_documents(self, documents: list[str], metadatas: list[dict[str, Any]], ids: list[str]) -> None:
        """
        Upsert (update or insert) documents to the collection.

        Args:
            documents: List of document texts to embed
            metadatas: List of metadata dictionaries for each document
            ids: List of unique IDs for each document
        """
        try:
            self.collection.upsert(documents=documents, metadatas=metadatas, ids=ids)
            logger.info(f"Upserted {len(documents)} documents to ChromaDB collection")
        except Exception as e:
            logger.error(f"Error upserting documents to ChromaDB: {e}")
            raise

    def embed_query(self, text: str) -> list[float]:
        """Compute one query vector for reuse by all retrieval branches."""
        injected = getattr(self, "query_embedder", None)
        if injected is not None:
            return list(injected(text))
        if isinstance(self.embedding_function, OpenAIEmbeddingFunction | GeminiEmbeddingFunction | HuggingFaceEmbeddingFunction):
            return list(self.embedding_function.embed_query(text))
        return list(self.embedding_function([text])[0])

    def search(
        self,
        query_texts: list[str],
        n_results: int = 10,
        where: dict[str, Any] | None = None,
        where_document: dict[str, Any] | None = None,
        query_embedder: Callable[[str], list[float]] | None = None,
    ) -> dict[str, Any]:
        """
        Search for similar documents.

        Args:
            query_texts: List of query texts
            n_results: Number of results to return
            where: Metadata filter conditions
            where_document: Document content filter conditions
            query_embedder: Optional per-text query embedding override; takes precedence over model dispatch

        Returns:
            Search results from ChromaDB
        """
        try:
            query_kwargs = {
                "n_results": n_results,
                "where": where,
                "where_document": where_document,
            }

            # Use embed_query for our custom embedding functions that implement
            # correct query-time task types (e.g. Gemini retrieval_query).
            # Do NOT use embed_query on ChromaDB's DefaultEmbeddingFunction —
            # its embed_query returns chunked results, not a single vector.
            _is_custom_ef = isinstance(
                self.embedding_function,
                OpenAIEmbeddingFunction | GeminiEmbeddingFunction | HuggingFaceEmbeddingFunction,
            )
            injected = query_embedder if query_embedder is not None else getattr(self, "query_embedder", None)
            if injected is not None:
                query_kwargs["query_embeddings"] = [list(injected(text)) for text in query_texts]
            elif _is_custom_ef and hasattr(self.embedding_function, "embed_query") and query_texts:
                query_embeddings = []
                for qt in query_texts:
                    emb = self.embedding_function.embed_query(qt)
                    # Ensure plain Python floats (some providers return numpy)
                    if hasattr(emb, "tolist"):
                        emb = emb.tolist()
                    query_embeddings.append(emb)
                query_kwargs["query_embeddings"] = query_embeddings
            else:
                query_kwargs["query_texts"] = query_texts

            results = self.collection.query(**query_kwargs)
            logger.info(f"Semantic search returned {len(results.get('ids', [[]])[0])} results")
            return results
        except Exception as e:
            logger.error(f"Error performing semantic search: {e}")
            raise

    def delete_documents(self, ids: list[str]) -> None:
        """
        Delete documents from the collection.

        Args:
            ids: List of document IDs to delete
        """
        try:
            self.collection.delete(ids=ids)
            logger.info(f"Deleted {len(ids)} documents from ChromaDB collection")
        except Exception as e:
            logger.error(f"Error deleting documents from ChromaDB: {e}")
            raise

    def get_collection_info(self) -> dict[str, Any]:
        """Get information about the collection."""
        try:
            count = self.collection.count()
            return {
                "name": self.collection_name,
                "count": count,
                "embedding_model": self.embedding_model,
                "persist_directory": self.persist_directory,
            }
        except Exception as e:
            logger.error(f"Error getting collection info: {e}")
            return {
                "name": self.collection_name,
                "count": 0,
                "embedding_model": self.embedding_model,
                "persist_directory": self.persist_directory,
                "error": str(e),
            }

    def reset_collection(self) -> None:
        """Reset (clear) the collection."""
        try:
            self.client.delete_collection(name=self.collection_name)
            self.collection = self.client.create_collection(
                name=self.collection_name, embedding_function=self.embedding_function
            )
            logger.info(f"Reset ChromaDB collection '{self.collection_name}'")
        except Exception as e:
            logger.error(f"Error resetting collection: {e}")
            raise

    def document_exists(self, doc_id: str) -> bool:
        """Check if a document exists in the collection."""
        try:
            result = self.collection.get(ids=[doc_id])
            return len(result["ids"]) > 0
        except Exception:
            return False

    def get_document_metadata(self, doc_id: str) -> dict[str, Any] | None:
        """
        Get metadata for a document if it exists.

        Args:
            doc_id: Document ID to look up

        Returns:
            Metadata dictionary if document exists, None otherwise
        """
        try:
            result = self.collection.get(ids=[doc_id], include=["metadatas"])
            if result["ids"] and result["metadatas"]:
                return result["metadatas"][0]
            return None
        except Exception:
            return None

    def get_existing_ids(self, ids: list[str]) -> set[str]:
        """Return existing IDs; propagate lookup failures to prevent migration.

        Treating an unavailable collection as empty would let a routine update
        overwrite existing records under a different text policy.
        """
        if not ids:
            return set()
        result = self.collection.get(ids=ids, include=[])
        return set(result["ids"])


def _load_chroma_config(config_path: str | None = None) -> dict[str, Any]:
    """Load the existing Chroma configuration precedence without side effects."""

    # Default configuration
    config = {"collection_name": "zotero_library", "embedding_model": "default", "embedding_config": {}}

    # Load configuration from file if it exists
    if config_path and os.path.exists(config_path):
        try:
            with open(config_path) as f:
                file_config = json.load(f)
                config.update(file_config.get("semantic_search", {}))
        except Exception as e:
            logger.warning(f"Error loading config from {config_path}: {e}")

    # Load configuration from environment variables
    env_embedding_model = os.getenv("ZOTERO_EMBEDDING_MODEL")
    if env_embedding_model:
        config["embedding_model"] = env_embedding_model

    # Set up embedding config from environment
    if config["embedding_model"] == "openai":
        openai_api_key = os.getenv("OPENAI_API_KEY")
        openai_model = os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
        openai_base_url = os.getenv("OPENAI_BASE_URL")
        if openai_api_key:
            config["embedding_config"] = {"api_key": openai_api_key, "model_name": openai_model}
            if openai_base_url:
                config["embedding_config"]["base_url"] = openai_base_url

    elif config["embedding_model"] == "gemini":
        gemini_api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        gemini_model = os.getenv("GEMINI_EMBEDDING_MODEL", "gemini-embedding-001")
        gemini_base_url = os.getenv("GEMINI_BASE_URL")
        if gemini_api_key:
            config["embedding_config"] = {"api_key": gemini_api_key, "model_name": gemini_model}
            if gemini_base_url:
                config["embedding_config"]["base_url"] = gemini_base_url

    return config


def create_chroma_client(config_path: str | None = None) -> ChromaClient:
    """
    Create a ChromaClient instance from configuration.

    Args:
        config_path: Path to configuration file

    Returns:
        Configured ChromaClient instance
    """
    config = _load_chroma_config(config_path)

    return ChromaClient(
        collection_name=config["collection_name"],
        embedding_model=config["embedding_model"],
        embedding_config=config["embedding_config"],
    )
