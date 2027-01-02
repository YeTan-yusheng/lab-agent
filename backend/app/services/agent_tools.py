from contextlib import contextmanager
import logging
import json
from dataclasses import dataclass
from collections.abc import Callable
from typing import Any
import uuid
from sqlalchemy import select
from sqlalchemy.orm import Session
from langchain_core.tools import tool
from datetime import datetime

from app.models.user import User, UserRoles
from app.services import lab_service, equipment_service
from app.schemas.reservation import ReservationCreateRequest
from app.core.exceptions import BusinessException
from app.core.permissions import (
    Capability,
    RoleProfile,
    RoleValidationError,
    get_role_profile,
    validate_roles,
)
from app.core.database import SessionLocal
from app.services.audit_service import (
    add_success_tool_calling_audit,
    write_failed_tool_calling_audit,
)
from app.schemas.kb import KbSearchResponse
from app.services import kb_retrieval_service
from app.models.ai import AiActionConfirmation, AiActionConfirmationStatus
from app.services import ai_confirmation_service

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolContext:
    user_id: int
    request_id: str
    db: Session | None = None
    thread_id: str | None = None
    run_id: str | None = None
    audit_session_factory: Callable = SessionLocal
    embedding_service: Any | None = None
    vector_store: Any | None = None
    session_factory: Callable = SessionLocal

    @contextmanager
    def acquire_db(self):
        if self.db is not None:
            yield self.db
        else:
            with self.session_factory() as db:
                yield db


@dataclass(frozen=True)
class ToolSpec:
    name: str
    required_capability: Capability  # 使用该工具需要的能力
    requires_confirmation: bool = False  # 是否需要人工确认
    owner_only: bool = False  # 是否只能操作自己的数据


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec("search_lab_docs", Capability.use_ai),
    ToolSpec("list_open_labs", Capability.use_ai),
    ToolSpec("list_lab_equipments", Capability.use_ai),
    ToolSpec("get_today", Capability.use_ai),
    ToolSpec(
        "create_lab_reservation",
        Capability.book_lab,
        requires_confirmation=True,
    ),
    ToolSpec(
        "create_equipment_reservation",
        Capability.book_equipment,
        requires_confirmation=True,
    ),
)

TOOL_SPEC_BY_NAME = {spec.name: spec for spec in TOOL_SPECS}


def _permission_error(message: str) -> str:
    """返回一个标准的权限错误响应"""
    return json.dumps(
        {"ok": False, "code": 403, "error": message},
        ensure_ascii=False,
    )


def _fresh_profile(db: Session, user_id: int) -> tuple[User | None, RoleProfile | None]:
    """重读用户和角色权限，返回最新的用户和角色权限信息"""
    # 结束当前事务快照，尽量看到其他会话已提交的角色变更
    db.rollback()
    db.expire_all()

    user = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    if user is None or user.status != 1:
        return None, None
    role_codes = db.scalars(
        select(UserRoles.role_code).where(UserRoles.user_id == user_id)
    ).all()

    try:
        profile = validate_roles(role_codes)
    except RoleValidationError:
        return None, None
    return user, profile


def _check_tool_access(
    db: Session,
    user_id: int,
    spec: ToolSpec,
    *,
    owner_user_id: int | None = None,
) -> tuple[User | None, RoleProfile | None, str | None]:
    """检查用户是否有权限使用指定的工具"""
    user, profile = _fresh_profile(db, user_id)

    if user is None:
        return None, None, _permission_error("用户不存在或已被禁用")
    if profile is None:
        return None, None, _permission_error("当前账号没有使用该工具权限")
    if spec.owner_only and owner_user_id != user_id:
        return user, profile, _permission_error("只能操作本人的数据")
    if not profile.has(spec.required_capability):
        return user, profile, _permission_error("没有操作权限")

    return user, profile, None


def _write_tool_audit(
    context: ToolContext,
    spec: ToolSpec,
    profile: RoleProfile | None,
    *,
    result: str,
    error_code: str | None = None,
) -> None:
    roles = (
        json.dumps([role.value for role in profile.roles], ensure_ascii=False)
        if profile
        else json.dumps([])
    )

    payload = {
        "user_id": context.user_id,
        "roles": roles,
        "capability": spec.required_capability.value,
        "tool_name": spec.name,
        "thread_id": context.thread_id,
        "run_id": context.run_id,
        "request_id": context.request_id,
        "result": result,
        "error_code": error_code,
    }

    if result == "success":
        with context.audit_session_factory() as audit_db:
            add_success_tool_calling_audit(audit_db, **payload)
            audit_db.commit()
    else:
        write_failed_tool_calling_audit(
            session_factory=context.audit_session_factory,
            **payload,
        )


