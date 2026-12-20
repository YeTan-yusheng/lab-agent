import pytest

from app.core.kb_bm25 import BM25Document, BM25Index, tokenize_zh
from app.core.kb_rrf import KbRrfError, RetrievalCandidate, rrf_fuse


def _cand(chunk_id: int, document_id: int, score: float) -> RetrievalCandidate:
    return RetrievalCandidate(chunk_id, document_id, score)


def test_tokenize_normalizes_fullwidth_and_lowercase():
    assert tokenize_zh("Ａ１０１　Ｂｅｔａ－２") == ["a101", "beta", "2"]


def test_tokenize_mixed_chinese_english_number():
    assert tokenize_zh("A101室90分钟") == ["a101", "室", "90", "分", "钟", "分钟"]


def test_tokenize_filters_stopwords_and_dirty_bigrams():
    tokens = tokenize_zh("请问的实验室怎么去")

    assert tokens == ["实", "验", "室", "实验", "验室", "去"]
    for stopword in ("的", "请问", "怎么"):
        assert stopword not in tokens
    assert "的实" not in tokens
    assert "什的" not in tokenize_zh("的实验室")


@pytest.mark.parametrize("text", ["", "   ", "\t\n", "，。？！；：-—"])
def test_tokenize_empty_and_punctuation_only(text):
    assert tokenize_zh(text) == []


def test_bm25_exact_code_and_proper_noun_rank_first():
    index = BM25Index(
        [
            BM25Document(3, 1, "设备借用后请按时归还", heading="通用规则"),
            BM25Document(
                7, 1, "B305 实验室位于三楼东侧，可容纳二十人", heading="实验室分布"
            ),
            BM25Document(9, 2, "危废暂存柜位于实验楼一层", heading="安全设施"),
        ]
    )

    code_hits = index.search("B305")
    assert code_hits
    assert code_hits[0].chunk_id == 7
    assert code_hits[0].document_id == 1
    assert code_hits[0].score > 0

    term_hits = index.search("危废")
    assert term_hits
    assert term_hits[0].chunk_id == 9
    assert term_hits[0].score > 0


def test_bm25_heading_terms_are_searchable():
    index = BM25Index(
        [
            BM25Document(1, 1, "需要完成线上测试", heading="安全准入培训"),
            BM25Document(2, 1, "实验室开放时间为早八点至晚十点"),
        ]
    )

    hits = index.search("准入培训")

    assert hits
    assert hits[0].chunk_id == 1
    assert hits[0].score > 0


def test_bm25_common_term_df_equals_n_has_positive_score():
    documents = [
        BM25Document(1, 1, "实验室第1条规则"),
        BM25Document(2, 1, "实验室第2条规则"),
        BM25Document(3, 2, "实验室第3条规则"),
    ]
    index = BM25Index(documents)

    hits = index.search("实验室")

    assert len(hits) == 3
    assert index.df["实验"] == index.N == 3
    assert all(hit.score > 0 for hit in hits)


def test_bm25_empty_boundaries_do_not_divide_by_zero():
    assert BM25Index([]).search("实验室") == []

    stopword_only = BM25Index(
        [
            BM25Document(1, 1, "的 了 在 请问 怎么"),
            BM25Document(2, 1, "的 是 和 什么 一下"),
        ]
    )
    assert stopword_only.avg_dl == 0
    assert stopword_only.search("实验室") == []

    index = BM25Index(
        [
            BM25Document(1, 1, "实验室开放时间"),
            BM25Document(2, 1, "设备借用规则"),
        ]
    )
    assert index.search("") == []
    assert index.search("   ") == []
    assert index.search("请问怎么") == []
    assert index.search("量子纠缠") == []


def test_bm25_equal_scores_sort_by_chunk_id_ascending():
    index = BM25Index(
        [
            BM25Document(9, 1, "实验室安全规则"),
            BM25Document(2, 1, "实验室安全规则"),
        ]
    )

    hits = index.search("实验室")

    assert [hit.chunk_id for hit in hits] == [2, 9]
    assert hits[0].score == pytest.approx(hits[1].score)
    assert hits[0].score > 0


