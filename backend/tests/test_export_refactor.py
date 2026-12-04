"""同行评审 / 实验结论清单导出筛选重构的回归测试。

覆盖任务约定：
- 列表与导出共用同一份条件转换（未知字段忽略、空白丢弃、取值 strip）；
- 导出取数按工作台分批翻页，收齐全部满足条件的记录，并冻结受理快照；
- CSV 列序与 = + - @ 前缀转义与旧实现逐字节一致；
- 受理票支持分段交付、中断状态回写与 offset 续传；
- 结论审核对关联方案的跨模块回写在同一事务内持久化。

测试使用全局内存仓库（SQLite）中带唯一标记的数据，结束时清理，
不依赖 httpx/TestClient，直接验证服务与导出层契约。
"""
from __future__ import annotations

import csv
import io
import uuid
from contextlib import closing

import pytest

from app.exporting import (
    collect_filters,
    iter_csv_batches,
    prepare_material,
    render_csv_text,
)
from app.export_registry import (
    STATE_COMPLETED,
    STATE_INTERRUPTED,
    export_registry,
)
from app.services import SERVICES
from app.store import store


def _marker() -> str:
    return f"PT{uuid.uuid4().hex[:10].upper()}"


def _purge(module: str, field: str, marker: str) -> None:
    with store.edit(module):
        rows = store.rows(module)
        rows[:] = [r for r in rows if str(r.get(field, "")) != marker and marker not in str(r.get(field, ""))]
    with closing(store.connect()) as db, db:
        db.execute("DELETE FROM export_acceptances WHERE module=? AND payload LIKE ?",
                   (module, f'%"{marker}"%'))


@pytest.fixture
def review_marker():
    marker = _marker()
    yield marker
    _purge("review", "评审编号", marker)


@pytest.fixture
def conclusion_marker():
    marker = _marker()
    yield marker
    _purge("conclusion", "结论编号", marker)
    _purge("protocol", "方案编号", marker)


class TestFilterConversion:
    def test_collect_filters_rules(self):
        svc = SERVICES["review"]
        # 兼容 QueryParams 风格的二元组序列（与 request.query_params.items() 同形）
        filters = collect_filters(svc.LIST_FIELDS, [
            ("评审结果", "  C52  "),
            ("无效业务字段", "whatever"),
            ("评审意见", "   "),
            ("评审编号", " REVI-9 "),
            ("status", "待确认"),
            ("keyword", "x"),
        ])
        assert filters == {"评审结果": "C52", "评审编号": "REVI-9"}

    def test_collect_filters_mapping_and_queryparams(self):
        svc = SERVICES["conclusion"]
        assert collect_filters(svc.LIST_FIELDS, {"结论编号": " C-1 ", "未知": "x", "结论摘要": ""}) == {
            "结论编号": "C-1"
        }

        class _QP:
            def items(self):
                return [("关联方案", " P-1 "), ("bogus", "y")]

        assert collect_filters(svc.LIST_FIELDS, _QP()) == {"关联方案": "P-1"}


class TestCsvCompatibility:
    def test_full_csv_byte_matches_legacy_algorithm(self):
        svc = SERVICES["review"]
        cases = [
            {"id": 1, "评审编号": "R1", "评审意见": "ok", "评审日期": "2026-12-04",
             "评审结果": "+C52", "负责人": "甲", "附注": ""},
            {"id": 2, "评审编号": "R2", "评审意见": "a,b", "评审日期": "d",
             "评审结果": '=1+1', "负责人": "乙", "附注": 'say "hi"'},
            {"id": 3, "评审编号": "R3", "评审意见": "line1\nline2", "评审日期": "d",
             "评审结果": "-x", "负责人": "丙", "附注": "@at"},
        ]
        material = prepare_material(svc, filters={})
        material.rows = cases
        material.total = len(cases)
        new_text = render_csv_text(material)

        out = io.StringIO()
        out.write("﻿")
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(["id", *svc.LIST_FIELDS, "status"])
        for item in cases:
            values = [item.get("id"), *(item.get(f, "") for f in svc.LIST_FIELDS),
                      item.get("status", "")]
            writer.writerow([
                "'" + str(value) if str(value or "").startswith(("=", "+", "-", "@")) else value
                for value in values
            ])
        assert new_text == out.getvalue()
        assert new_text.startswith("﻿id,评审编号")


