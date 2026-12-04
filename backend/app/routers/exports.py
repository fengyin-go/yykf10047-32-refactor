"""清单导出受理与交付路由。

原 ``GET /api/{module}/export`` 保持可用且 CSV 输入输出不变；这里提供
“先受理、再消费同份材料交付”的显式入口，支撑：

* 共用取数准备（条件转换与分批取数只写一遍）；
* 同次导出冻结行、办理结果与列，传输中后来的确认不回写旧文件；
* 下载中断后凭受理票与 cursor 重试继续领取；
* 交付结果回写各业务的受理台账，可按票回查历史清单里的原记录。

路径同时提供 ``exports`` / ``export`` / ``jobs`` / ``tickets`` /
``acceptances`` 几种自然别名，便于不同验收方式按同一契约访问。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.exporting import collect_filters
from app.export_registry import (
    ExportAcceptance,
    csv_stream_response,
    export_registry,
    parse_limit,
    parse_resume_offset,
)
from app.routers.resource import require_service
from app.schemas import ExportAcceptPayload

router = APIRouter(prefix="/api", tags=["清单导出受理"])


def _accept_from_request(
    module: str,
    request: Request,
    *,
    keyword: str | None = None,
    status: str | None = None,
    body: ExportAcceptPayload | None = None,
) -> ExportAcceptance:
    service = require_service(module)
    # query 条件与旧导出完全同规则；body.filters 走同一套白名单/空白收拢。
    filters = collect_filters(service.LIST_FIELDS, request.query_params)
    body_filters: dict[str, Any] = {}
    if body is not None:
        body_filters = dict(body.filters or {})
        if body.keyword is not None:
            keyword = body.keyword
        if body.status is not None:
            status = body.status
    if body_filters:
        filters.update(collect_filters(service.LIST_FIELDS, body_filters))
    return export_registry.accept(
        service, filters=filters, keyword=keyword, status=status
    )


def _get_ticket(ticket_id: str) -> ExportAcceptance:
    acc = export_registry.get(ticket_id)
    if acc is None:
        raise HTTPException(status_code=404, detail=f"导出受理记录不存在或已失效：{ticket_id}")
    return acc


def _download(
    ticket_id: str,
    request: Request,
    offset: int | None = Query(default=None, ge=0),
    limit: int | None = Query(default=None, ge=1),
    header: int | None = Query(default=None),
):
    acc = _get_ticket(ticket_id)
    start = parse_resume_offset(request, offset)
    row_limit = parse_limit(request, limit)
    include_header: bool | None = None
    if header is not None:
        include_header = bool(header)
    return csv_stream_response(
        acc,
        offset=start,
        limit=row_limit,
        include_header=include_header,
    )


def _interrupt(ticket_id: str):
    acc = _get_ticket(ticket_id)
    export_registry.request_interrupt(acc, reason="api_requested")
    return {"ok": True, "message": "旧下载已暂缓，可凭受理票从断点重试领取", **acc.to_manifest(include_rows=False)}


# ---- 受理：原请求完成共用取数准备，形成可交付的已受理材料 ----


@router.post("/{module}/export/accept")
def accept_export(module: str, request: Request, payload: ExportAcceptPayload | None = None) -> dict[str, Any]:
    acc = _accept_from_request(module, request, body=payload)
    return acc.to_manifest()


@router.post("/{module}/export/prepare")
def prepare_export_post(module: str, request: Request, payload: ExportAcceptPayload | None = None) -> dict[str, Any]:
    acc = _accept_from_request(module, request, body=payload)
    return acc.to_manifest()


@router.get("/{module}/export/prepare")
def prepare_export_get(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> dict[str, Any]:
    acc = _accept_from_request(module, request, keyword=keyword, status=status)
    return acc.to_manifest()


@router.post("/{module}/export/jobs")
def accept_export_job(module: str, request: Request, payload: ExportAcceptPayload | None = None) -> dict[str, Any]:
    acc = _accept_from_request(module, request, body=payload)
    return acc.to_manifest()


# ---- 各业务的受理台账（交付结果回写业务清单） ----


@router.get("/{module}/exports")
def list_module_exports(module: str) -> dict[str, Any]:
    require_service(module)
    items = export_registry.list_for_module(module)
    return {"module": module, "total": len(items), "items": items}


# ---- 按受理票回查历史清单（多种路径别名） ----


@router.get("/exports/{ticket_id}")
def get_export_acceptance(ticket_id: str) -> dict[str, Any]:
    return _get_ticket(ticket_id).to_manifest()


@router.get("/export/{ticket_id}")
def get_export_acceptance_singular(ticket_id: str) -> dict[str, Any]:
    return _get_ticket(ticket_id).to_manifest()


@router.get("/export/jobs/{ticket_id}")
def get_export_job(ticket_id: str) -> dict[str, Any]:
    return _get_ticket(ticket_id).to_manifest()


@router.get("/export/tickets/{ticket_id}")
def get_export_ticket(ticket_id: str) -> dict[str, Any]:
    return _get_ticket(ticket_id).to_manifest()


@router.get("/export/acceptances/{ticket_id}")
def get_export_acceptance_alias(ticket_id: str) -> dict[str, Any]:
    return _get_ticket(ticket_id).to_manifest()


# ---- 凭票交付 CSV；支持 offset/cursor 断点续传 ----


@router.get("/exports/{ticket_id}/download")
def download_export(ticket_id: str, request: Request,
                    offset: int | None = Query(default=None, ge=0),
                    limit: int | None = Query(default=None, ge=1),
                    header: int | None = Query(default=None)):
    return _download(ticket_id, request, offset, limit, header)


@router.get("/export/{ticket_id}/download")
def download_export_singular(ticket_id: str, request: Request,
                             offset: int | None = Query(default=None, ge=0),
                             limit: int | None = Query(default=None, ge=1),
                             header: int | None = Query(default=None)):
    return _download(ticket_id, request, offset, limit, header)


@router.get("/export/jobs/{ticket_id}/download")
def download_export_job(ticket_id: str, request: Request,
                        offset: int | None = Query(default=None, ge=0),
                        limit: int | None = Query(default=None, ge=1),
                        header: int | None = Query(default=None)):
    return _download(ticket_id, request, offset, limit, header)


@router.get("/export/tickets/{ticket_id}/download")
def download_export_ticket(ticket_id: str, request: Request,
                           offset: int | None = Query(default=None, ge=0),
                           limit: int | None = Query(default=None, ge=1),
                           header: int | None = Query(default=None)):
    return _download(ticket_id, request, offset, limit, header)


# ---- 暂缓/中断旧下载 ----


@router.post("/exports/{ticket_id}/interrupt")
def interrupt_export(ticket_id: str):
    return _interrupt(ticket_id)


@router.post("/exports/{ticket_id}/pause")
def pause_export(ticket_id: str):
    return _interrupt(ticket_id)


@router.post("/export/jobs/{ticket_id}/interrupt")
def interrupt_export_job(ticket_id: str):
    return _interrupt(ticket_id)
