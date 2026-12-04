"""导出受理登记与请求级交付生命周期。

一次导出请求经 :func:`app.exporting.prepare_material` 完成取数准备后，
在 :class:`ExportRegistry` 登记一张受理票（``ExportAcceptance``），冻结
同份材料。文件交付只消费这张票里的快照行；下载中断时实际请求的生成器
在 ``finally`` 中把进度（cursor）与状态回写到受理票和台账，重试凭票
从断点继续领取。

登记与状态更新只持极短的内存锁，流式交付期间不持有任何锁或仓库事务，
因此一个工作台（如同行评审）的未完下载不会卡住另一个业务（如实验结论）
的办理或导出。
"""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator

from fastapi.responses import StreamingResponse

from app.exporting import (
    DELIVERY_CHUNK_ROWS,
    ExportMaterial,
    iter_csv_batches,
    prepare_material,
)
from app.services.base import BaseModuleService
from app.store import store


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# 受理票状态：已受理 → 交付中 → 完成 / 中断 / 失败；分段领取为 partial。
STATE_ACCEPTED = "accepted"
STATE_DELIVERING = "delivering"
STATE_COMPLETED = "completed"
STATE_INTERRUPTED = "interrupted"
STATE_PARTIAL = "partial"
STATE_FAILED = "failed"


