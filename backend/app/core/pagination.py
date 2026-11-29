from collections.abc import Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import BusinessException

DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 100
QUEUE_MAX_PAGE_SIZE = 50


def validate_page(page: int, page_size: int, max_page_size: int = MAX_PAGE_SIZE):
    if page < 1 or page_size < 1 or page_size > max_page_size:
        raise BusinessException(
            code=422,
            message=f"分页参数不合法，page_size 必须在 1-{max_page_size} 之间",
            error_code="VALIDATION_ERROR",
        )


def paginate(
    db: Session,
    stmt,
    *,
    page: int,
    page_size: int,
    order_by,
    max_page_size: int = MAX_PAGE_SIZE,
    scalar: bool = True,
) -> tuple[list, int]:
    """统一分页：返回当前页数据和总数；调用方负责转换 PageResponse。"""
    validate_page(page, page_size, max_page_size)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0

    if isinstance(order_by, Iterable) and not isinstance(order_by, (str, bytes)):
        ordered = stmt.order_by(*order_by)
    else:
        ordered = stmt.order_by(order_by)
    paginated = ordered.offset((page - 1) * page_size).limit(page_size)
    items = db.scalars(paginated).all() if scalar else db.execute(paginated).all()
    return list(items), total