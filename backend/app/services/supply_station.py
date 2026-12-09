"""物资储备领域服务：站点库存含锁定台账，真正可调 = 现存 - 锁定。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import to_int


class SupplyStationService(BaseModuleService):
    MODULE = "supply_station"
    ENTITY = "储备站"
    OPERATION_TERM = "审批启用"
    LIST_FIELDS = ["站点名称", "站点位置", "物资品类", "现存数量", "锁定数量", "管理人员", "启用日期", "站点状态", "备注说明"]
    REQUIRED_FIELDS = ["站点名称", "站点位置", "物资品类"]
    STATUS_ORDER = ["草稿", "待审批", "已启用", "已封存"]
    ACTION_RULES = {"审批启用": "已启用", "物资盘点": "草稿", "关闭封存": "已封存"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is not None:
            # 库存数量落成整数台账，新站点默认没有锁定量
            entry["现存数量"] = to_int(entry.get("现存数量"))
            entry["锁定数量"] = to_int(entry.get("锁定数量"))
        return entry, missing