def test_rrf_dual_path_rank2_beats_single_path_rank1():
    vector_hits = [
        _cand(1, 1, 0.90),
        _cand(2, 2, 0.80),
    ]
    bm25_hits = [
        _cand(3, 3, 7.0),
        _cand(2, 2, 5.0),
    ]

    fused = rrf_fuse(
        vector_hits,
        bm25_hits,
        k=60,
        top_k=5,
        max_chunks_per_document=2,
    )
    by_id = {item.chunk_id: item for item in fused}

    assert fused[0].chunk_id == 2
    assert by_id[2].rrf_score == pytest.approx(2 / 62)
    assert by_id[1].rrf_score == pytest.approx(1 / 61)
    assert by_id[3].rrf_score == pytest.approx(1 / 61)
    assert by_id[2].rrf_score > by_id[1].rrf_score
    assert by_id[2].rrf_score > by_id[3].rrf_score
    assert by_id[2].vector_score == pytest.approx(0.80)
    assert by_id[2].bm25_score == pytest.approx(5.0)


def test_rrf_single_path_duplicates_count_once():
    fused = rrf_fuse(
        [_cand(5, 1, 0.90), _cand(5, 1, 0.80), _cand(6, 1, 0.70)],
        [],
        k=60,
        top_k=5,
        max_chunks_per_document=2,
    )
    by_id = {item.chunk_id: item for item in fused}

    assert len(fused) == 2
    assert by_id[5].rrf_score == pytest.approx(1 / 61)
    assert by_id[6].rrf_score == pytest.approx(1 / 62)
    assert by_id[5].vector_score == pytest.approx(0.90)


def test_rrf_applies_document_limit_before_top_k():
    vector_hits = [
        _cand(101, 1, 0.90),
        _cand(102, 1, 0.89),
        _cand(103, 1, 0.88),
        _cand(104, 1, 0.87),
        _cand(105, 1, 0.86),
        _cand(201, 2, 0.80),
        _cand(301, 3, 0.70),
        _cand(202, 2, 0.60),
    ]

    fused = rrf_fuse(
        vector_hits,
        [],
        k=60,
        top_k=4,
        max_chunks_per_document=2,
    )

    assert [(item.chunk_id, item.document_id) for item in fused] == [
        (101, 1),
        (102, 1),
        (201, 2),
        (301, 3),
    ]


def test_rrf_raw_scores_and_empty_paths():
    vector_only = rrf_fuse([_cand(10, 1, 0.85)], [], top_k=5)
    assert len(vector_only) == 1
    assert vector_only[0].chunk_id == 10
    assert vector_only[0].vector_score == pytest.approx(0.85)
    assert vector_only[0].bm25_score is None
    assert vector_only[0].rrf_score == pytest.approx(1 / 61)

    bm25_only = rrf_fuse([], [_cand(20, 2, 4.2)], top_k=5)
    assert len(bm25_only) == 1
    assert bm25_only[0].chunk_id == 20
    assert bm25_only[0].vector_score is None
    assert bm25_only[0].bm25_score == pytest.approx(4.2)
    assert bm25_only[0].rrf_score == pytest.approx(1 / 61)

    assert rrf_fuse([], [], top_k=5) == []

    both_paths = rrf_fuse(
        [_cand(30, 3, 0.75)],
        [_cand(30, 3, 3.5)],
        top_k=5,
    )
    assert len(both_paths) == 1
    assert both_paths[0].vector_score == pytest.approx(0.75)
    assert both_paths[0].bm25_score == pytest.approx(3.5)
    assert both_paths[0].rrf_score == pytest.approx(2 / 61)


def test_rrf_invalid_parameters():
    with pytest.raises(KbRrfError):
        rrf_fuse([], [], k=0)
    with pytest.raises(KbRrfError):
        rrf_fuse([], [], max_chunks_per_document=0)
    assert rrf_fuse([_cand(1, 1, 0.9)], [], top_k=0) == []


def test_rrf_equal_scores_sort_by_chunk_id_ascending():
    fused = rrf_fuse(
        [_cand(8, 2, 0.9)],
        [_cand(3, 1, 5.0)],
        k=60,
        top_k=5,
    )

    assert [item.chunk_id for item in fused] == [3, 8]
    assert fused[0].rrf_score == pytest.approx(fused[1].rrf_score)
