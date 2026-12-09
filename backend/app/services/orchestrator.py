"""跨模块协同编排：灾害事件触发队伍调度、物资调配等联动。

数据流：
- 灾害事件 确认响应 → 自动关联 队伍调度、物资调配
- 损失评估 完成汇总 → 驱动 恢复重建 方案创建
- 预警发布 已发布 → 影响 避难场所 启用状态
- 物资调配 消费物资储备储量数据
"""
from __future__ import annotations

from typing import Any

from app.store import STORE_LOCK, store, to_int


def _next_id(module: str) -> int:
    rows = store.rows(module)
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1


def normalize_event_ref(row: dict[str, Any]) -> None:
    """让 原事件编号 与 disaster_event_id 始终指向同一个灾害事件。

    队伍调度单和物资调配单在两个工作台都按 原事件编号 核对，
    两处必须一致；缺省时清空，避免留下对不上的引用。
    """
    ref = row.get("原事件编号")
    if ref in (None, ""):
        ref = row.get("disaster_event_id")
    event_id = to_int(ref, 0)
    if event_id > 0:
        row["原事件编号"] = event_id
        row["disaster_event_id"] = event_id
    else:
        row["原事件编号"] = None
        row["disaster_event_id"] = None


def on_disaster_event_confirmed(event_id: int) -> dict[str, Any]:
    """灾害事件确认响应后的跨模块联动（幂等）。

    首次受理时给事件分配响应受理号，并各创建一张关联的队伍调度单
    和物资调配单；浏览器回执丢失后按原事件重试时沿用原受理号，
    联动记录只保留一张，不会重复派单。
    """
    with STORE_LOCK:
        event = store.find("disaster_event", event_id)
        if event is None:
            return {"triggered_deploys": 0, "triggered_allocs": 0, "error": "灾害事件不存在"}

        # 确认失答时保留原事件的办理编号：重试沿用同一受理号。
        ticket = str(event.get("响应受理号") or "").strip()
        if not ticket:
            ticket = f"RESP-{event_id:04d}"
            event["响应受理号"] = ticket

        deploys = [r for r in store.rows("team_deploy") if r.get("响应受理号") == ticket]
        allocs = [r for r in store.rows("material_alloc") if r.get("响应受理号") == ticket]

        results: dict[str, Any] = {
            "triggered_deploys": 0,
            "triggered_allocs": 0,
            "受理号": ticket,
            "重复受理": bool(deploys and allocs),
        }

        # Step 1: 创建队伍调度单（关联灾害事件），同一受理号只建一张
        if deploys:
            results["deploy_id"] = deploys[0].get("id")
        else:
            deploy_id = _next_id("team_deploy")
            deploy = {
                "id": deploy_id,
                "disaster_event_id": event_id,
                "原事件编号": event_id,
                "响应受理号": ticket,
                "队伍名称": f"应急响应队-{event.get('灾害名称', '')}",
                "出动人数": 30,
                "装备清单": "标准应急救援装备",
                "出动时间": event.get("发生时间", ""),
                "目标区域": event.get("发生地点", ""),
                "负责人": "自动调度",
                "调度状态": "草稿",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            }
            store.rows("team_deploy").append(deploy)
            results["triggered_deploys"] = 1
            results["deploy_id"] = deploy_id

        # Step 2: 创建物资调配单（关联灾害事件），同一受理号只建一张
        if allocs:
            results["alloc_id"] = allocs[0].get("id")
        else:
            alloc_id = _next_id("material_alloc")
            alloc = {
                "id": alloc_id,
                "disaster_event_id": event_id,
                "原事件编号": event_id,
                "响应受理号": ticket,
                "物资名称": "应急物资包",
                "调配数量": 500,
                "锁定数量": 0,
                "已签收数量": 0,
                "待签收数量": 500,
                "来源站点": "就近储备站",
                "目标地点": event.get("发生地点", ""),
                "调配时间": event.get("发生时间", ""),
                "接收单位": "应急管理局",
                "调配状态": "草稿",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            }
            store.rows("material_alloc").append(alloc)
            results["triggered_allocs"] = 1
            results["alloc_id"] = alloc_id

        return results


