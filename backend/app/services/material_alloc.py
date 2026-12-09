"""物资调配领域服务：审批锁定库存、签收真实扣减，数量字段保持一致。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.orchestrator import (
    approve_material_alloc,
    normalize_event_ref,
    sign_material_alloc,
)
from app.store import STORE_LOCK, to_int


class MaterialAllocService(BaseModuleService):
    MODULE = "material_alloc"
    ENTITY = "调配单"
    OPERATION_TERM = "审批调配"
    LIST_FIELDS = ["物资名称", "调配数量", "来源站点", "原事件编号", "响应受理号", "锁定数量", "已签收数量", "待签收数量", "目标地点", "调配时间", "接收单位", "调配状态", "备注说明"]
    REQUIRED_FIELDS = ["物资名称", "调配数量", "来源站点"]
    STATUS_ORDER = ["草稿", "待审批", "运输中", "已签收"]
    ACTION_RULES = {"审批调配": "运输中", "追加调拨": "待审批", "确认签收": "已签收"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is not None:
            # 原事件编号与 disaster_event_id 保持同一指向；数量字段落成整数台账
            normalize_event_ref(entry)
            entry["调配数量"] = to_int(entry.get("调配数量"))
            entry["锁定数量"] = to_int(entry.get("锁定数量"))
            entry["已签收数量"] = to_int(entry.get("已签收数量"))
            entry["待签收数量"] = max(0, entry["调配数量"] - entry["已签收数量"])
        return entry, missing

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 状态流转和库存读写放在同一把锁里，并发审批/签收不会超用同站库存
        with STORE_LOCK:
            entry, message = super().run_action(entry_id, action)
            if entry is None:
                return entry, message

            if action == "审批调配":
                result = approve_material_alloc(entry_id)
                station = result.get("station")
                if station:
                    message += (
                        f"；从{station}实际锁定{result.get('locked_now', 0)}箱"
                        f"（本单累计锁定{result.get('locked_total', 0)}箱，"
                        f"该站剩余可调{result.get('available_after', 0)}箱）"
                    )
                if result.get("error"):
                    message += f"；{result['error']}"
            elif action == "确认签收":
                result = sign_material_alloc(entry_id)
                message += (
                    f"；实际签收{result.get('signed', 0)}箱，"
                    f"累计已领{result.get('received_total', 0)}箱，"
                    f"仍欠{result.get('owed', 0)}箱留在原单等候"
                )
            return entry, message
