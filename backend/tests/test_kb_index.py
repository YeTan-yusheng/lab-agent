from pathlib import Path
from types import SimpleNamespace

import chromadb
import pytest

from app.services.kb_embedding import EmbeddingDimError
from app.services.kb_index_service import (
    ChromaVectorStore,
    ChromaVectorStoreError,
    VectorSearchHit,
    build_vector_store,
)

DIM = 4
COLLECTION = "kb_test"


def _store(
    persist_dir,
    *,
    collection_name: str = COLLECTION,
    embedding_model: str = "test-model",
    embedding_dim: int = DIM,
):
    return ChromaVectorStore(
        persist_dir=str(persist_dir),
        collection_name=collection_name,
        embedding_model=embedding_model,
        embedding_dim=embedding_dim,
    )


def _ids(document_id: int, count: int) -> list[str]:
    return [f"kb-{document_id}-{index}" for index in range(count)]


def _vectors(count: int, dim: int = DIM) -> list[list[float]]:
    return [[float(index + offset) for offset in range(1, dim + 1)] for index in range(count)]


def _metadatas(document_id: int, count: int) -> list[dict]:
    return [
        {
            "document_id": document_id,
            "chunk_id": index,
            "title": f"文档-{document_id}",
            "source_name": "规则.md",
        }
        for index in range(count)
    ]


def test_constructor_accepts_pathlib_path_directly(tmp_path):
    store = ChromaVectorStore(
        persist_dir=tmp_path / "chroma",
        collection_name="kb_path",
        embedding_model="test-model",
        embedding_dim=DIM,
    )

    assert store.collection_name == "kb_path"
    assert store.embedding_model == "test-model"
    assert store.count() == 0


def test_create_collection_write_count_and_ids(tmp_path):
    store = _store(tmp_path / "chroma")

    ids = _ids(1, 3)
    store.replace_document_vectors(
        document_id=1,
        ids=ids,
        embeddings=_vectors(3),
        documents=["一", "二", "三"],
        metadatas=_metadatas(1, 3),
    )

    assert store.count() == 3
    assert store.count(document_id=1) == 3
    assert set(store.get_document_vector_ids(1)) == set(ids)
    assert store.collection.metadata["embedding_model"] == "test-model"
    assert store.collection.metadata["embedding_dim"] == DIM


def test_reopen_with_different_model_or_dimension_fails(tmp_path):
    persist_dir = tmp_path / "chroma"
    _store(persist_dir)

    with pytest.raises(ChromaVectorStoreError):
        _store(persist_dir, embedding_model="another-model")

    with pytest.raises((ChromaVectorStoreError, EmbeddingDimError)):
        _store(persist_dir, embedding_dim=DIM + 1)


def test_existing_collection_without_metadata_is_rejected(tmp_path):
    persist_dir = tmp_path / "chroma"
    client = chromadb.PersistentClient(path=str(persist_dir))
    client.create_collection("legacy_collection")

    with pytest.raises(ChromaVectorStoreError):
        _store(persist_dir, collection_name="legacy_collection")


def test_replace_document_vectors_removes_old_ids_only_for_that_document(tmp_path):
    store = _store(tmp_path / "chroma")
    old_ids = _ids(1, 3)
    other_ids = _ids(2, 1)

    store.replace_document_vectors(
        document_id=1,
        ids=old_ids,
        embeddings=_vectors(3),
        documents=["旧一", "旧二", "旧三"],
        metadatas=_metadatas(1, 3),
    )
    store.replace_document_vectors(
        document_id=2,
        ids=other_ids,
        embeddings=_vectors(1),
        documents=["其他文档"],
        metadatas=_metadatas(2, 1),
    )

    new_ids = [f"new-kb-1-{index}" for index in range(2)]
    store.replace_document_vectors(
        document_id=1,
        ids=new_ids,
        embeddings=_vectors(2),
        documents=["新一", "新二"],
        metadatas=_metadatas(1, 2),
    )

    assert set(store.get_document_vector_ids(1)) == set(new_ids)
    assert store.count(document_id=1) == 2
    assert set(store.get_document_vector_ids(2)) == set(other_ids)
    assert store.count() == 3
    all_ids = set(store.get_document_vector_ids(1)) | set(
        store.get_document_vector_ids(2)
    )
    assert set(old_ids).isdisjoint(all_ids)


def test_delete_document_vectors_is_safe_for_existing_and_missing(tmp_path):
    store = _store(tmp_path / "chroma")
    ids = _ids(1, 2)
    store.replace_document_vectors(
        document_id=1,
        ids=ids,
        embeddings=_vectors(2),
        documents=["一", "二"],
        metadatas=_metadatas(1, 2),
    )

    store.delete_document_vectors(1)
    assert store.count(document_id=1) == 0
    store.delete_document_vectors(999)
    assert store.count() == 0


