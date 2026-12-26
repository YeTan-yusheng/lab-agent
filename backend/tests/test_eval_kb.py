import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings as app_settings
from scripts import eval_kb

BACKEND_DIR = Path(__file__).resolve().parents[1]
DATASET_PATH = BACKEND_DIR / "eval" / "kb_eval_dataset.json"
KB_DIR = BACKEND_DIR / "data" / "kb"


def _citations(
    sources: list[str],
    *,
    vector_score: float = 0.8,
    bm25_score: float = 1.2,
):
    return [
        SimpleNamespace(
            source_name=source,
            title=source,
            content=f"{source} 内容",
            snippet=f"{source} 片段",
            vector_score=vector_score,
            bm25_score=bm25_score,
        )
        for source in sources
    ]


def _search_result(
    sources: list[str],
    duration_ms: int = 10,
    *,
    degraded: bool = False,
    vector_score: float = 0.8,
    bm25_score: float = 1.2,
):
    return SimpleNamespace(
        results=_citations(
            sources,
            vector_score=vector_score,
            bm25_score=bm25_score,
        ),
        total=len(sources),
        duration_ms=duration_ms,
        degraded=degraded,
        retrieval_method="bm25_only" if degraded else "hybrid",
    )


def _answer_result(
    sources: list[str],
    *,
    has_answer: bool,
    answer_degraded: bool = False,
):
    return SimpleNamespace(
        question="",
        answer="基于知识库的回答" if has_answer else "没有找到知识库依据",
        has_answer=has_answer,
        citations=_citations(sources),
        answer_degraded=answer_degraded,
    )


def _case(
    case_id: str,
    *,
    question: str,
    answerable: bool,
    expected_sources: list[str],
):
    return eval_kb.EvalCase(
        id=case_id,
        category="测试",
        question=question,
        answerable=answerable,
        expected_sources=expected_sources,
    )


def _metric(report, *names):
    containers = []
    if isinstance(report, dict):
        if isinstance(report.get("metrics"), dict):
            containers.append(report["metrics"])
        containers.append(report)
    else:
        metrics = getattr(report, "metrics", None)
        if metrics is not None:
            containers.append(metrics)
        containers.append(report)

    for container in containers:
        for name in names:
            if isinstance(container, dict) and name in container:
                return container[name]
            if not isinstance(container, dict) and hasattr(container, name):
                return getattr(container, name)
    raise AssertionError(f"评测结果缺少指标 {names!r}: {report!r}")


def _failed_cases(report):
    if isinstance(report, dict):
        return report.get("failed_cases", [])
    return getattr(report, "failed_cases", [])


def _evaluate(
    monkeypatch,
    cases,
    search_by_question,
    *,
    with_llm: bool = False,
    answer_by_question=None,
    llm_client=None,
    top_k: int = 5,
):
    search_calls: list[dict] = []
    ask_calls: list[dict] = []

    def fake_search(db, query, **kwargs):
        search_calls.append({"db": db, "query": query, **kwargs})
        return search_by_question[query]

    def fake_ask(db, query, **kwargs):
        ask_calls.append({"db": db, "query": query, **kwargs})
        if answer_by_question is None:
            raise AssertionError(f"未预期调用 ask_kb: {query}")
        return answer_by_question[query]

    monkeypatch.setattr(eval_kb, "search_kb", fake_search)
    monkeypatch.setattr(eval_kb, "ask_kb", fake_ask)

    result = eval_kb.evaluate_cases(
        None,
        cases,
        embedding_service=SimpleNamespace(),
        vector_store=SimpleNamespace(),
        top_k=top_k,
        with_llm=with_llm,
        llm_client=llm_client,
        settings=app_settings,
    )
    return result, search_calls, ask_calls