def _execute_tool(
    context: ToolContext,
    spec: ToolSpec,
    handler: Callable[[Session, User], str],
    *,
    owner_user_id: int | None = None,
) -> str:
    """Agent审计执行工具"""
    profile: RoleProfile | None = None
    try:
        with context.acquire_db() as tool_db:
            user, profile, denied = _check_tool_access(
                tool_db, context.user_id, spec, owner_user_id=owner_user_id
            )
            if denied:
                _write_tool_audit(
                    context,
                    spec,
                    profile,
                    result="failed",
                    error_code="403",
                )
                return denied
            if spec.requires_confirmation:
                if not context.thread_id or not context.run_id:
                    raise BusinessException(
                        code=400, message="thread_id或run_id不能为空"
                    )
            result = handler(tool_db, user)
    except BusinessException as e:
        _write_tool_audit(
            context,
            spec,
            profile,
            result="failed",
            error_code=str(e.code),
        )
        return json.dumps(
            {"ok": False, "code": e.code, "error": e.message},
            ensure_ascii=False,
        )
    except Exception as e:
        _write_tool_audit(
            context,
            spec,
            profile,
            result="failed",
            error_code=type(e).__name__,
        )
        return json.dumps(
            {"ok": False, "code": 500, "error": "工具执行失败"},
            ensure_ascii=False,
        )
    try:
        _write_tool_audit(
            context,
            spec,
            profile,
            result="success",
        )
    except Exception as e:
        logger.error(f"写入工具调用审计失败: {e}")
    return result


def visible_specs(profile: RoleProfile) -> list[ToolSpec]:
    """根据角色权限过滤可用工具"""
    return [spec for spec in TOOL_SPECS if profile.has(spec.required_capability)]


def _format_kb_search_result(result: KbSearchResponse, request_id: str) -> str:
    """格式化知识库检索结果为字符串"""
    logger.info(
        f"知识库查询成功",
        extra={
            "request_id": request_id,
            "query_len": len(result.query),
            "hit_count": len(result.results),
            "degraded": result.degraded,
            "duration_ms": result.duration_ms,
        },
    )
    if len(result.results) == 0:
        return json.dumps(
            {
                "ok": True,
                "code": 200,
                "has_answer": False,
                "message": "没有找到知识库依据",
                "degraded": result.degraded,
                "retrieval_method": result.retrieval_method.value,
                "total": 0,
                "citations": [],
            },
            ensure_ascii=False,
        )

    return json.dumps(
        {
            "ok": True,
            "code": 200,
            "has_answer": True,
            "message": f"找到 {len(result.results)} 条知识库依据",
            "degraded": result.degraded,
            "retrieval_method": result.retrieval_method.value,
            "total": len(result.results),
            "citations": [
                {
                    "index": index,
                    "citation_id": item.citation_id,
                    "document_id": item.document_id,
                    "chunk_id": item.chunk_id,
                    "chunk_index": item.chunk_index,
                    "title": item.title,
                    "source_name": item.source_name,
                    "heading": item.heading if item.heading is not None else "",
                    "content": item.content,
                    "snippet": item.snippet,
                    "score": item.score,
                    "vector_score": item.vector_score,
                    "bm25_score": item.bm25_score,
                }
                for index, item in enumerate(result.results, start=1)
            ],
        },
        ensure_ascii=False,
    )