class TestBatchedPreparationAndSnapshot:
    def test_conclusion_multi_batch_contains_first_and_last_and_freezes(
        self, conclusion_marker
    ):
        svc = SERVICES["conclusion"]
        marker = conclusion_marker
        total = 25
        ids = []
        for i in range(1, total + 1):
            entry, missing = svc.create_entry({
                "结论编号": f"{marker}-C{i:02d}",
                "关联方案": f"{marker}-PROTO",
                "结论摘要": f"批量{i}",
                "数据附件": "+PLUS-1" if i == 1 else f"att{i}",
                "负责人": "tester",
                "附注": "",
            })
            assert entry is not None and not missing
            ids.append(entry["id"])

        # 强制每批 7 条，覆盖多页翻页
        material = prepare_material(
            svc, filters={"关联方案": f"{marker}-PROTO"}, batch_size=7
        )
        assert material.total == total
        assert len(material.rows) == total
        numbers = [r["结论编号"] for r in material.rows]
        assert numbers[0] == f"{marker}-C01"
        assert numbers[-1] == f"{marker}-C25"
        first_row = material.rows[0]
        assert first_row["数据附件"] == "+PLUS-1"

        # 受理后对其中一条办理确认：冻结材料的状态/行不随之改变
        target_id = ids[1]
        updated, msg = svc.run_action(target_id, "结论审核")
        # 结论审核要求状态流转到已确认（无前置状态限制）
        assert updated is not None, msg
        frozen_target = next(r for r in material.rows if r["id"] == target_id)
        assert frozen_target["status"] == "草稿"  # 取数在办理前，create 初始为草稿
        live = svc.get_entry(target_id)
        assert live["status"] == "已确认"

        # CSV 中加号仍走旧转义
        csv_text = render_csv_text(material)
        assert "'+PLUS-1" in csv_text


class TestAcceptanceResume:
    def test_chunk_concat_and_registry_progress(self, review_marker):
        svc = SERVICES["review"]
        marker = review_marker
        for i in range(5):
            entry, missing = svc.create_entry({
                "评审编号": f"{marker}-R{i}",
                "评审意见": "x", "评审日期": "2026-12-04",
                "评审结果": marker, "负责人": "", "附注": "",
            })
            assert entry and not missing

        acc = export_registry.accept(svc, filters={"评审结果": marker})
        assert acc.material.total == 5
        ticket = acc.ticket_id

        # 首批 3 行（每块 2 行），拼接字节可解析出表头 + 3 行
        chunks = list(iter_csv_batches(
            acc.material, offset=0, limit=3, include_header=True, chunk_rows=2
        ))
        body = b"".join(chunk for chunk, _ in chunks)
        text = body.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text)))
        assert rows[0][0] == "id"
        assert len(rows) - 1 == 3

        export_registry.begin_delivery(acc, 0)
        export_registry.finish_delivery(acc, offset=0, limit=3, produced=3)
        assert acc.state == STATE_INTERRUPTED
        assert acc.cursor == 3
        # 台账已回写，可按票回查
        assert store.get_export_acceptance(ticket)["state"] == STATE_INTERRUPTED

        # 重试从 cursor=3 续传剩余 2 行（不带表头）并完成
        rest = list(iter_csv_batches(
            acc.material, offset=3, include_header=False, chunk_rows=2
        ))
        rest_rows = list(csv.reader(io.StringIO(
            b"".join(c for c, _ in rest).decode("utf-8")
        )))
        assert [r[1] for r in rest_rows] == [f"{marker}-R3", f"{marker}-R4"]
        export_registry.begin_delivery(acc, 3)
        export_registry.finish_delivery(acc, offset=3, limit=None, produced=2)
        assert acc.state == STATE_COMPLETED
        assert acc.cursor == 5

        # 显式暂缓一张新票
        acc2 = export_registry.accept(svc, filters={"评审结果": marker})
        export_registry.request_interrupt(acc2, reason="test")
        assert acc2.state == STATE_INTERRUPTED
        assert acc2.stop_event.is_set()

        # 清单台账可按业务模块列出
        items = export_registry.list_for_module("review")
        assert any(it["ticket_id"] == ticket for it in items)


class TestConclusionProtocolWriteback:
    def test_conclusion_confirm_locks_linked_protocol(self, conclusion_marker):
        conclusion_svc = SERVICES["conclusion"]
        protocol_svc = SERVICES["protocol"]
        marker = conclusion_marker
        proto, missing = protocol_svc.create_entry({
            "方案编号": f"{marker}-PROTO",
            "方案版本": "v1",
            "适用范围": "测试",
            "批准日期": "2026-12-04",
            "负责人": "tester",
            "附注": "原始",
        })
        assert proto and not missing
        conc, missing = conclusion_svc.create_entry({
            "结论编号": f"{marker}-CONC",
            "关联方案": f"{marker}-PROTO",
            "结论摘要": "核对关联方案",
            "数据附件": "",
            "负责人": "tester",
            "附注": "",
        })
        assert conc and not missing
        updated, msg = conclusion_svc.run_action(conc["id"], "结论审核")
        assert updated is not None, msg
        proto_now = protocol_svc.get_entry(proto["id"])
        assert "[已被结论锁定]" in proto_now["附注"]
        assert proto_now["附注"].startswith("原始")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