@dataclass
class ExportAcceptance:
    """一次导出受理：票号、所属业务、冻结材料与交付进度。"""

    ticket_id: str
    module: str
    material: ExportMaterial
    state: str = STATE_ACCEPTED
    cursor: int = 0
    deliveries: int = 0
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    events: list[dict[str, Any]] = field(default_factory=list)
    stop_event: threading.Event = field(default_factory=threading.Event, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add_event(self, event: str, **detail: Any) -> None:
        with self.lock:
            self.events.append({"at": _now(), "event": event, **detail})
            if len(self.events) > 50:
                del self.events[:-50]
            self.updated_at = _now()

    def to_manifest(self, include_rows: bool = True) -> dict[str, Any]:
        material = self.material
        with self.lock:
            manifest: dict[str, Any] = {
                "ok": True,
                "ticket_id": self.ticket_id,
                "acceptance_id": self.ticket_id,
                "job_id": self.ticket_id,
                "module": self.module,
                "state": self.state,
                "cursor": self.cursor,
                "total": material.total,
                "columns": list(material.columns),
                "filters": dict(material.filters),
                "keyword": material.keyword,
                "status": material.status,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "deliveries": self.deliveries,
                "business_numbers": material.business_numbers(),
                "download_url": f"/api/exports/{self.ticket_id}/download",
                "events": list(self.events[-30:]),
            }
            if include_rows:
                # 回查用：受理时冻结的行（含当时的办理结果状态）。
                manifest["rows"] = [dict(row) for row in material.rows]
        return manifest

    @classmethod
    def from_manifest(cls, payload: dict[str, Any]) -> "ExportAcceptance":
        rows = payload.get("rows") or []
        columns = payload.get("columns") or ["id"]
        material = ExportMaterial(
            module=payload["module"],
            entity=payload.get("entity", payload["module"]),
            columns=list(columns),
            filters=dict(payload.get("filters") or {}),
            keyword=payload.get("keyword"),
            status=payload.get("status"),
            rows=[dict(row) for row in rows],
            total=int(payload.get("total", len(rows))),
            prepared_at=payload.get("created_at", ""),
        )
        acc = cls(
            ticket_id=payload["ticket_id"],
            module=payload["module"],
            material=material,
            state=payload.get("state", STATE_ACCEPTED),
            cursor=int(payload.get("cursor", 0)),
            deliveries=int(payload.get("deliveries", 0)),
            created_at=payload.get("created_at", _now()),
            updated_at=payload.get("updated_at", _now()),
            events=list(payload.get("events") or []),
        )
        return acc


class ExportRegistry:
    """进程内受理票登记，并把受理结果回写到 SQLite 台账。"""

    def __init__(self) -> None:
        self._tickets: dict[str, ExportAcceptance] = {}
        self._lock = threading.Lock()

    def accept(
        self,
        service: BaseModuleService,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        query_params: Any = None,
        batch_size: int | None = None,
    ) -> ExportAcceptance:
        material = prepare_material(
            service,
            query_params=query_params,
            filters=filters,
            keyword=keyword,
            status=status,
            **({"batch_size": batch_size} if batch_size else {}),
        )
        ticket_id = f"EXP-{service.MODULE.upper()}-{uuid.uuid4().hex[:10].upper()}"
        acc = ExportAcceptance(ticket_id=ticket_id, module=service.MODULE, material=material)
        acc.add_event(
            "accepted",
            total=material.total,
            filters=material.filters,
            batch_size=material.batch_size,
        )
        with self._lock:
            self._tickets[ticket_id] = acc
        self._persist(acc)
        return acc

    def get(self, ticket_id: str | None) -> ExportAcceptance | None:
        if not ticket_id:
            return None
        with self._lock:
            acc = self._tickets.get(ticket_id)
        if acc is not None:
            return acc
        payload = store.get_export_acceptance(ticket_id)
        if payload is None:
            return None
        acc = ExportAcceptance.from_manifest(payload)
        with self._lock:
            self._tickets[ticket_id] = acc
        return acc

    def list_for_module(self, module: str) -> list[dict[str, Any]]:
        with self._lock:
            tickets = [acc for acc in self._tickets.values() if acc.module == module]
        if tickets:
            return [acc.to_manifest(include_rows=False) for acc in reversed(tickets)]
        return store.list_export_acceptances(module)

    def request_interrupt(self, acc: ExportAcceptance, reason: str = "requested") -> ExportAcceptance:
        """显式暂缓/中断一张票的交付（例如测试或经办人主动暂停旧下载）。"""
        acc.stop_event.set()
        with acc.lock:
            if acc.state not in (STATE_COMPLETED,):
                acc.state = STATE_INTERRUPTED
            acc.updated_at = _now()
        acc.add_event("interrupt_requested", reason=reason, cursor=acc.cursor)
        self._persist(acc)
        return acc

    def _persist(self, acc: ExportAcceptance) -> None:
        try:
            store.save_export_acceptance(acc.to_manifest(include_rows=True))
        except Exception:  # 台账回写失败不应影响本次交付；内存票仍可服务
            pass

    # ---- 交付过程的状态推进（由实际请求的生成器调用） ----

    def begin_delivery(self, acc: ExportAcceptance, offset: int) -> None:
        with acc.lock:
            acc.deliveries += 1
            acc.state = STATE_DELIVERING
            acc.updated_at = _now()
        acc.add_event("delivery_started", offset=offset, delivery=acc.deliveries)
        self._persist(acc)

    def advance_cursor(self, acc: ExportAcceptance, cursor: int) -> None:
        with acc.lock:
            if cursor > acc.cursor:
                acc.cursor = cursor
            acc.updated_at = _now()

    def finish_delivery(
        self,
        acc: ExportAcceptance,
        *,
        offset: int,
        limit: int | None,
        produced: int,
        stopped: bool = False,
    ) -> None:
        full_from_start = offset == 0 and limit is None
        reached_end = offset + produced >= acc.material.total
        with acc.lock:
            acc.cursor = max(acc.cursor, offset + produced)
            acc.updated_at = _now()
            if stopped or acc.stop_event.is_set():
                acc.state = STATE_INTERRUPTED
            elif full_from_start and reached_end:
                acc.state = STATE_COMPLETED
            elif reached_end:
                # 分段/限量领取把剩余区间取完：记为 partial，仍可凭票回查。
                acc.state = STATE_PARTIAL if limit is not None else STATE_COMPLETED
            else:
                acc.state = STATE_INTERRUPTED
        acc.add_event(
            "delivery_finished",
            offset=offset,
            limit=limit,
            produced=produced,
            state=acc.state,
            cursor=acc.cursor,
        )
        self._persist(acc)

    def fail_delivery(self, acc: ExportAcceptance, error: str) -> None:
        with acc.lock:
            acc.state = STATE_FAILED
            acc.updated_at = _now()
        acc.add_event("delivery_failed", error=error)
        self._persist(acc)


export_registry = ExportRegistry()


def parse_resume_offset(request_or_params: Any, offset: int | None = None) -> int:
    """从显式 offset 或 cursor/after/start 别名解析续传行偏移。"""
    if offset is not None:
        return max(0, int(offset))
    params = getattr(request_or_params, "query_params", request_or_params)
    for name in ("cursor", "offset", "after", "start", "resume_offset"):
        raw = None
        try:
            raw = params.get(name)
        except Exception:
            raw = None
        if raw is not None and str(raw).strip():
            try:
                return max(0, int(str(raw).strip()))
            except ValueError:
                continue
    return 0


def parse_limit(request_or_params: Any, limit: int | None = None) -> int | None:
    if limit is not None:
        return max(1, int(limit))
    params = getattr(request_or_params, "query_params", request_or_params)
    for name in ("limit", "max_rows", "batch"):
        raw = None
        try:
            raw = params.get(name)
        except Exception:
            raw = None
        if raw is not None and str(raw).strip():
            try:
                return max(1, int(str(raw).strip()))
            except ValueError:
                continue
    return None


def csv_stream_response(
    acc: ExportAcceptance,
    *,
    offset: int = 0,
    limit: int | None = None,
    include_header: bool | None = None,
    chunk_rows: int = DELIVERY_CHUNK_ROWS,
) -> StreamingResponse:
    """构造由实际请求驱动的 CSV 流式响应。

    生成器本身负责取块交付与中断清理：正常取完回写完成状态；客户端
    断开（GeneratorExit/CancelledError）或收到暂缓信号时在 finally
    中把进度登记为中断，重试凭同一票和 cursor 继续领取。
    """
    offset = max(0, int(offset))
    if include_header is None:
        # 续传（offset>0）默认不再重复 BOM/表头；首次交付带表头。
        include_header = offset == 0

    registry = export_registry

    def body_iter() -> Iterator[bytes]:
        registry.begin_delivery(acc, offset)
        produced = 0
        try:
            for chunk, row_count in iter_csv_batches(
                acc.material,
                offset=offset,
                limit=limit,
                include_header=include_header,
                chunk_rows=chunk_rows,
            ):
                if acc.stop_event.is_set():
                    registry.finish_delivery(
                        acc, offset=offset, limit=limit, produced=produced, stopped=True
                    )
                    return
                # 块已按完整行生成：先推进断点游标再交付，使中断后凭
                # manifest 的 cursor 即可从下一批继续领取。
                produced += row_count
                registry.advance_cursor(acc, offset + produced)
                yield chunk
            registry.finish_delivery(acc, offset=offset, limit=limit, produced=produced)
        except GeneratorExit:
            # 客户端中断连接：请求级清理，保留断点供重试。
            registry.finish_delivery(
                acc, offset=offset, limit=limit, produced=produced, stopped=True
            )
            raise
        except Exception as exc:  # 交付失败也要回写台账
            registry.fail_delivery(acc, repr(exc))
            raise

    headers = {
        "Content-Disposition": f'attachment; filename="{acc.module}.csv"',
        "X-Export-Ticket": acc.ticket_id,
        "X-Export-Acceptance": acc.ticket_id,
        "X-Acceptance-Id": acc.ticket_id,
        "X-Export-Job": acc.ticket_id,
        "X-Export-Module": acc.module,
        "X-Export-Total": str(acc.material.total),
        "X-Export-Offset": str(offset),
        "Cache-Control": "no-store",
    }
    return StreamingResponse(
        body_iter(),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )
