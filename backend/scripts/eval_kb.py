import argparse
import json
import math
import statistics
import sys
from pathlib import Path

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import BASE_DIR, settings
from app.services.kb_embedding import EmbeddingService
from app.services.kb_index_service import ChromaVectorStore, init_kb_index
from app.services.kb_retrieval_service import search_kb
from app.services.kb_answer_service import ask_kb


class EvalCase(BaseModel):
    id: str
    category: str
    question: str
    answerable: bool
    expected_sources: list[str] = Field(default_factory=list)


class EvalDataset(BaseModel):
    version: str
    author: str
    created_at: str
    description: str
    cases: list[EvalCase]


class EvalFailedResult(BaseModel):
    case_id: str
    question: str
    recall_at_5: float | None = None
    mrr: float | None = None
    precision: float | None = None
    not_answerable_accuracy: float | None = None
    duration_ms: float | None = None
    vector_score: float
    bm25_score: float
    expected_sources: list[str] = Field(default_factory=list)
    actual_source: str | None = None


def _resolve_path(value: str | Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else BASE_DIR / path


def load_eval_dataset(path: str | Path) -> list[EvalCase]:
    """加载评估数据集并校验核心契约"""
    dataset_path = _resolve_path(str(path))
    with open(dataset_path, "r", encoding="utf-8") as f:
        raw_data = json.load(f)
    eval_dataset = EvalDataset.model_validate(raw_data)

    seen_ids: set[str] = set()
    for case in eval_dataset.cases:
        case_id = (case.id or "").strip()
        if not case_id:
            raise ValueError("评估数据集存在空案例ID")
        if case_id in seen_ids:
            raise ValueError(f"评估数据集中的案例ID重复: {case.id}")
        seen_ids.add(case_id)
        if not (case.question or "").strip():
            raise ValueError(f"案例 {case_id} 的问题不能为空")
        if case.answerable and not case.expected_sources:
            raise ValueError(f"可回答案例 {case_id} 缺少 expected_sources")
        if not case.answerable and case.expected_sources:
            raise ValueError(f"无答案案例 {case_id} 不应包含 expected_sources")
    return list(eval_dataset.cases)


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(0.95 * len(ordered)))
    return float(ordered[rank - 1])


def _first_scores(search_result) -> tuple[float, float]:
    if not search_result.results:
        return 0.0, 0.0
    first = search_result.results[0]
    return float(getattr(first, "vector_score", 0.0) or 0.0), float(
        getattr(first, "bm25_score", 0.0) or 0.0
    )


def _score_stats(values: list[float]) -> dict:
    if not values:
        return {"min": None, "median": None, "max": None}
    return {
        "min": float(min(values)),
        "median": float(statistics.median(values)),
        "max": float(max(values)),
    }


def _top1_score_stats(
    answerable_vector: list[float],
    answerable_bm25: list[float],
    unanswerable_vector: list[float],
    unanswerable_bm25: list[float],
) -> dict:
    return {
        "answerable": {
            "vector_score": _score_stats(answerable_vector),
            "bm25_score": _score_stats(answerable_bm25),
        },
        "unanswerable": {
            "vector_score": _score_stats(unanswerable_vector),
            "bm25_score": _score_stats(unanswerable_bm25),
        },
    }


def _build_config(
    *,
    settings_obj,
    dataset_path: str | Path | None,
    top_k: int,
    with_llm: bool,
) -> dict:
    resolved_dataset = (
        str(_resolve_path(dataset_path)) if dataset_path is not None else None
    )
    return {
        "dataset": resolved_dataset,
        "top_k": top_k,
        "with_llm": with_llm,
        "embedding_backend": getattr(settings_obj, "embedding_backend", None),
        "embedding_model": getattr(settings_obj, "embedding_model", None),
        "chroma_collection_name": getattr(settings_obj, "chroma_collection_name", None),
        "kb_search_top_k": getattr(settings_obj, "kb_search_top_k", None),
        "kb_vector_top_k": getattr(settings_obj, "kb_vector_top_k", None),
        "kb_bm25_top_k": getattr(settings_obj, "kb_bm25_top_k", None),
        "kb_rrf_k": getattr(settings_obj, "kb_rrf_k", None),
        "kb_max_chunks_per_document": getattr(
            settings_obj, "kb_max_chunks_per_document", None
        ),
        "kb_vector_min_score": getattr(settings_obj, "kb_vector_min_score", None),
        "kb_bm25_min_score": getattr(settings_obj, "kb_bm25_min_score", None),
    }