def test_duplicate_ids_are_rejected(tmp_path):
    store = _store(tmp_path / "chroma")

    with pytest.raises(ChromaVectorStoreError):
        store.replace_document_vectors(
            document_id=1,
            ids=["same-id", "same-id"],
            embeddings=_vectors(2),
            documents=["一", "二"],
            metadatas=_metadatas(1, 2),
        )


def test_wrong_embedding_dimension_is_rejected(tmp_path):
    store = _store(tmp_path / "chroma")

    with pytest.raises(EmbeddingDimError):
        store.replace_document_vectors(
            document_id=1,
            ids=_ids(1, 1),
            embeddings=[[0.1, 0.2]],
            documents=["一"],
            metadatas=_metadatas(1, 1),
        )


@pytest.mark.parametrize("forbidden_key", ["file_path", "status"])
def test_forbidden_metadata_keys_are_rejected(tmp_path, forbidden_key):
    store = _store(tmp_path / "chroma")
    metadatas = _metadatas(1, 1)
    metadatas[0][forbidden_key] = "secret"

    with pytest.raises(ChromaVectorStoreError):
        store.replace_document_vectors(
            document_id=1,
            ids=_ids(1, 1),
            embeddings=_vectors(1),
            documents=["一"],
            metadatas=metadatas,
        )


def test_none_metadata_value_is_stored_as_empty_string(tmp_path):
    store = _store(tmp_path / "chroma")
    metadatas = _metadatas(1, 1)
    metadatas[0]["heading"] = None
    ids = _ids(1, 1)

    store.replace_document_vectors(
        document_id=1,
        ids=ids,
        embeddings=_vectors(1),
        documents=["一"],
        metadatas=metadatas,
    )

    stored = store.collection.get(ids=ids, include=["metadatas"])
    assert stored["metadatas"][0]["heading"] == ""


def test_build_vector_store_with_valid_settings(tmp_path):
    settings = SimpleNamespace(
        chroma_db_path=str(tmp_path / "chroma"),
        chroma_collection_name="kb_build",
    )
    embedding = SimpleNamespace(embedding_model="test-model", embedding_dim=DIM)

    store = build_vector_store(settings, embedding)

    assert isinstance(store, ChromaVectorStore)
    assert Path(store.persist_dir) == Path(settings.chroma_db_path)
    assert store.collection_name == "kb_build"
    assert store.embedding_model == "test-model"
    assert store.embedding_dim == DIM


@pytest.mark.parametrize(
    "path, collection",
    [
        ("", "kb_build"),
        (None, "kb_build"),
        ("/tmp/chroma", ""),
        ("/tmp/chroma", None),
    ],
)
def test_build_vector_store_rejects_missing_config(path, collection):
    settings = SimpleNamespace(
        chroma_db_path=path,
        chroma_collection_name=collection,
    )
    embedding = SimpleNamespace(embedding_model="test-model", embedding_dim=DIM)

    with pytest.raises(ChromaVectorStoreError):
        build_vector_store(settings, embedding)


def _seed_query_store(persist_dir) -> ChromaVectorStore:
    store = _store(persist_dir)
    seeds = {
        1: [("kb-1-0", [1.0, 0.0, 0.0, 0.0]), ("kb-1-1", [0.6, 0.8, 0.0, 0.0])],
        2: [("kb-2-0", [0.8, 0.6, 0.0, 0.0]), ("kb-2-1", [0.0, 1.0, 0.0, 0.0])],
        3: [("kb-3-0", [0.0, 0.0, 1.0, 0.0])],
        4: [("kb-4-0", [-1.0, 0.0, 0.0, 0.0])],
    }
    for document_id, items in seeds.items():
        store.replace_document_vectors(
            document_id=document_id,
            ids=[embedding_id for embedding_id, _ in items],
            embeddings=[vector for _, vector in items],
            documents=[f"文档-{document_id}" for _ in items],
            metadatas=[
                {
                    "document_id": document_id,
                    "chunk_index": index,
                    "title": f"文档-{document_id}",
                    "source_name": "规则.md",
                }
                for index in range(len(items))
            ],
        )
    return store


