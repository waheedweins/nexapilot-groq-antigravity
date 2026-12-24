"""app/core/rag.py — LangChain Qdrant Vector Store & FastEmbed Local Embeddings"""

import asyncio
from functools import lru_cache

from langchain_community.embeddings.fastembed import FastEmbedEmbeddings
from langchain_qdrant import QdrantVectorStore
from qdrant_client import QdrantClient
from qdrant_client.http.models import Distance, VectorParams

from app.config import get_settings
from app.logging_config import get_logger

logger = get_logger(__name__)


@lru_cache(maxsize=1)
def get_vector_store() -> QdrantVectorStore:
    """Initializes and caches the LangChain Qdrant vector store using FastEmbed (384 dims)."""
    settings = get_settings()
    embeddings = FastEmbedEmbeddings(model_name="BAAI/bge-small-en-v1.5")

    client = QdrantClient(
        url=settings.qdrant_url,
        api_key=settings.qdrant_api_key,
    )

    collection_names = {c.name for c in client.get_collections().collections}

    if settings.qdrant_collection_name not in collection_names:
        client.create_collection(
            collection_name=settings.qdrant_collection_name,
            vectors_config=VectorParams(size=384, distance=Distance.COSINE),
        )
        logger.info(
            "qdrant_collection_created",
            collection=settings.qdrant_collection_name,
        )

    return QdrantVectorStore(
        client=client,
        collection_name=settings.qdrant_collection_name,
        embedding=embeddings,
    )


def _similarity_search_sync(query: str, k: int) -> list[dict]:
    vector_store = get_vector_store()
    docs = vector_store.similarity_search(query, k=k)
    return [
        {
            "source": doc.metadata.get("source", "internal_playbook"),
            "content": doc.page_content,
        }
        for doc in docs
    ]


async def hybrid_corporate_search(query: str, k: int = 3) -> list[dict]:
    """Performs semantic similarity search across internal playbooks and catalogs."""
    try:
        return await asyncio.to_thread(_similarity_search_sync, query, max(1, k))
    except Exception as e:
        logger.exception("qdrant_rag_search_failed", error=str(e))
        return []