def evaluate_cases(
    db: Session,
    cases: list[EvalCase] | None = None,
    *,
    embedding_service: EmbeddingService | None,
    vector_store: ChromaVectorStore | None,
    top_k: int = 5,
    with_llm: bool = False,
    llm_client=None,
    settings=settings,
    dataset_path: str | None = None,
) -> dict:
    """评估案例"""
    if cases is None:
        cases = load_eval_dataset(settings.kb_eval_dataset_path)
    effective_dataset = (
        dataset_path
        if dataset_path is not None
        else getattr(settings, "kb_eval_dataset_path", None)
    )
    config = _build_config(
        settings_obj=settings,
        dataset_path=effective_dataset,
        top_k=top_k,
        with_llm=with_llm,
    )
    if not cases:
        return {
            "total_cases": 0,
            "answerable_cases": 0,
            "unanswerable_cases": 0,
            "degraded_count": 0,
            "recall_at_5": 0.0,
            "mrr": 0.0,
            "citation_accuracy": 0.0,
            "no_answer_accuracy": 0.0,
            "p95_latency_ms": 0.0,
            "top1_score_stats": _top1_score_stats([], [], [], []),
            "failed_cases": [],
            "config": config,
            "passed": False,
        }

    failed_cases: list[EvalFailedResult] = []
    answerable_recalls: list[float] = []
    answerable_mrrs: list[float] = []
    answerable_citations: list[float] = []
    unanswerable_accuracies: list[float] = []
    latencies: list[float] = []
    degraded_count = 0
    answerable_top1_vector: list[float] = []
    answerable_top1_bm25: list[float] = []
    unanswerable_top1_vector: list[float] = []
    unanswerable_top1_bm25: list[float] = []

    use_llm = with_llm
    for case in cases:
        search_result = search_kb(
            db,
            case.question,
            vector_store=vector_store,
            embedding_service=embedding_service,
            top_k=top_k,
            settings=settings,
        )
        kb_search_sources = [res.source_name for res in search_result.results]
        latencies.append(float(search_result.duration_ms))
        vector_score, bm25_score = _first_scores(search_result)
        if case.answerable:
            answerable_top1_vector.append(vector_score)
            answerable_top1_bm25.append(bm25_score)
        else:
            unanswerable_top1_vector.append(vector_score)
            unanswerable_top1_bm25.append(bm25_score)

        answer = None
        llm_answer_sources: list[str] = []
        if use_llm:
            answer = ask_kb(
                db,
                case.question,
                vector_store=vector_store,
                embedding_service=embedding_service,
                top_k=top_k,
                settings=settings,
                llm_client=llm_client,
            )
            llm_answer_sources = [res.source_name for res in answer.citations]

        case_degraded = bool(getattr(search_result, "degraded", False))
        if use_llm and answer is not None:
            case_degraded = case_degraded or bool(
                getattr(answer, "answer_degraded", False)
            )
        if case_degraded:
            degraded_count += 1

        expected_sources = set(case.expected_sources)
        actual_source_text = ", ".join(dict.fromkeys(kb_search_sources))
        if case.answerable:
            retrieved_top5 = kb_search_sources[:5]
            recall_at_5 = (
                1.0
                if any(source in expected_sources for source in retrieved_top5)
                else 0.0
            )
            mrr = 0.0
            for index, source in enumerate(kb_search_sources, start=1):
                if source in expected_sources:
                    mrr = 1.0 / index
                    break

            if use_llm:
                has_answer = bool(getattr(answer, "has_answer", False))
                citation_accuracy = (
                    1.0
                    if (
                        has_answer
                        and llm_answer_sources
                        and any(
                            source in expected_sources for source in llm_answer_sources
                        )
                    )
                    else 0.0
                )
            else:
                citation_accuracy = (
                    1.0
                    if kb_search_sources and kb_search_sources[0] in expected_sources
                    else 0.0
                )

            answerable_recalls.append(recall_at_5)
            answerable_mrrs.append(mrr)
            answerable_citations.append(citation_accuracy)

            if recall_at_5 < 0.8 or mrr < 0.6 or citation_accuracy < 0.8:
                failed_cases.append(
                    EvalFailedResult(
                        case_id=case.id,
                        question=case.question,
                        recall_at_5=recall_at_5,
                        mrr=mrr,
                        precision=citation_accuracy,
                        not_answerable_accuracy=None,
                        duration_ms=float(search_result.duration_ms),
                        vector_score=vector_score,
                        bm25_score=bm25_score,
                        expected_sources=list(case.expected_sources),
                        actual_source=actual_source_text,
                    )
                )
        else:
            if use_llm:
                no_answer_correct = (
                    not getattr(answer, "has_answer", False) or not answer.citations
                )
            else:
                no_answer_correct = len(search_result.results) == 0
            accuracy = 1.0 if no_answer_correct else 0.0
            unanswerable_accuracies.append(accuracy)

            if not no_answer_correct:
                failed_cases.append(
                    EvalFailedResult(
                        case_id=case.id,
                        question=case.question,
                        recall_at_5=None,
                        mrr=None,
                        precision=None,
                        not_answerable_accuracy=accuracy,
                        duration_ms=float(search_result.duration_ms),
                        vector_score=vector_score,
                        bm25_score=bm25_score,
                        expected_sources=[],
                        actual_source=actual_source_text,
                    )
                )

    recall_at_5 = (
        sum(answerable_recalls) / len(answerable_recalls) if answerable_recalls else 0.0
    )
    mrr = sum(answerable_mrrs) / len(answerable_mrrs) if answerable_mrrs else 0.0
    citation_accuracy = (
        sum(answerable_citations) / len(answerable_citations)
        if answerable_citations
        else 0.0
    )
    no_answer_accuracy = (
        sum(unanswerable_accuracies) / len(unanswerable_accuracies)
        if unanswerable_accuracies
        else 0.0
    )
    p95_latency_ms = _p95(latencies)
    passed = (
        recall_at_5 >= 0.8
        and mrr >= 0.6
        and citation_accuracy >= 0.8
        and no_answer_accuracy >= 0.8
    )
    return {
        "total_cases": len(cases),
        "answerable_cases": len(answerable_recalls),
        "unanswerable_cases": len(unanswerable_accuracies),
        "degraded_count": degraded_count,
        "recall_at_5": recall_at_5,
        "mrr": mrr,
        "citation_accuracy": citation_accuracy,
        "no_answer_accuracy": no_answer_accuracy,
        "p95_latency_ms": p95_latency_ms,
        "top1_score_stats": _top1_score_stats(
            answerable_top1_vector,
            answerable_top1_bm25,
            unanswerable_top1_vector,
            unanswerable_top1_bm25,
        ),
        "failed_cases": failed_cases,
        "config": config,
        "passed": passed,
    }