def test_vector_query_returns_most_similar_first_with_score_and_fields(tmp_path):
    store = _seed_query_store(tmp_path / "chroma")

    hits = store.query_vectors([1.0, 0.0, 0.0, 0.0], top_k=5)

    assert hits
    assert isinstance(hits[0], VectorSearchHit)
    assert hits[0].embedding_id == "kb-1-0"
    assert hits[0].document_id == 1
    assert hits[0].chunk_index == 0
    assert 0.0 <= hits[0].score <= 1.0
    assert hits[0].score == pytest.approx(1.0, abs=1e-4)
    assert hits[0].distance == pytest.approx(0.0, abs=1e-4)
    assert all(0.0 <= hit.score <= 1.0 for hit in hits)
    assert [hit.score for hit in hits] == sorted(
        (hit.score for hit in hits), reverse=True
    )
    assert hits[0].score > hits[1].score


def test_vector_query_single_document_id_filter(tmp_path):
    store = _seed_query_store(tmp_path / "chroma")

    hits = store.query_vectors(
        [1.0, 0.0, 0.0, 0.0], top_k=5, document_ids=[2]
    )

    assert hits
    assert all(hit.document_id == 2 for hit in hits)
    assert {hit.embedding_id for hit in hits} == {"kb-2-0", "kb-2-1"}
    assert hits[0].embedding_id == "kb-2-0"


def test_vector_query_multi_document_id_filter(tmp_path):
    store = _seed_query_store(tmp_path / "chroma")

    hits = store.query_vectors(
        [1.0, 0.0, 0.0, 0.0], top_k=5, document_ids=[2, 3]
    )

    assert hits
    assert {hit.document_id for hit in hits} == {2, 3}
    assert {hit.embedding_id for hit in hits} == {
        "kb-2-0",
        "kb-2-1",
        "kb-3-0",
    }
    assert "kb-1-0" not in {hit.embedding_id for hit in hits}


def test_vector_query_unmatched_document_id_whitelist_returns_empty(tmp_path):
    store = _seed_query_store(tmp_path / "chroma")

    assert (
        store.query_vectors([1.0, 0.0, 0.0, 0.0], top_k=5, document_ids=[999])
        == []
    )


def test_vector_query_empty_document_ids_and_non_positive_top_k(tmp_path):
    store = _seed_query_store(tmp_path / "chroma")

    assert store.query_vectors([1.0, 0.0, 0.0, 0.0], document_ids=[]) == []
    assert store.query_vectors([1.0, 0.0, 0.0, 0.0], top_k=0) == []
    assert store.query_vectors([1.0, 0.0, 0.0, 0.0], top_k=-1) == []


def test_vector_query_empty_collection_returns_empty(tmp_path):
    store = _store(tmp_path / "empty_chroma")

    assert store.query_vectors([1.0, 0.0, 0.0, 0.0], top_k=5) == []


def test_vector_query_top_k_larger_than_collection_returns_all(tmp_path):
    store = _seed_query_store(tmp_path / "chroma")

    hits = store.query_vectors([1.0, 0.0, 0.0, 0.0], top_k=100)

    assert len(hits) == store.count() == 6


def test_vector_query_top_k_larger_than_filtered_matches_returns_available(tmp_path):
    store = _seed_query_store(tmp_path / "chroma")

    hits = store.query_vectors(
        [1.0, 0.0, 0.0, 0.0], top_k=10, document_ids=[3]
    )

    assert len(hits) == 1
    assert hits[0].embedding_id == "kb-3-0"
    assert hits[0].document_id == 3


def test_vector_query_min_score_filters_low_scores(tmp_path):
    store = _seed_query_store(tmp_path / "chroma")

    hits = store.query_vectors(
        [1.0, 0.0, 0.0, 0.0], top_k=10, min_score=0.7
    )

    assert {hit.embedding_id for hit in hits} == {"kb-1-0", "kb-2-0"}
    assert all(hit.score >= 0.7 for hit in hits)


@pytest.mark.parametrize(
    "query_embedding, error",
    [
        ([1.0, 0.0], EmbeddingDimError),
        ([1.0, float("nan"), 0.0, 0.0], ChromaVectorStoreError),
        ([1.0, True, 0.0, 0.0], ChromaVectorStoreError),
    ],
)
def test_vector_query_rejects_invalid_query_embedding(
    tmp_path, query_embedding, error
):
    store = _seed_query_store(tmp_path / "chroma")

    with pytest.raises(error):
        store.query_vectors(query_embedding, top_k=5)


@pytest.mark.parametrize("invalid_document_id", [0, -1, True])
def test_vector_query_rejects_invalid_document_ids(tmp_path, invalid_document_id):
    store = _seed_query_store(tmp_path / "chroma")

    with pytest.raises(ChromaVectorStoreError):
        store.query_vectors(
            [1.0, 0.0, 0.0, 0.0],
            top_k=5,
            document_ids=[invalid_document_id],
        )