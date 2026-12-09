"""灾害事件领域服务：字段、状态和动作来自业务配置，含跨模块联动。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.orchestrator import on_disaster_event_confirmed


class DisasterEventService(BaseModuleService):
    MODULE = "disaster_event"
    ENTITY = "灾害"
    OPERATION_TERM = "确认响应"
    LIST_FIELDS = ["灾害名称", "灾害类型", "发生地点", "发生时间", "影响范围", "预警等级", "事件状态", "响应受理号", "备注说明"]
    REQUIRED_FIELDS = ["灾害名称", "灾害类型", "发生地点"]
    STATUS_ORDER = ["草稿", "待响应", "处置中", "已解除"]
    ACTION_RULES = {"确认响应": "处置中", "升级等级": "待响应", "解除灾害": "已解除"}
    NEGATIVE_ACTIONS = []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry, message = super().run_action(entry_id, action)
        if entry is None:
            return entry, message

        # 跨模块联动：确认响应时自动创建队伍调度和物资调配（幂等，重试不重复派单）
        if action == "确认响应":
            result = on_disaster_event_confirmed(entry_id)
            ticket = result.get("受理号", "")
            triggered = result.get("triggered_deploys", 0) + result.get("triggered_allocs", 0)
            if triggered > 0:
                message += f"；受理号{ticket}，已生成队伍调度单和物资调配单各1张"
            elif ticket:
                message += (
                    f"；该事件已受理（受理号{ticket}），队伍调度单和物资调配单已存在，"
                    "按原编号重试不重复派单"
                )
        return entry, message