def on_damage_summarized(damage_id: int) -> dict[str, Any]:
    """损失评估完成汇总后驱动恢复重建方案创建。

    基于损失评估的区域和类型自动创建对应的恢复重建方案。
    """
    damage = store.find("damage", damage_id)
    if damage is None:
        return {"created_restore": 0, "error": "损失单不存在"}

    # 检查是否已有对应恢复方案
    existing = [r for r in store.rows("restore") if r.get("damage_id") == damage_id]
    if existing:
        return {"created_restore": 0, "message": f"已存在关联恢复重建方案（id={existing[0]['id']}）"}

    # 生成方案编号
    scheme_no = f"REST-AUTO-{damage_id:04d}"
    restore_id = _next_id("restore")
    restore = {
        "id": restore_id,
        "disaster_event_id": damage.get("disaster_event_id"),
        "damage_id": damage_id,
        "方案编号": scheme_no,
        "重建区域": damage.get("评估区域", ""),
        "重建内容": f"修复{damage.get('评估对象', '受灾')}的{damage.get('损失类型', '基础设施')}",
        "预计周期": "3个月",
        "责任人": "自动分配",
        "实施情况": "方案待审批",
        "方案状态": "草稿",
        "status": "草稿",
        "pending": True,
        "abnormal": False,
    }
    store.rows("restore").append(restore)
    return {"created_restore": 1, "restore_id": restore_id, "方案编号": scheme_no}


def on_warning_published(warning_id: int) -> dict[str, Any]:
    """预警发布后影响避难场所启用状态。

    找到同灾害事件的避难场所，将其状态从草稿推进为待准备。
    """
    warning = store.find("warning", warning_id)
    if warning is None:
        return {"affected_shelters": 0, "error": "预警不存在"}

    disaster_id = warning.get("disaster_event_id")
    if disaster_id is None:
        return {"affected_shelters": 0, "error": "预警未关联灾害事件"}

    affected = 0
    for shelter in store.rows("shelter"):
        if shelter.get("disaster_event_id") == disaster_id and shelter.get("status") == "草稿":
            shelter["status"] = "待准备"
            shelter["pending"] = True
            shelter["warning_id"] = warning_id
            affected += 1

    return {"affected_shelters": affected, "预警编号": warning.get("预警编号")}


def _resolve_alloc_station(alloc: dict[str, Any]) -> dict[str, Any] | None:
    """按 supply_station_id 或 来源站点 名称找到调配单的来源储备站。"""
    station_id = alloc.get("supply_station_id")
    if station_id not in (None, ""):
        station = store.find("supply_station", to_int(station_id, -1))
        if station is not None:
            return station
    name = str(alloc.get("来源站点") or "").strip()
    if name:
        for station in store.rows("supply_station"):
            if str(station.get("站点名称") or "").strip() == name:
                return station
    return None


def _station_available(station: dict[str, Any]) -> int:
    """站点真正可调的数量：现存减去已被各调配单锁定的部分。"""
    return max(0, to_int(station.get("现存数量")) - to_int(station.get("锁定数量")))


def _refresh_alloc_amounts(alloc: dict[str, Any]) -> None:
    """把调配单上的数量字段整理成一致状态：仍欠 = 调配 - 已签收。"""
    alloc["调配数量"] = to_int(alloc.get("调配数量"))
    alloc["已签收数量"] = to_int(alloc.get("已签收数量"))
    alloc["锁定数量"] = to_int(alloc.get("锁定数量"))
    alloc["待签收数量"] = max(0, alloc["调配数量"] - alloc["已签收数量"])


def approve_material_alloc(alloc_id: int) -> dict[str, Any]:
    """审批调配：从来源站点实际锁定库存（并发安全）。

    先沿用该单已经实际锁定的库存，只为缺口加锁；多张单并发审批
    同一站点时按受理先后先到先得，锁定总量不会超过站点可调库存。
    """
    with STORE_LOCK:
        alloc = store.find("material_alloc", alloc_id)
        if alloc is None:
            return {"error": "调配单不存在", "locked_now": 0}
        _refresh_alloc_amounts(alloc)

        station = _resolve_alloc_station(alloc)
        if station is None:
            return {"error": "未找到匹配的来源储备站", "locked_now": 0,
                    "locked_total": alloc["锁定数量"], "owed": alloc["待签收数量"],
                    "station": None, "available_after": None}
        if station.get("status") == "已封存":
            return {"error": "来源站点已封存，无法锁定库存", "locked_now": 0,
                    "locked_total": alloc["锁定数量"], "owed": alloc["待签收数量"],
                    "station": station.get("站点名称"),
                    "available_after": _station_available(station)}

        need = alloc["待签收数量"] - alloc["锁定数量"]
        locked_now = max(0, min(need, _station_available(station)))
        if locked_now:
            station["锁定数量"] = to_int(station.get("锁定数量")) + locked_now
            alloc["锁定数量"] += locked_now
        _refresh_alloc_amounts(alloc)
        return {
            "locked_now": locked_now,
            "locked_total": alloc["锁定数量"],
            "owed": alloc["待签收数量"],
            "station": station.get("站点名称"),
            "available_after": _station_available(station),
        }


