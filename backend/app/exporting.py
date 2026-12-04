"""清单导出的共用条件转换、取数准备与 CSV 材料渲染。

列表查询（``GET /api/{module}``）与文件导出（``GET /api/{module}/export``）
原先各写了一遍 query 参数条件转换，这里收拢为 :func:`collect_filters`。

导出取数统一走 :func:`prepare_material`：按工作台同款分页
（``BaseModuleService.list_entries``）分批读取全部满足条件的记录，
并在受理时把行快照冻结进 :class:`ExportMaterial`。文件交付只消费这份
材料里的行、办理结果（``status`` 等）和列，传输期间之后完成的确认
不会改变同一次导出的内容。

CSV 的列序（``id`` + 模块 ``LIST_FIELDS`` + ``status``）、BOM、
``\\n`` 行终止符以及 ``= + - @`` 开头单元格的前导单引号转义，
都与旧实现逐字节保持一致。
"""
from __future__ import annotations

import copy
import csv
import io
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping, Sequence

from app.services.base import BaseModuleService

#: 与旧导出一致的 CSV 公式注入防护前缀。
CSV_ESCAPE_PREFIXES = ("=", "+", "-", "@")
#: 旧 CSV 文件开头的 UTF-8 BOM。
CSV_BOM = "\ufeff"  # UTF-8 BOM，与旧导出一致
#: 导出取数的分批大小，与工作台列表接口的 size 上限一致。
EXPORT_BATCH_SIZE = 200
#: 流式交付时每个 CSV 块包含的数据行数。
DELIVERY_CHUNK_ROWS = 100


def collect_filters(
    fields: Sequence[str],
    params: Mapping[str, Any] | Any,
) -> dict[str, str]:
    """收拢列表与导出两边重复的条件转换。

    保留原有规则（与旧路由里的字典推导完全等价）：

    * 只保留字段名属于业务服务 ``LIST_FIELDS`` 的条件——无效/未知业务
      字段直接忽略；
    * 取值先 ``strip`` 首尾空白；
    * strip 后为空的条件丢弃（空白条件不参与筛选）。

    ``params`` 可以是 Starlette 的 ``QueryParams``（有 ``items()``），
    也可以是普通映射。重复键沿用映射迭代的后者覆盖语义。
    """
    if hasattr(params, "items"):
        pairs = params.items()
    elif isinstance(params, Mapping):
        pairs = params.items()
    else:
        # 也接受 (key, value) 二元组可迭代对象。
        pairs = params or ()
    allowed = set(fields)
    filters: dict[str, str] = {}
    for key, value in pairs:
        if key not in allowed:
            continue
        text = str(value).strip()
        if text:
            filters[key] = text
    return filters


def normalize_filters(
    fields: Sequence[str],
    filters: Mapping[str, Any] | None,
) -> dict[str, str]:
    """对程序化传入的 filters 再走一遍同一套白名单/空白规则。"""
    if not filters:
        return {}
    return collect_filters(fields, dict(filters))


def escape_csv_cell(value: Any) -> Any:
    """旧 CSV 转义规则：值以 ``=``/``+``/``-``/``@`` 开头时加前导单引号。

    条件判断沿用旧代码的 ``str(value or "")``，因此数值 ``0`` 等假值
    不会被误判；未命中前缀时原样返回（含 int/None），交给 csv 写出。
    """
    if value is None:
        return value
    if not str(value or "").startswith(CSV_ESCAPE_PREFIXES):
        return value
    return "'" + str(value)


def csv_columns(service: BaseModuleService) -> list[str]:
    """旧 CSV 列序：id、业务字段、当前状态。"""
    return ["id", *service.LIST_FIELDS, "status"]