def _fmt_number(value, digits: int = 2) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def format_markdown_report(report: dict) -> str:
    """格式化评估报告为 Markdown"""
    if isinstance(report, dict):
        metrics = report.get("metrics", report)
        failed_cases = report.get("failed_cases", [])
        config = report.get("config", {})
        counts = report
    else:
        metrics = getattr(report, "metrics", {})
        failed_cases = getattr(report, "failed_cases", [])
        config = getattr(report, "config", {})
        counts = report

    def _value(source, *names):
        for name in names:
            if isinstance(source, dict) and name in source:
                return source[name]
            if not isinstance(source, dict) and hasattr(source, name):
                return getattr(source, name)
        return None

    recall_at_5 = _value(metrics, "recall_at_5")
    mrr = _value(metrics, "mrr")
    citation_accuracy = _value(metrics, "citation_accuracy", "precision")
    no_answer_accuracy = _value(
        metrics, "no_answer_accuracy", "not_answerable_accuracy"
    )
    p95_latency_ms = _value(metrics, "p95_latency_ms", "p95_latency")
    passed = _value(report, "passed")
    if passed is None:
        passed = (
            (recall_at_5 or 0) >= 0.8
            and (mrr or 0) >= 0.6
            and (citation_accuracy or 0) >= 0.8
            and (no_answer_accuracy or 0) >= 0.8
        )
    total_cases = _value(counts, "total_cases")
    answerable_cases = _value(counts, "answerable_cases")
    unanswerable_cases = _value(counts, "unanswerable_cases")
    degraded_count = _value(counts, "degraded_count")

    lines = ["# 知识库评估报告", ""]
    lines += ["## 评测指标", ""]
    lines.append(f"- Recall@5：{_fmt_number(recall_at_5)}（目标 ≥ 0.80）")
    lines.append(f"- MRR：{_fmt_number(mrr)}（目标 ≥ 0.60）")
    lines.append(f"- 引用正确率：{_fmt_number(citation_accuracy)}（目标 ≥ 0.80）")
    lines.append(f"- 无答案准确率：{_fmt_number(no_answer_accuracy)}（目标 ≥ 0.80）")
    lines.append(f"- P95 延迟：{_fmt_number(p95_latency_ms)} ms")
    lines.append(
        f"- 用例总数：{total_cases if total_cases is not None else '-'}"
        f"（可回答：{answerable_cases if answerable_cases is not None else '-'} / "
        f"无答案：{unanswerable_cases if unanswerable_cases is not None else '-'}），"
        f"降级用例：{degraded_count if degraded_count is not None else '-'}"
    )
    lines.append(f"- 达标判定：{'通过' if passed else '未通过'}")
    lines.append("")

    lines += ["## 配置快照", ""]
    lines.append("```json")
    lines.append(json.dumps(config, ensure_ascii=False, indent=2))
    lines.append("```")
    lines.append("")

    top1_stats = _value(report, "top1_score_stats") or {}

    def _group_stats(group_key: str):
        if isinstance(top1_stats, dict):
            return top1_stats.get(group_key, {}) or {}
        return getattr(top1_stats, group_key, {}) or {}

    def _metric_stats(group, metric_key: str):
        if isinstance(group, dict):
            return group.get(metric_key, {}) or {}
        return getattr(group, metric_key, {}) or {}

    def _stat_value(stats, stat_key: str):
        if isinstance(stats, dict):
            return stats.get(stat_key)
        return getattr(stats, stat_key, None)

    lines += ["## Top-1 分数统计", ""]
    lines.append("| 分组 | 指标 | min | median | max |")
    lines.append("| --- | --- | --- | --- | --- |")
    for group_key, group_label in (
        ("answerable", "可回答题"),
        ("unanswerable", "无答案题"),
    ):
        group = _group_stats(group_key)
        for metric_key in ("vector_score", "bm25_score"):
            metric_stats = _metric_stats(group, metric_key)
            lines.append(
                f"| {group_label} | {metric_key} | "
                f"{_fmt_number(_stat_value(metric_stats, 'min'), 4)} | "
                f"{_fmt_number(_stat_value(metric_stats, 'median'), 4)} | "
                f"{_fmt_number(_stat_value(metric_stats, 'max'), 4)} |"
            )
    lines.append("")

    lines += ["## 失败样例表", ""]
    lines.append(
        "| 案例ID | 问题 | 期望来源 | 实际来源 | Recall@5 | MRR | Precision | Accuracy | VectorScore | BM25Score | Duration(ms) |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for failed_case in failed_cases:
        expected = getattr(failed_case, "expected_sources", None)
        if isinstance(expected, (list, tuple)):
            expected_text = ", ".join(expected)
        else:
            expected_text = expected or ""
        lines.append(
            f"| {failed_case.case_id} | {failed_case.question} | "
            f"{expected_text} | {failed_case.actual_source} | "
            f"{_fmt_number(failed_case.recall_at_5)} | "
            f"{_fmt_number(failed_case.mrr)} | "
            f"{_fmt_number(failed_case.precision)} | "
            f"{_fmt_number(failed_case.not_answerable_accuracy)} | "
            f"{_fmt_number(failed_case.vector_score)} | "
            f"{_fmt_number(failed_case.bm25_score)} | "
            f"{_fmt_number(failed_case.duration_ms)} |"
        )
    lines.append("")
    return "\n".join(lines)


def _to_jsonable(value):
    if isinstance(value, BaseModel):
        return value.model_dump()
    if isinstance(value, dict):
        return {key: _to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(item) for item in value]
    if hasattr(value, "model_dump"):
        return _to_jsonable(value.model_dump())
    if hasattr(value, "__dict__"):
        return {
            key: _to_jsonable(item)
            for key, item in vars(value).items()
            if not key.startswith("_")
        }
    return value


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="检索评测")
    parser.add_argument(
        "--target",
        choices=("test", "main"),
        default="test",
        help="写入测试库或主库，默认 test",
    )
    parser.add_argument(
        "--dataset",
        type=str,
        default=settings.kb_eval_dataset_path,
        help="评测数据集路径，默认 kb_eval_dataset.json",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=settings.kb_search_top_k,
        help="检索 top k，默认 5",
    )
    parser.add_argument(
        "--with-llm",
        action="store_true",
        default=False,
        help="是否使用 LLM 回答问题，默认 False",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=settings.kb_eval_output_dir,
        help="评测报告输出目录，默认 eval/kb_eval_reports",
    )
    parser.add_argument(
        "--fail-on-threshold",
        action="store_true",
        default=False,
        help="未达门禁返回退出码 1，默认 False",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)

    target_url = (
        settings.database_url if args.target == "main" else settings.test_database_url
    )
    if not target_url:
        print("DATABASE_URL 或 TEST_DATABASE_URL 未配置", file=sys.stderr)
        return 2

    dataset_path = _resolve_path(args.dataset)
    output_dir = _resolve_path(args.output_dir)

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    try:
        engine = create_engine(target_url)
    except Exception as exc:
        print(f"数据库连接配置错误: {exc}", file=sys.stderr)
        return 2

    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    try:
        with SessionLocal() as db:
            try:
                eval_cases = load_eval_dataset(dataset_path)
            except Exception as exc:
                print(f"加载评测数据集失败: {exc}", file=sys.stderr)
                return 1

            try:
                embedding_service = None
                vector_store = None
                init_kb_result = init_kb_index(settings)
                if init_kb_result is not None:
                    embedding_service, vector_store = init_kb_result

                report = evaluate_cases(
                    db=db,
                    cases=eval_cases,
                    embedding_service=embedding_service,
                    vector_store=vector_store,
                    top_k=args.top_k,
                    with_llm=args.with_llm,
                    dataset_path=str(dataset_path),
                )
            except Exception as exc:
                db.rollback()
                print(f"评测执行失败: {exc}", file=sys.stderr)
                return 1

            markdown_report = format_markdown_report(report)
            output_dir.mkdir(parents=True, exist_ok=True)
            stem = dataset_path.stem
            markdown_path = output_dir / f"{stem}.md"
            json_path = output_dir / f"{stem}.json"
            markdown_path.write_text(markdown_report, encoding="utf-8")
            json_path.write_text(
                json.dumps(_to_jsonable(report), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            print(
                f"Recall@5={_fmt_number(report.get('recall_at_5'))} "
                f"MRR={_fmt_number(report.get('mrr'))} "
                f"引用正确率={_fmt_number(report.get('citation_accuracy'))} "
                f"无答案准确率={_fmt_number(report.get('no_answer_accuracy'))} "
                f"P95={_fmt_number(report.get('p95_latency_ms'))}ms "
                f"降级={report.get('degraded_count', 0)}/{report.get('total_cases', 0)}",
                file=sys.stdout,
            )
            print(f"报告已生成: {markdown_path} , {json_path}", file=sys.stdout)
            passed = bool(report.get("passed"))
            if passed:
                print(f"{stem} 评测通过", file=sys.stdout)
            else:
                print(f"{stem} 评测未通过", file=sys.stderr)
            if args.fail_on_threshold and not passed:
                return 1
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