def sign_material_alloc(alloc_id: int) -> dict[str, Any]:
    """确认签收：按该单已锁定的数量真实签收并扣减站点库存。

    签收数量与站点真实扣减一致，库存不会扣成负数；未满足的数量
    继续留在原调配单上等候补货。
    """
    with STORE_LOCK:
        alloc = store.find("material_alloc", alloc_id)
        if alloc is None:
            return {"error": "调配单不存在", "signed": 0}
        _refresh_alloc_amounts(alloc)

        qty = alloc["锁定数量"]
        station = _resolve_alloc_station(alloc)
        if station is not None and qty > 0:
            station["现存数量"] = to_int(station.get("现存数量")) - qty
            station["锁定数量"] = to_int(station.get("锁定数量")) - qty
        alloc["锁定数量"] = 0
        alloc["已签收数量"] = to_int(alloc.get("已签收数量")) + qty
        _refresh_alloc_amounts(alloc)
        return {
            "signed": qty,
            "received_total": alloc["已签收数量"],
            "owed": alloc["待签收数量"],
            "station": station.get("站点名称") if station else None,
            "station_stock": to_int(station.get("现存数量")) if station else None,
        }


def check_material_stock(material_name: str, quantity: int) -> dict[str, Any]:
    """检查物资储备站储量是否满足调配需求。

    物资调配消费物资储备数据：可用储量按 现存数量-锁定数量 计算，
    即真正还能调配的数量。
    """
    available = 0
    stations = []
    for station in store.rows("supply_station"):
        if station.get("status") == "已启用" and material_name and material_name in str(station.get("物资品类", "")):
            stock = to_int(station.get("现存数量"))
            usable = _station_available(station)
            available += usable
            stations.append({
                "站点名称": station.get("站点名称"),
                "现存数量": stock,
                "锁定数量": to_int(station.get("锁定数量")),
                "可调配数量": usable,
            })

    sufficient = available >= quantity
    return {
        "请求数量": quantity,
        "可用储量": available,
        "是否充足": sufficient,
        "匹配站点": stations,
        "短缺数量": max(0, quantity - available) if not sufficient else 0,
    }


def get_event_impact(event_id: int) -> dict[str, Any]:
    """查询灾害事件对整个系统的影响范围。

    返回所有关联模块的数据摘要：队伍调度、物资调配、搜救跟踪、
    损失评估、恢复重建等。
    """
    event = store.find("disaster_event", event_id)
    if event is None:
        return {"error": "灾害事件不存在"}

    modules = [
        ("team_deploy", "队伍调度", "队伍名称"),
        ("material_alloc", "物资调配", "物资名称"),
        ("search_rescue", "搜救跟踪", "搜救区域"),
        ("first_aid", "医疗救治", "伤者姓名"),
        ("comm_tower", "通信保障", "站点位置"),
        ("affiliate", "灾民安置", "安置点名称"),
        ("damage", "损失评估", "评估区域"),
        ("restore", "恢复重建", "重建区域"),
        ("volunteer", "志愿者调配", "姓名"),
        ("warning", "预警发布", "预警类型"),
        ("patrol", "区域巡逻", "巡逻区域"),
        ("donation", "社会捐赠", "捐赠方"),
        ("shelter", "避难场所", "场所名称"),
        ("transport", "交通调度", "车辆编号"),
        ("aftermath", "善后工作", "涉及家庭"),
        ("training", "演练管理", "演练主题"),
        ("tech_support", "技术支撑", "技术类型"),
        ("liaison", "对外联络", "联络对象"),
    ]

    result: dict[str, Any] = {
        "灾害事件": event.get("灾害名称"),
        "事件状态": event.get("status"),
        "发生地点": event.get("发生地点"),
        "影响范围": event.get("影响范围"),
        "关联模块": [],
    }

    for module_key, module_name, label_field in modules:
        related = []
        for row in store.rows(module_key):
            if row.get("disaster_event_id") == event_id:
                related.append({
                    "id": row.get("id"),
                    "模块": module_name,
                    "标识": row.get(label_field),
                    "状态": row.get("status"),
                    "待处理": row.get("pending"),
                    "异常": row.get("abnormal"),
                })
        if related:
            result["关联模块"].append({
                "module": module_name,
                "count": len(related),
                "entries": related,
            })

    result["总关联记录数"] = sum(m["count"] for m in result["关联模块"])
    return result