@dataclass
class ExportMaterial:
    """一次导出受理所冻结的同份材料：列、条件与行快照。"""

    module: str
    entity: str
    columns: list[str]
    filters: dict[str, str]
    keyword: str | None
    status: str | None
    rows: list[dict[str, Any]]
    total: int
    batch_size: int = EXPORT_BATCH_SIZE
    prepared_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

    def business_numbers(self) -> list[Any]:
        """各业务的实际编号列（review 为评审编号，conclusion 为结论编号）。"""
        number_field = self.columns[1] if len(self.columns) > 1 else None
        if number_field is None:
            return []
        return [row.get(number_field) for row in self.rows]

    def slice_rows(self, offset: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        start = max(0, int(offset or 0))
        if limit is None:
            return self.rows[start:]
        count = max(0, int(limit))
        return self.rows[start:start + count]


def prepare_material(
    service: BaseModuleService,
    *,
    query_params: Mapping[str, Any] | Any | None = None,
    filters: Mapping[str, Any] | None = None,
    keyword: str | None = None,
    status: str | None = None,
    batch_size: int = EXPORT_BATCH_SIZE,
) -> ExportMaterial:
    """共用取数准备：归一条件并按工作台分批读取全部满足条件的记录。

    列表接口仍然逐页返回；导出准备这里循环翻页直到收齐 ``total``，
    因此结论等模块超过一批记录时，文件仍包含符合条件的首批与末批。
    行做深拷贝快照，后续办理回写仓库不会改动本材料。
    """
    if query_params is not None:
        normalized = collect_filters(service.LIST_FIELDS, query_params)
        if filters:
            normalized.update(normalize_filters(service.LIST_FIELDS, filters))
    else:
        normalized = normalize_filters(service.LIST_FIELDS, filters)

    page_size = max(1, min(int(batch_size), 10_000))
    collected: list[dict[str, Any]] = []
    page = 1
    total = 0
    while True:
        page_rows, total = service.list_entries(
            filters=normalized,
            keyword=keyword,
            status=status,
            page=page,
            size=page_size,
        )
        if not page_rows:
            break
        collected.extend(copy.deepcopy(page_rows))
        if len(collected) >= total:
            break
        page += 1

    return ExportMaterial(
        module=service.MODULE,
        entity=service.ENTITY,
        columns=csv_columns(service),
        filters=normalized,
        keyword=keyword,
        status=status,
        rows=collected,
        total=total,
        batch_size=page_size,
    )


def write_csv_row(writer: csv.writer, material: ExportMaterial, item: dict[str, Any]) -> None:
    """按旧列序与旧转义写出一行。"""
    fields = material.columns[1:-1]
    values: list[Any] = [
        item.get("id"),
        *(item.get(field, "") for field in fields),
        item.get("status", ""),
    ]
    writer.writerow([escape_csv_cell(value) for value in values])


def render_csv_text(
    material: ExportMaterial,
    *,
    offset: int = 0,
    limit: int | None = None,
    include_header: bool = True,
) -> str:
    """把材料（或其中一段）渲染成完整 CSV 文本；全量渲染与旧导出逐字节一致。"""
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    if include_header:
        output.write(CSV_BOM)
        writer.writerow(material.columns)
    for item in material.slice_rows(offset, limit):
        write_csv_row(writer, material, item)
    return output.getvalue()


def iter_csv_batches(
    material: ExportMaterial,
    *,
    offset: int = 0,
    limit: int | None = None,
    include_header: bool = True,
    chunk_rows: int = DELIVERY_CHUNK_ROWS,
):
    """按批产出 ``(CSV 字节块, 块内数据行数)``，供流式交付精确推进进度。

    表头块的数据行数为 0。每个数据块都是完整的若干行，块间拼接
    （首块含 BOM/表头）与 :func:`render_csv_text` 全量结果一致。
    生成器不持有任何仓库事务或全局锁，中断清理由实际请求负责。
    """
    start = max(0, int(offset or 0))
    total_rows = len(material.rows)
    end = total_rows if limit is None else min(total_rows, start + max(0, int(limit)))

    if include_header:
        header_buf = io.StringIO()
        header_buf.write(CSV_BOM)
        csv.writer(header_buf, lineterminator="\n").writerow(material.columns)
        yield header_buf.getvalue().encode("utf-8"), 0

    pos = start
    while pos < end:
        batch_end = min(pos + max(1, chunk_rows), end)
        batch = material.rows[pos:batch_end]
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        for item in batch:
            write_csv_row(writer, material, item)
        yield buffer.getvalue().encode("utf-8"), len(batch)
        pos = batch_end


def iter_csv_chunks(
    material: ExportMaterial,
    *,
    offset: int = 0,
    limit: int | None = None,
    include_header: bool = True,
    chunk_rows: int = DELIVERY_CHUNK_ROWS,
):
    """只产出 CSV 字节块的便捷版本（见 :func:`iter_csv_batches`）。"""
    for chunk, _row_count in iter_csv_batches(
        material,
        offset=offset,
        limit=limit,
        include_header=include_header,
        chunk_rows=chunk_rows,
    ):
        yield chunk