def _build_all_tools(context: ToolContext):
    """构建所有工具的实现，返回一个列表，后续会根据用户角色权限过滤"""

    @tool
    def search_lab_docs(query: str):
        """查询知识库"""

        def handler(tool_db: Session, user: User) -> str:
            return _format_kb_search_result(
                kb_retrieval_service.search_kb(
                    tool_db,
                    query,
                    vector_store=context.vector_store,
                    embedding_service=context.embedding_service,
                    request_id=context.request_id,
                ),
                request_id=context.request_id,
            )

        return _execute_tool(context, TOOL_SPEC_BY_NAME["search_lab_docs"], handler)

    @tool
    def list_open_labs(keywords: str = "") -> str:
        """查询开放实验室"""

        def handler(tool_db: Session, _) -> str:
            keywords_value = keywords.strip() or None
            page = lab_service.get_labs_page_list(
                tool_db, page=1, page_size=10, keywords=keywords_value, status=1
            )

            rows = [
                {
                    "id": item.id,
                    "name": item.name,
                    "location": item.location,
                    "capacity": item.capacity,
                    "open_time": item.open_time,
                    "close_time": item.close_time,
                }
                for item in page.list
            ]
            return json.dumps({"total": page.total, "labs": rows}, ensure_ascii=False)

        return _execute_tool(context, TOOL_SPEC_BY_NAME["list_open_labs"], handler)

    @tool
    def list_lab_equipments(lab_id: int, keywords: str = "") -> str:
        """查询实验室设备"""

        def handler(tool_db: Session, _) -> str:
            keywords_value = keywords.strip() or None
            page = equipment_service.get_equipment_page_list(
                tool_db, page=1, page_size=10, lab_id=lab_id, keywords=keywords_value
            )

            rows = [
                {
                    "id": item.id,
                    "name": item.name,
                    "lab_id": item.lab_id,
                    "lab_name": item.lab_name,
                    "spec": item.spec,
                    "quantity": item.quantity,
                    "status": item.status,
                }
                for item in page.list
            ]
            return json.dumps(
                {"total": page.total, "equipments": rows}, ensure_ascii=False
            )

        return _execute_tool(context, TOOL_SPEC_BY_NAME["list_lab_equipments"], handler)

    @tool
    def create_equipment_reservation(
        lab_id: int,
        equipment_id: int,
        date: str,
        start_time: str,
        end_time: str,
        remark: str | None = None,
    ):
        """预约实验室设备"""
        spec = TOOL_SPEC_BY_NAME["create_equipment_reservation"]
        return _execute_tool(
            context,
            spec,
            lambda tool_db, user: _create_reservation(
                tool_db=tool_db,
                spec=spec,
                user=user,
                lab_id=lab_id,
                equipment_id=equipment_id,
                date=date,
                start_time=start_time,
                end_time=end_time,
                remark=remark,
            ),
        )

    @tool
    def create_lab_reservation(
        lab_id: int,
        date: str,
        start_time: str,
        end_time: str,
        remark: str | None = None,
    ):
        """预约实验室"""
        spec = TOOL_SPEC_BY_NAME["create_lab_reservation"]
        return _execute_tool(
            context,
            spec,
            lambda tool_db, user: _create_reservation(
                tool_db=tool_db,
                spec=spec,
                user=user,
                lab_id=lab_id,
                equipment_id=None,
                date=date,
                start_time=start_time,
                end_time=end_time,
                remark=remark,
            ),
        )

    @tool
    def get_today() -> str:
        """获取当前时间 格式YYYY-MM-DD HH:MM:SS"""
        return _execute_tool(
            context,
            TOOL_SPEC_BY_NAME["get_today"],
            lambda _, __: datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )

    def _create_reservation(
        tool_db: Session,
        spec: ToolSpec,
        user: User,
        lab_id: int,
        equipment_id: int | None,
        date: str,
        start_time: str,
        end_time: str,
        remark: str | None = None,
    ):
        """创建预约记录"""
        payload = ReservationCreateRequest(
            lab_id=lab_id,
            equipment_id=equipment_id,
            date=date,
            start_time=start_time,
            end_time=end_time,
            remark=remark,
        )
        existing_pending = tool_db.execute(
            select(AiActionConfirmation).where(
                AiActionConfirmation.run_id == context.run_id,
                AiActionConfirmation.status == AiActionConfirmationStatus.pending.value,
            )
        ).scalar_one_or_none()
        if existing_pending:
            raise BusinessException(
                code=400,
                message="当前运行中已有待确认的预约请求，请先确认或取消之前的请求",
                error_code="PENDING_CONFIRMATION_EXISTING",
            )
        confirmation = ai_confirmation_service.create_reservation_confirmation(
            db=tool_db,
            thread_id=context.thread_id,
            run_id=context.run_id,
            user_id=user.id,
            request_id=context.request_id,
            tool_name=spec.name,
            required_capability=spec.required_capability.value,
            payload=payload,
            commit=True,
        )
        return json.dumps(
            {
                "ok": True,
                "status": "confirmation_required",
                "message": "不要声称预约已提交，请引导用户在卡片上确认或取消预约",
                "confirmation": confirmation.model_dump(mode="json"),
            },
            ensure_ascii=False,
        )

    return [
        search_lab_docs,
        list_open_labs,
        list_lab_equipments,
        create_lab_reservation,
        create_equipment_reservation,
        get_today,
    ]


def build_tools(
    db: Session | None,
    current_user: User,
    profile: RoleProfile | None = None,
    *,
    embedding_service: Any | None = None,
    vector_store: Any | None = None,
    request_id: str | None = None,
    thread_id: str | None = None,
    run_id: str | None = None,
    audit_session_factory: Callable = SessionLocal,
    session_factory: Callable = SessionLocal,
):
    """根据用户角色权限构建可用工具列表"""
    profile = profile or get_role_profile(current_user)

    context = ToolContext(
        db=db,
        user_id=current_user.id,
        request_id=request_id or uuid.uuid4().hex,
        thread_id=thread_id,
        run_id=run_id,
        audit_session_factory=audit_session_factory,
        embedding_service=embedding_service,
        vector_store=vector_store,
        session_factory=session_factory,
    )
    all_tools = _build_all_tools(context)
    visible_names = {spec.name for spec in visible_specs(profile)}
    return [tool for tool in all_tools if tool.name in visible_names]