def _write_dataset(path: Path, cases: list[dict]) -> Path:
    path.write_text(
        json.dumps(
            {
                "version": "1.0",
                "author": "test",
                "created_at": "2026-12-26",
                "description": "test dataset",
                "cases": cases,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _raw_case(
    case_id: str,
    *,
    answerable: bool = True,
    expected_sources: list[str] | None = None,
    question: str = "测试问题",
) -> dict:
    return {
        "id": case_id,
        "category": "测试",
        "question": question,
        "answerable": answerable,
        "expected_sources": expected_sources
        if expected_sources is not None
        else (["A.md"] if answerable else []),
    }


def test_real_eval_dataset_meets_contract():
    raw = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    cases = raw["cases"]

    assert 30 <= len(cases) <= 50
    unanswerable = [case for case in cases if not case["answerable"]]
    assert 5 <= len(unanswerable) <= 10

    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids))

    corpus_names = {
        path.name
        for path in list(KB_DIR.glob("*.md"))
        + list((KB_DIR / "documents").glob("*"))
        if path.is_file()
    }
    assert len(corpus_names) == 21

    for case in cases:
        if case["answerable"]:
            assert case["expected_sources"]
            assert set(case["expected_sources"]).issubset(corpus_names)
        else:
            assert case["expected_sources"] == []

    loaded = eval_kb.load_eval_dataset(str(DATASET_PATH))
    assert [case.id for case in loaded] == ids


def test_load_eval_dataset_rejects_duplicate_id(tmp_path):
    path = _write_dataset(
        tmp_path / "dup.json",
        [_raw_case("kb-same"), _raw_case("kb-same")],
    )

    with pytest.raises(ValueError, match="重复"):
        eval_kb.load_eval_dataset(path)


def test_load_eval_dataset_rejects_invalid_expected_sources(tmp_path):
    missing_source = _write_dataset(
        tmp_path / "missing.json",
        [_raw_case("kb-1", answerable=True, expected_sources=[])],
    )
    with pytest.raises(ValueError, match="expected_sources"):
        eval_kb.load_eval_dataset(missing_source)

    extra_source = _write_dataset(
        tmp_path / "extra.json",
        [_raw_case("kb-2", answerable=False, expected_sources=["A.md"])],
    )
    with pytest.raises(ValueError, match="expected_sources"):
        eval_kb.load_eval_dataset(extra_source)


def test_load_eval_dataset_rejects_blank_id_and_question(tmp_path):
    blank_id = _write_dataset(
        tmp_path / "blank_id.json",
        [_raw_case("   ")],
    )
    with pytest.raises(ValueError, match="ID"):
        eval_kb.load_eval_dataset(blank_id)

    blank_question = _write_dataset(
        tmp_path / "blank_question.json",
        [_raw_case("kb-1", question="   ")],
    )
    with pytest.raises(ValueError, match="问题"):
        eval_kb.load_eval_dataset(blank_question)


def test_recall_mrr_and_citation_accuracy_formulas(monkeypatch):
    cases = [
        _case(
            "kb-1",
            question="问题一",
            answerable=True,
            expected_sources=["A.md", "B.md"],
        ),
        _case(
            "kb-2",
            question="问题二",
            answerable=True,
            expected_sources=["C.md"],
        ),
    ]
    search = {
        "问题一": _search_result(["A.md", "X.md"], duration_ms=10),
        "问题二": _search_result(["X.md", "Y.md", "C.md"], duration_ms=20),
    }

    result, _, _ = _evaluate(monkeypatch, cases, search)

    assert _metric(result, "recall_at_5") == pytest.approx(1.0)
    assert _metric(result, "mrr") == pytest.approx((1.0 + 1 / 3) / 2)
    assert _metric(
        result, "citation_accuracy", "citation_precision", "precision"
    ) == pytest.approx(0.5)


def test_recall_at_5_multi_source_or_semantics_and_top1_citation(monkeypatch):
    expected = ["A.md", "B.md", "C.md", "D.md", "E.md", "F.md"]
    cases = [
        _case(
            "kb-multi-1",
            question="多来源问题一",
            answerable=True,
            expected_sources=expected,
        ),
        _case(
            "kb-multi-2",
            question="多来源问题二",
            answerable=True,
            expected_sources=expected,
        ),
    ]
    search = {
        "多来源问题一": _search_result(
            ["A.md", "X.md", "Y.md", "Z.md", "W.md"], duration_ms=10
        ),
        "多来源问题二": _search_result(
            ["X.md", "A.md", "B.md", "Y.md", "Z.md"], duration_ms=20
        ),
    }

    result, _, _ = _evaluate(monkeypatch, cases, search)

    assert _metric(result, "recall_at_5") == pytest.approx(1.0)
    assert _metric(result, "mrr") == pytest.approx((1.0 + 0.5) / 2)
    assert _metric(
        result, "citation_accuracy", "citation_precision", "precision"
    ) == pytest.approx(0.5)


def test_denominator_isolation_between_answerable_and_unanswerable(monkeypatch):
    cases = [
        _case(
            "kb-a1",
            question="可回答一",
            answerable=True,
            expected_sources=["A.md"],
        ),
        _case(
            "kb-a2",
            question="可回答二",
            answerable=True,
            expected_sources=["B.md"],
        ),
        _case(
            "kb-u1",
            question="无答案一",
            answerable=False,
            expected_sources=[],
        ),
        _case(
            "kb-u2",
            question="无答案二",
            answerable=False,
            expected_sources=[],
        ),
    ]
    search = {
        "可回答一": _search_result(["A.md"], duration_ms=10),
        "可回答二": _search_result(["X.md", "B.md"], duration_ms=20),
        "无答案一": _search_result([], duration_ms=5),
        "无答案二": _search_result([], duration_ms=6),
    }

    result, _, _ = _evaluate(monkeypatch, cases, search)

    assert _metric(result, "recall_at_5") == pytest.approx(1.0)
    assert _metric(result, "mrr") == pytest.approx(0.75)
    assert _metric(
        result, "citation_accuracy", "citation_precision", "precision"
    ) == pytest.approx(0.5)
    assert _metric(
        result, "no_answer_accuracy", "not_answerable_accuracy"
    ) == pytest.approx(1.0)
    assert result["total_cases"] == 4
    assert result["answerable_cases"] == 2
    assert result["unanswerable_cases"] == 2


def test_no_answer_accuracy_counts_only_unanswerable_cases(monkeypatch):
    cases = [
        _case(
            "kb-a1",
            question="可回答问题",
            answerable=True,
            expected_sources=["A.md"],
        ),
        _case(
            "kb-u1",
            question="无答案正确",
            answerable=False,
            expected_sources=[],
        ),
        _case(
            "kb-u2",
            question="无答案误召回",
            answerable=False,
            expected_sources=[],
        ),
    ]
    search = {
        "可回答问题": _search_result(["A.md"], duration_ms=10),
        "无答案正确": _search_result([], duration_ms=5),
        "无答案误召回": _search_result(["A.md"], duration_ms=5),
    }

    result, _, _ = _evaluate(monkeypatch, cases, search)

    assert _metric(result, "recall_at_5") == pytest.approx(1.0)
    assert _metric(result, "mrr") == pytest.approx(1.0)
    assert _metric(
        result, "citation_accuracy", "citation_precision", "precision"
    ) == pytest.approx(1.0)
    assert _metric(
        result, "no_answer_accuracy", "not_answerable_accuracy"
    ) == pytest.approx(0.5)


def test_p95_latency_is_95th_percentile_of_latencies(monkeypatch):
    cases = []
    search = {}
    for index in range(1, 21):
        question = f"延迟问题{index}"
        cases.append(
            _case(
                f"kb-lat-{index}",
                question=question,
                answerable=True,
                expected_sources=["A.md"],
            )
        )
        search[question] = _search_result(["A.md"], duration_ms=index)

    result, _, _ = _evaluate(monkeypatch, cases, search)

    assert _metric(result, "p95_latency_ms", "p95_latency") == pytest.approx(19.0)


def test_with_llm_branch_uses_answer_citations_and_does_not_swallow_llm(
    monkeypatch,
):
    cases = [
        _case(
            "kb-a1",
            question="可回答问题",
            answerable=True,
            expected_sources=["A.md"],
        ),
        _case(
            "kb-u1",
            question="无答案问题",
            answerable=False,
            expected_sources=[],
        ),
    ]
    search = {
        "可回答问题": _search_result(["A.md"], duration_ms=10),
        "无答案问题": _search_result([], duration_ms=5),
    }
    answer = {
        "可回答问题": _answer_result(["X.md"], has_answer=True),
        "无答案问题": _answer_result([], has_answer=False),
    }

    without_llm, _, ask_calls = _evaluate(
        monkeypatch, cases, search, with_llm=False
    )
    assert ask_calls == []
    assert _metric(
        without_llm, "citation_accuracy", "citation_precision", "precision"
    ) == pytest.approx(1.0)

    with_llm, _, ask_calls = _evaluate(
        monkeypatch,
        cases,
        search,
        with_llm=True,
        answer_by_question=answer,
        llm_client=object(),
    )
    assert len(ask_calls) == 2
    assert _metric(with_llm, "recall_at_5") == pytest.approx(1.0)
    assert _metric(with_llm, "mrr") == pytest.approx(1.0)
    assert _metric(
        with_llm, "citation_accuracy", "citation_precision", "precision"
    ) == pytest.approx(0.0)
    assert _metric(
        with_llm, "no_answer_accuracy", "not_answerable_accuracy"
    ) == pytest.approx(1.0)

    with_llm_none, _, ask_calls = _evaluate(
        monkeypatch,
        cases,
        search,
        with_llm=True,
        answer_by_question=answer,
        llm_client=None,
    )
    assert len(ask_calls) == 2
    assert _metric(
        with_llm_none, "citation_accuracy", "citation_precision", "precision"
    ) == pytest.approx(0.0)

    answer_no = {
        "可回答问题": _answer_result(["A.md"], has_answer=False),
        "无答案问题": _answer_result([], has_answer=False),
    }
    with_no_answer_flag, _, _ = _evaluate(
        monkeypatch,
        cases,
        search,
        with_llm=True,
        answer_by_question=answer_no,
        llm_client=object(),
    )
    assert _metric(
        with_no_answer_flag, "citation_accuracy", "citation_precision", "precision"
    ) == pytest.approx(0.0)


def test_evaluate_cases_empty_list_does_not_load_dataset(monkeypatch):
    called = []

    def fail_load(path):
        called.append(path)
        raise AssertionError("不应读取磁盘数据集")

    monkeypatch.setattr(eval_kb, "load_eval_dataset", fail_load)
    fake_settings = SimpleNamespace(
        kb_eval_dataset_path=str(DATASET_PATH),
        embedding_backend="fake_embedding",
        embedding_model="fake-embedding-model",
        chroma_collection_name="kb_test_collection",
        kb_search_top_k=5,
        kb_vector_top_k=10,
        kb_bm25_top_k=10,
        kb_rrf_k=60,
        kb_max_chunks_per_document=2,
        kb_vector_min_score=0.35,
        kb_bm25_min_score=0.0,
    )

    result = eval_kb.evaluate_cases(
        None,
        [],
        embedding_service=None,
        vector_store=None,
        top_k=3,
        settings=fake_settings,
    )

    assert called == []
    assert result["total_cases"] == 0
    assert result["answerable_cases"] == 0
    assert result["unanswerable_cases"] == 0
    assert result["degraded_count"] == 0
    assert result["failed_cases"] == []
    assert result["passed"] is False
    assert result["config"]["embedding_backend"] == "fake_embedding"
    assert result["config"]["embedding_model"] == "fake-embedding-model"
    assert result["config"]["chroma_collection_name"] == "kb_test_collection"
    assert result["config"]["kb_max_chunks_per_document"] == 2
    assert result["config"]["top_k"] == 3
    assert result["config"]["with_llm"] is False
    assert result["config"]["dataset"].endswith("kb_eval_dataset.json")
    empty_stats = {"min": None, "median": None, "max": None}
    assert result["top1_score_stats"] == {
        "answerable": {
            "vector_score": empty_stats,
            "bm25_score": empty_stats,
        },
        "unanswerable": {
            "vector_score": empty_stats,
            "bm25_score": empty_stats,
        },
    }


def test_top1_score_stats_min_median_max_by_group(monkeypatch):
    cases = [
        _case(
            "kb-a1",
            question="统计可回答一",
            answerable=True,
            expected_sources=["A.md"],
        ),
        _case(
            "kb-a2",
            question="统计可回答二",
            answerable=True,
            expected_sources=["B.md"],
        ),
        _case(
            "kb-u1",
            question="统计无答案一",
            answerable=False,
            expected_sources=[],
        ),
        _case(
            "kb-u2",
            question="统计无答案二",
            answerable=False,
            expected_sources=[],
        ),
    ]
    search = {
        "统计可回答一": _search_result(
            ["A.md"], vector_score=0.9, bm25_score=2.0
        ),
        "统计可回答二": _search_result(
            ["B.md"], vector_score=0.5, bm25_score=4.0
        ),
        "统计无答案一": _search_result([]),
        "统计无答案二": _search_result(
            ["X.md"], vector_score=0.2, bm25_score=0.4
        ),
    }

    result, _, _ = _evaluate(monkeypatch, cases, search)

    stats = result["top1_score_stats"]
    assert stats["answerable"]["vector_score"] == {
        "min": pytest.approx(0.5),
        "median": pytest.approx(0.7),
        "max": pytest.approx(0.9),
    }
    assert stats["answerable"]["bm25_score"] == {
        "min": pytest.approx(2.0),
        "median": pytest.approx(3.0),
        "max": pytest.approx(4.0),
    }
    assert stats["unanswerable"]["vector_score"] == {
        "min": pytest.approx(0.0),
        "median": pytest.approx(0.1),
        "max": pytest.approx(0.2),
    }
    assert stats["unanswerable"]["bm25_score"] == {
        "min": pytest.approx(0.0),
        "median": pytest.approx(0.2),
        "max": pytest.approx(0.4),
    }

    report = eval_kb.format_markdown_report(result)
    assert "Top-1 分数统计" in report
    assert "可回答题" in report
    assert "无答案题" in report
    assert "vector_score" in report
    assert "bm25_score" in report
    assert "0.7000" in report
    assert "3.0000" in report
    assert "0.1000" in report
    assert "0.2000" in report


def test_degraded_count_and_report_display(monkeypatch):
    cases = [
        _case(
            "kb-d1",
            question="降级问题一",
            answerable=True,
            expected_sources=["A.md"],
        ),
        _case(
            "kb-d2",
            question="降级问题二",
            answerable=True,
            expected_sources=["B.md"],
        ),
        _case(
            "kb-d3",
            question="降级问题三",
            answerable=True,
            expected_sources=["C.md"],
        ),
    ]
    search = {
        "降级问题一": _search_result(["A.md"], duration_ms=10, degraded=False),
        "降级问题二": _search_result(["B.md"], duration_ms=10, degraded=True),
        "降级问题三": _search_result(["C.md"], duration_ms=10, degraded=False),
    }
    answer = {
        "降级问题一": _answer_result(
            ["A.md"], has_answer=True, answer_degraded=True
        ),
        "降级问题二": _answer_result(
            ["B.md"], has_answer=True, answer_degraded=False
        ),
        "降级问题三": _answer_result(
            ["C.md"], has_answer=True, answer_degraded=False
        ),
    }

    result, _, _ = _evaluate(
        monkeypatch,
        cases,
        search,
        with_llm=True,
        answer_by_question=answer,
        llm_client=object(),
    )

    assert result["total_cases"] == 3
    assert result["answerable_cases"] == 3
    assert result["unanswerable_cases"] == 0
    assert result["degraded_count"] == 2

    report = eval_kb.format_markdown_report(result)
    assert "降级用例：2" in report
    assert '"embedding_backend"' in report
    assert '"embedding_model"' in report


def test_markdown_report_contains_metrics_and_failed_cases(monkeypatch):
    cases = [
        _case(
            "kb-fail",
            question="失败问题",
            answerable=True,
            expected_sources=["A.md", "B.md"],
        )
    ]
    search = {"失败问题": _search_result(["X.md"], duration_ms=12)}

    result, _, _ = _evaluate(monkeypatch, cases, search)

    failed = _failed_cases(result)
    assert len(failed) == 1
    assert failed[0].case_id == "kb-fail"
    assert failed[0].expected_sources == ["A.md", "B.md"]
    assert failed[0].duration_ms == pytest.approx(12.0)
    assert failed[0].not_answerable_accuracy is None
    assert failed[0].actual_source == "X.md"

    report = eval_kb.format_markdown_report(result)

    assert isinstance(report, str)
    assert "Recall@5" in report
    assert "MRR" in report
    assert "引用正确率" in report
    assert "无答案准确率" in report
    assert "P95" in report
    assert "kb-fail" in report
    assert "失败问题" in report
    assert "A.md" in report
    assert '"embedding_model"' in report
    assert '"kb_max_chunks_per_document"' in report


def test_script_has_main_entrypoint():
    source = (BACKEND_DIR / "scripts" / "eval_kb.py").read_text(encoding="utf-8")
    assert 'if __name__ == "__main__":' in source


def _patch_main(monkeypatch, tmp_path, result):
    output_dir = tmp_path / "reports"
    fake_settings = SimpleNamespace(
        database_url="sqlite://",
        test_database_url="sqlite://",
        kb_eval_dataset_path=str(DATASET_PATH),
        kb_search_top_k=5,
        kb_vector_top_k=10,
        kb_bm25_top_k=10,
        kb_rrf_k=60,
        kb_max_chunks_per_document=2,
        embedding_backend="fake_embedding",
        embedding_model="fake-embedding-model",
        chroma_collection_name="kb_test_collection",
        kb_eval_output_dir=str(output_dir),
        kb_vector_min_score=0.35,
        kb_bm25_min_score=0.0,
    )
    monkeypatch.setattr(eval_kb, "settings", fake_settings)
    monkeypatch.setattr(eval_kb, "load_eval_dataset", lambda path: [])
    monkeypatch.setattr(
        eval_kb, "init_kb_index", lambda settings: (object(), object())
    )
    monkeypatch.setattr(eval_kb, "evaluate_cases", lambda **kwargs: result)
    monkeypatch.setattr(
        eval_kb, "format_markdown_report", lambda report: "# mock eval report\n"
    )
    return output_dir


def _summary(passed: bool):
    value = 1.0 if passed else 0.5
    return {
        "total_cases": 1,
        "answerable_cases": 1,
        "unanswerable_cases": 0,
        "degraded_count": 0,
        "recall_at_5": value,
        "mrr": value,
        "citation_accuracy": value,
        "no_answer_accuracy": value,
        "p95_latency_ms": 10.0,
        "passed": passed,
        "config": {
            "embedding_backend": "fake_embedding",
            "embedding_model": "fake-embedding-model",
            "chroma_collection_name": "kb_test_collection",
            "kb_max_chunks_per_document": 2,
            "top_k": 5,
            "with_llm": False,
            "dataset": str(DATASET_PATH),
        },
        "failed_cases": (
            []
            if passed
            else [
                SimpleNamespace(
                    case_id="kb-fail",
                    question="失败问题",
                    expected_sources=["A.md"],
                    actual_source="X.md",
                    recall_at_5=0.0,
                    mrr=0.0,
                    precision=0.0,
                    not_answerable_accuracy=None,
                    duration_ms=10.0,
                    vector_score=0.5,
                    bm25_score=1.0,
                )
            ]
        ),
    }


def test_main_fail_on_threshold_exit_code_and_dual_report_output(
    monkeypatch, tmp_path
):
    failing = _summary(False)
    output_dir = _patch_main(monkeypatch, tmp_path, failing)

    code_without_flag = eval_kb.main(
        [
            "--target",
            "test",
            "--dataset",
            str(DATASET_PATH),
            "--output-dir",
            str(output_dir),
        ]
    )
    assert code_without_flag == 0
    markdown_files = list(output_dir.glob("*.md"))
    json_files = list(output_dir.glob("*.json"))
    assert markdown_files
    assert json_files
    assert "# mock eval report" in markdown_files[0].read_text(encoding="utf-8")
    json_report = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert json_report["passed"] is False
    assert json_report["recall_at_5"] == 0.5
    assert json_report["failed_cases"][0]["case_id"] == "kb-fail"

    code_with_flag = eval_kb.main(
        [
            "--target",
            "test",
            "--dataset",
            str(DATASET_PATH),
            "--output-dir",
            str(output_dir),
            "--fail-on-threshold",
        ]
    )
    assert code_with_flag == 1

    passing = _summary(True)
    _patch_main(monkeypatch, tmp_path, passing)
    code_passing = eval_kb.main(
        [
            "--target",
            "test",
            "--dataset",
            str(DATASET_PATH),
            "--output-dir",
            str(output_dir),
            "--fail-on-threshold",
        ]
    )
    assert code_passing == 0
