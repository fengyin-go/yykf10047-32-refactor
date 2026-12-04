"""实验结论领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class ConclusionService(BaseModuleService):
    def after_action(self, entry, action):
        if action == "结论审核" and entry.get("status") == "已确认":
            from app.store import store
            pref = entry.get("关联方案", "")
            if not pref:
                return
            for row in store.rows("protocol"):
                if row.get("方案编号") == pref:
                    row["附注"] = (row.get("附注", "") + " [已被结论锁定]").strip()
                    break
    MODULE = "conclusion"
    ENTITY = "实验结论"
    OPERATION_TERM = "结论审核"
    ACTION_HOLD = None
    LIST_FIELDS = ["结论编号", "关联方案", "结论摘要", "数据附件", "负责人", "附注"]
    REQUIRED_FIELDS = ["结论编号", "关联方案", "结论摘要"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"结论审核": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
