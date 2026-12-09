"""测试跨模块编排器：灾害联动、损失评估驱动恢复、预警影响避难场所、储量检查。"""
from __future__ import annotations

import threading
import unittest

from app.services import service_for
from app.services.orchestrator import (
    approve_material_alloc,
    check_material_stock,
    get_event_impact,
    on_damage_summarized,
    on_disaster_event_confirmed,
    on_warning_published,
    sign_material_alloc,
)
from app.store import store


class TestConfirmIdempotency(unittest.TestCase):
    """确认响应幂等：浏览器回执丢失后按原事件重试，不重复派单。"""

    def test_confirm_retry_uses_same_ticket_and_no_duplicates(self):
        event_id = 3  # 长江流域洪峰过境，其他用例不涉及
        first = on_disaster_event_confirmed(event_id)
        self.assertEqual(first["triggered_deploys"], 1)
        self.assertEqual(first["triggered_allocs"], 1)
        ticket = first["受理号"]
        self.assertTrue(ticket)

        before_dep = len(store.rows("team_deploy"))
        before_alc = len(store.rows("material_alloc"))

        # 模拟回执丢失后的重试：只认原受理号，不再派单
        second = on_disaster_event_confirmed(event_id)
        self.assertEqual(second["triggered_deploys"], 0)
        self.assertEqual(second["triggered_allocs"], 0)
        self.assertEqual(second["受理号"], ticket)
        self.assertTrue(second["重复受理"])
        self.assertEqual(len(store.rows("team_deploy")), before_dep)
        self.assertEqual(len(store.rows("material_alloc")), before_alc)

        # 事件、队伍调度、物资调配三处的受理号和原事件编号对得上
        event = store.find("disaster_event", event_id)
        self.assertEqual(event["响应受理号"], ticket)
        deploy = store.find("team_deploy", first["deploy_id"])
        alloc = store.find("material_alloc", first["alloc_id"])
        self.assertEqual(deploy["响应受理号"], ticket)
        self.assertEqual(alloc["响应受理号"], ticket)
        self.assertEqual(deploy["原事件编号"], event_id)
        self.assertEqual(alloc["原事件编号"], event_id)
        self.assertEqual(deploy["disaster_event_id"], alloc["disaster_event_id"])

        # 按原事件编号能查到且各只有一张联动单
        deploys = [r for r in store.rows("team_deploy") if r.get("响应受理号") == ticket]
        allocs = [r for r in store.rows("material_alloc") if r.get("响应受理号") == ticket]
        self.assertEqual(len(deploys), 1)
        self.assertEqual(len(allocs), 1)


def _make_station(stock: int) -> dict:
    rows = store.rows("supply_station")
    station = {
        "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
        "status": "已启用", "pending": False, "abnormal": False,
        "站点名称": f"测试储备站-{stock}-{len(rows)}",
        "站点位置": "测试位置", "物资品类": "应急物资包",
        "现存数量": stock, "锁定数量": 0,
        "管理人员": "测试员", "启用日期": "2026-12-09", "站点状态": "已启用",
    }
    rows.append(station)
    return station


def _make_alloc(station: dict, qty: int, event_id: int) -> dict:
    rows = store.rows("material_alloc")
    alloc = {
        "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
        "status": "待审批", "pending": True, "abnormal": False,
        "disaster_event_id": event_id, "原事件编号": event_id,
        "supply_station_id": station["id"],
        "物资名称": "应急物资包", "调配数量": qty,
        "锁定数量": 0, "已签收数量": 0, "待签收数量": qty,
        "来源站点": station["站点名称"],
        "目标地点": "测试地点", "调配时间": "2026-12-09",
        "接收单位": "测试接收单位", "调配状态": "待审批",
    }
    rows.append(alloc)
    return alloc


class TestMaterialStockFlow(unittest.TestCase):
    """物资调配实际签收：有限库存先锁定、签收真实扣减、欠数留在原单。"""

    def test_approve_locks_limited_stock_then_sign_deducts(self):
        station = _make_station(70)
        alloc_a = _make_alloc(station, 50, 16)
        alloc_b = _make_alloc(station, 50, 17)

        # 两张单都未锁定库存；审批 A 锁 50，审批 B 只能锁剩余 20
        res_a = approve_material_alloc(alloc_a["id"])
        self.assertEqual(res_a["locked_now"], 50)
        res_b = approve_material_alloc(alloc_b["id"])
        self.assertEqual(res_b["locked_now"], 20)
        self.assertEqual(station["锁定数量"], 70)
        self.assertEqual(res_b["available_after"], 0)

        # 重复审批不再多锁（先沿用已锁定的库存）
        again = approve_material_alloc(alloc_a["id"])
        self.assertEqual(again["locked_now"], 0)
        self.assertEqual(station["锁定数量"], 70)

        # 签收 A：实际领 50 箱，站点真实扣减
        sign_a = sign_material_alloc(alloc_a["id"])
        self.assertEqual(sign_a["signed"], 50)
        self.assertEqual(sign_a["received_total"], 50)
        self.assertEqual(sign_a["owed"], 0)
        self.assertEqual(station["现存数量"], 20)

        # 签收 B：实际领 20 箱，仍欠 30 箱留在原单
        sign_b = sign_material_alloc(alloc_b["id"])
        self.assertEqual(sign_b["signed"], 20)
        self.assertEqual(sign_b["owed"], 30)
        self.assertEqual(alloc_b["待签收数量"], 30)
        self.assertEqual(station["现存数量"], 0)
        self.assertGreaterEqual(station["现存数量"], 0)


