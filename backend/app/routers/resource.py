"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。

列表与导出的条件转换统一走 :func:`app.exporting.collect_filters`；
导出的取数准备、冻结材料与流式交付见 ``app.exporting`` /
``app.export_registry``。本路由保持原有 URL、查询参数与 CSV 输出不变。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.exporting import collect_filters
from app.export_registry import (
    csv_stream_response,
    export_registry,
    parse_limit,
    parse_resume_offset,
)
from app.schemas import ActionPayload, ActionResult, EntryPayload, ExportAcceptPayload, PageResult
from app.services import service_for

router = APIRouter(prefix="/api", tags=["业务资源"])


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    # 与导出共用同一份条件转换：未知字段忽略、空白丢弃、取值 strip。
    filters = collect_filters(service.LIST_FIELDS, request.query_params)
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    return PageResult(items=items, total=total, page=page, size=size)


def _export_response(
    module: str,
    request: Request,
    *,
    keyword: str | None,
    status: str | None,
    ticket_id: str | None,
    offset: int | None,
    limit: int | None,
    header: int | None,
    body_filters: dict[str, Any] | None = None,
    body_keyword: str | None = None,
    body_status: str | None = None,
):
    service = require_service(module)
    ticket_id = ticket_id or request.query_params.get("resume") or request.query_params.get("job") \
        or request.query_params.get("acceptance")

    if ticket_id:
        # 重试/续传：交付原请求已受理的同份材料，不重新取数。
        acc = export_registry.get(ticket_id)
        if acc is None or acc.module != module:
            raise HTTPException(
                status_code=404,
                detail=f"导出受理记录不存在或不属于{service.ENTITY}：{ticket_id}",
            )
    else:
        # 原请求：收拢条件转换 → 共用取数准备 → 登记受理票（冻结行/结果/列）。
        filters = collect_filters(service.LIST_FIELDS, request.query_params)
        if body_filters:
            filters.update(collect_filters(service.LIST_FIELDS, body_filters))
        acc = export_registry.accept(
            service,
            filters=filters,
            keyword=body_keyword if body_keyword is not None else keyword,
            status=body_status if body_status is not None else status,
        )

    start = parse_resume_offset(request, offset)
    row_limit = parse_limit(request, limit)
    include_header: bool | None = None
    if header is not None:
        include_header = bool(header)

    # 取数已在受理准备阶段完成；这里由实际请求的生成器负责分块交付，
    # 中断时在清理路径回写受理进度，重试凭票从断点继续领取。
    return csv_stream_response(
        acc,
        offset=start,
        limit=row_limit,
        include_header=include_header,
    )


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    ticket: str | None = Query(default=None),
    resume: str | None = Query(default=None),
    job: str | None = Query(default=None),
    acceptance: str | None = Query(default=None),
    offset: int | None = Query(default=None, ge=0),
    limit: int | None = Query(default=None, ge=1),
    header: int | None = Query(default=None),
):
    return _export_response(
        module, request,
        keyword=keyword, status=status, ticket_id=ticket or resume or job or acceptance,
        offset=offset, limit=limit, header=header,
    )


@router.post("/{module}/export")
def export_entries_post(
    module: str,
    request: Request,
    payload: ExportAcceptPayload | None = None,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    ticket: str | None = Query(default=None),
    offset: int | None = Query(default=None, ge=0),
    limit: int | None = Query(default=None, ge=1),
    header: int | None = Query(default=None),
):
    """POST 版导出：条件可放在 JSON body（与 query 合并，走同一套转换）。"""
    return _export_response(
        module, request,
        keyword=keyword, status=status, ticket_id=ticket,
        offset=offset if offset is not None else (payload.offset if payload else 0),
        limit=limit if limit is not None else (payload.limit if payload else None),
        header=header,
        body_filters=(payload.filters if payload else None),
        body_keyword=(payload.keyword if payload else None),
        body_status=(payload.status if payload else None),
    )


@router.get("/{module}/{entry_id:int}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload) -> ActionResult:
    service = require_service(module)
    entry, missing = service.create_entry(payload.values)
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: int, payload: ActionPayload) -> ActionResult:
    service = require_service(module)
    entry, message = service.run_action(entry_id, payload.action.strip())
    return ActionResult(ok=entry is not None, message=message, entry=entry)