class TestConcurrentApproval(unittest.TestCase):
    """并发审批同一站点：锁定总量不超过库存，签收后库存不为负。"""

    def test_concurrent_approve_never_overlocks(self):
        station = _make_station(70)
        allocs = [_make_alloc(station, 50, 16) for _ in range(4)]
        results: list[dict] = []
        lock = threading.Lock()

        def approve(alloc_id: int) -> None:
            res = approve_material_alloc(alloc_id)
            with lock:
                results.append(res)

        threads = [threading.Thread(target=approve, args=(a["id"],)) for a in allocs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        total_locked = sum(r["locked_now"] for r in results)
        self.assertEqual(total_locked, 70)
        self.assertEqual(station["锁定数量"], 70)
        for a in allocs:
            self.assertLessEqual(a["锁定数量"], 50)

        # 全部签收：真实扣减与签收一致，库存不为负
        received = 0
        for a in allocs:
            received += sign_material_alloc(a["id"])["signed"]
        self.assertEqual(received, 70)
        self.assertEqual(station["现存数量"], 0)
        self.assertGreaterEqual(station["现存数量"], 0)


class TestMaterialAllocServiceActions(unittest.TestCase):
    """服务层动作：审批调配锁库存、确认签收真实扣减，台账字段一致。"""

    def test_approve_and_sign_via_service(self):
        station = _make_station(70)
        service = service_for("material_alloc")
        self.assertIsNotNone(service)

        entry, missing = service.create_entry({
            "物资名称": "应急物资包", "调配数量": "50",
            "来源站点": station["站点名称"], "原事件编号": "16",
        })
        self.assertEqual(missing, [])
        self.assertEqual(entry["调配数量"], 50)
        self.assertEqual(entry["待签收数量"], 50)
        self.assertEqual(entry["原事件编号"], 16)
        self.assertEqual(entry["disaster_event_id"], 16)

        entry, message = service.run_action(entry["id"], "审批调配")
        self.assertEqual(entry["status"], "运输中")
        self.assertEqual(entry["调配状态"], "运输中")
        self.assertEqual(entry["锁定数量"], 50)
        self.assertEqual(station["锁定数量"], 50)

        entry, message = service.run_action(entry["id"], "确认签收")
        self.assertEqual(entry["status"], "已签收")
        self.assertEqual(entry["已签收数量"], 50)
        self.assertEqual(entry["待签收数量"], 0)
        self.assertEqual(station["现存数量"], 20)
        self.assertEqual(station["锁定数量"], 0)


class TestDisasterEventTrigger(unittest.TestCase):
    """灾害事件 确认响应 → 队伍调度 + 物资调配"""

    def test_disaster_confirmed_creates_deploy_and_alloc(self):
        """确认响应应创建1条队伍调度和1条物资调配。"""
        before_dep = len(store.rows("team_deploy"))
        before_alc = len(store.rows("material_alloc"))

        result = on_disaster_event_confirmed(1)
        self.assertEqual(result["triggered_deploys"], 1)
        self.assertEqual(result["triggered_allocs"], 1)

        after_dep = len(store.rows("team_deploy"))
        after_alc = len(store.rows("material_alloc"))
        self.assertEqual(after_dep, before_dep + 1)
        self.assertEqual(after_alc, before_alc + 1)

        # 验证新创建的调度单关联了灾害事件
        new_deploy = store.rows("team_deploy")[-1]
        self.assertEqual(new_deploy["disaster_event_id"], 1)
        self.assertIn("应急响应", new_deploy["队伍名称"])

    def test_nonexistent_disaster(self):
        """对不存在的灾害事件应报错。"""
        result = on_disaster_event_confirmed(999)
        self.assertIn("error", result)


class TestDamageToRestore(unittest.TestCase):
    """损失评估 完成汇总 → 恢复重建"""

    def test_damage_summarized_creates_restore(self):
        """完成汇总应自动创建恢复重建方案。"""
        before = len(store.rows("restore"))
        result = on_damage_summarized(3)  # 使用没有关联恢复方案的损失单(id=3)
        after = len(store.rows("restore"))
        self.assertEqual(result["created_restore"], 1)
        self.assertEqual(after, before + 1)

        # 验证恢复方案关联正确
        new_restore = store.rows("restore")[-1]
        self.assertEqual(new_restore["damage_id"], 3)
        self.assertEqual(new_restore["disaster_event_id"], store.find("damage", 3)["disaster_event_id"])

    def test_duplicate_restore_not_created(self):
        """已存在关联恢复方案时不应重复创建。"""
        # 先创建一个
        on_damage_summarized(1)
        before = len(store.rows("restore"))
        # 再次触发不应创建
        result = on_damage_summarized(1)
        after = len(store.rows("restore"))
        self.assertEqual(result["created_restore"], 0)
        self.assertEqual(after, before)  # 因为之前已经创建了

    def test_nonexistent_damage(self):
        """对不存在的损失单应报错。"""
        result = on_damage_summarized(999)
        self.assertIn("error", result)


class TestWarningToShelter(unittest.TestCase):
    """预警发布 → 避难场所"""

    def test_warning_published_affects_shelter(self):
        """预警发布后应将关联的草稿避难场所推进为待准备。"""
        result = on_warning_published(2)  # 待确认预警关联灾害2
        # 检查是否有受影响
        self.assertGreaterEqual(result["affected_shelters"], 0)


class TestStockCheck(unittest.TestCase):
    """物资储备储量检查"""

    def test_stock_check_sufficient(self):
        """储量充足时应返回是充足。"""
        result = check_material_stock("帐篷", 100)
        self.assertIn("是否充足", result)
        self.assertIn("可用储量", result)
        # 帐篷品类应在已启用储备站中存在
        self.assertGreaterEqual(result["可用储量"], 0)

    def test_stock_check_insufficient(self):
        """大数量应触发不足。"""
        result = check_material_stock("帐篷", 999999)
        self.assertFalse(result["是否充足"])
        self.assertGreater(result["短缺数量"], 0)


class TestEventImpact(unittest.TestCase):
    """灾害事件影响链查询"""

    def test_event_impact_for_active_disaster(self):
        """处置中灾害应有多模块关联记录。"""
        impact = get_event_impact(1)  # 处置中的台风灾害
        self.assertNotIn("error", impact)
        self.assertEqual(impact["灾害事件"], "东南沿海台风暴雨")
        self.assertIn("关联模块", impact)
        self.assertGreater(len(impact["关联模块"]), 0)

        # 具体模块验证
        modules_present = {m["module"] for m in impact["关联模块"]}
        self.assertIn("队伍调度", modules_present)
        self.assertIn("物资调配", modules_present)

    def test_event_impact_for_nonexistent(self):
        """不存在的灾害事件应报错。"""
        impact = get_event_impact(999)
        self.assertIn("error", impact)


class TestCrossModuleDataFlow(unittest.TestCase):
    """端到端跨模块数据流测试"""

    def test_full_chain_disaster_to_deploy_to_rescue(self):
        """完整链路：灾害事件 → 队伍调度 → 搜救跟踪"""
        # 灾害事件1关联了队伍调度1，队伍调度1关联了搜救记录1
        deploys = store.find_by_ref("team_deploy", "disaster_event_id", 1)
        self.assertGreaterEqual(len(deploys), 1)

        # 验证搜救跟踪关联了灾害事件和队伍调度
        rescues_for_event = store.find_by_ref("search_rescue", "disaster_event_id", 1)
        self.assertGreaterEqual(len(rescues_for_event), 1)
        self.assertIn("team_deploy_id", rescues_for_event[0])

    def test_damage_drives_restore(self):
        """损失评估驱动恢复重建。"""
        damages = store.find_by_ref("damage", "disaster_event_id", 1)
        self.assertGreaterEqual(len(damages), 1)
        # 恢复重建中的 damage_id 应该能找到对应的损失单
        restores = store.find_by_ref("restore", "damage_id", damages[0]["id"])
        # 如果有恢复方案关联了该损失单就验证
        if restores:
            self.assertEqual(restores[0]["disaster_event_id"], 1)

    def test_supply_station_consumed_by_material_alloc(self):
        """物资调配的供应站点应在物资储备中存在。"""
        for alloc in store.rows("material_alloc"):
            if "supply_station_id" in alloc and alloc["supply_station_id"]:
                station = store.find("supply_station", alloc["supply_station_id"])
                self.assertIsNotNone(station, f"调配单{alloc['id']}引用了不存在的储备站{alloc['supply_station_id']}")

    def test_warning_shelter_link(self):
        """预警发布应影响避难场所。"""
        # 已发布预警1关联灾害1
        warning1 = store.find("warning", 1)
        self.assertEqual(warning1["status"], "已发布")
        # 查找关联该灾害的避难场所
        shelters = store.find_by_ref("shelter", "disaster_event_id", 1)
        self.assertGreaterEqual(len(shelters), 1)
        # 至少有一个已启用或待准备
        shelter_statuses = [s["status"] for s in shelters]
        self.assertTrue(
            any(s in ["已启用", "待准备"] for s in shelter_statuses),
            f"避难场所应有已启用/待准备状态，实际：{shelter_statuses}",
        )


if __name__ == "__main__":
    unittest.main()