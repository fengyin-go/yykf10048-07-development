# 优雅停服恢复接管：跨模块业务故事测试
# W2 排空挂 T4（回执迟到）、W3 接手 T5；接管单保留原租约、未核清不标可再发、
# 重送幂等只认一次办结、已被接管的任务不能交还原执行器。
import pytest

from app.services import SERVICES
from app.services.base import DomainReject
from app.store import store


def _row(module, **fields):
    rows = store.rows(module)
    entry = {"id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
             "status": "草稿", "pending": True, "abnormal": False}
    entry.update(fields)
    rows.append(entry)
    return entry


def _save(module):
    store.save(module, store.rows(module))


class TestRecoveryTakeover:
    def _seed_drain_window(self):
        """构造停服窗口：W2 挂着 T4，队列里还有 W2 未接单的 T5。"""
        with store.edit("lease"):
            lease_t4 = _row("lease", 租约编号="LEAS-T4", 任务类型="T4",
                           分配时间="2026-12-04 09:00", 过期时间="2026-12-04 10:00",
                           负责人="W2", 附注="")
            lease_t5 = _row("lease", 租约编号="LEAS-T5", 任务类型="T5",
                           分配时间="2026-12-04 09:05", 过期时间="2026-12-04 10:05",
                           负责人="W2", 附注="")
            _save("lease")
        with store.edit("drain"):
            _row("drain", 停服时间="2026-12-04 09:30", 排空窗口="30分钟",
                 未完成任务="T4,T5", 恢复方式="恢复接管单", 处理结果="",
                 负责人="值班人", 附注="")
            _save("drain")
        with store.edit("worker"):
            _row("worker", 执行器编号="W2", 运行状态="排空中", 当前任务="T4",
                 上次心跳="2099-01-01 00:00", 负责人="W2", 附注="")
            _row("worker", 执行器编号="W3", 运行状态="在线", 当前任务="",
                 上次心跳="2099-01-01 00:00", 负责人="W3", 附注="")
            _save("worker")
        return lease_t4, lease_t5

    def _create_recovery(self, order_no, lease_no, task, original, target, receipt):
        entry, missing = SERVICES["recovery"].create_entry({
            "接管单编号": order_no, "关联租约": lease_no, "任务编号": task,
            "原执行器": original, "接管执行器": target, "回执情况": receipt,
            "负责人": "恢复网关", "附注": "",
        })
        assert not missing
        return entry

    def test_full_recovery_story(self):
        self._seed_drain_window()

        # ① 先让 W3 接手 T5（T5 核清为未开工），再做 W2 的状态确认。
        order_t5 = self._create_recovery("RECV-T5", "LEAS-T5", "T5", "W2", "W3", "未开工")
        result, message = SERVICES["recovery"].run_action(order_t5["id"], "提交接管")
        assert result is not None and result["status"] == "已办结"
        # T5 仍由 W3 负责，且租约编号不变（保留原租约关联）。
        lease_t5 = next(r for r in store.rows("lease") if r["租约编号"] == "LEAS-T5")
        assert lease_t5["负责人"] == "W3"
        assert lease_t5["租约编号"] == "LEAS-T5"
        drain_row = next(r for r in store.rows("drain") if "T5" in r["未完成任务"])
        assert "W3" in drain_row["处理结果"] and "LEAS-T5" in drain_row["处理结果"]

        # ② W2 离线前已开始 T4，但接单回执丢失：W3 同时请求接手，必须挂起待核清。
        order_t4 = self._create_recovery("RECV-T4", "LEAS-T4", "T4", "W2", "W3", "回执丢失")
        result, message = SERVICES["recovery"].run_action(order_t4["id"], "提交接管")
        assert result["status"] == "待核清"
        assert result["abnormal"] is True
        # T4 租约仍挂 W2，没有被改成 W3，也没有被标成可再发。
        lease_t4 = next(r for r in store.rows("lease") if r["租约编号"] == "LEAS-T4")
        assert lease_t4["负责人"] == "W2"

        # ③ 从租约分配给 W3 登记 T4 须明确暂缓（未核清不得再发）。
        with pytest.raises(DomainReject) as exc:
            SERVICES["lease"].create_entry({
                "租约编号": "LEAS-T4-REDISPATCH", "任务类型": "T4",
                "分配时间": "2026-12-04 09:40", "负责人": "W3", "附注": "",
            })
        assert "暂缓再发" in str(exc.value)

        # ④ 登记独立的 T7 能成功（不属于停服未完成任务）。
        t7, missing = SERVICES["lease"].create_entry({
            "租约编号": "LEAS-T7", "任务类型": "T7",
            "分配时间": "2026-12-04 09:45", "负责人": "W3", "附注": "",
        })
        assert not missing and t7 is not None
        assert t7["负责人"] == "W3"

        # ⑤ 已由 W3 接管的 T5 不能再次交还 W2。
        with pytest.raises(DomainReject) as exc:
            SERVICES["lease"].create_entry({
                "租约编号": "LEAS-T5-BACK", "任务类型": "T5",
                "分配时间": "2026-12-04 09:46", "负责人": "W2", "附注": "",
            })
        assert "W3" in str(exc.value) and "接管" in str(exc.value)

        # 值班人可以从租约分配给 W2 登记新任务（独立任务不受影响）。
        t6, missing = SERVICES["lease"].create_entry({
            "租约编号": "LEAS-T6", "任务类型": "T6",
            "分配时间": "2026-12-04 09:47", "负责人": "W2", "附注": "",
        })
        assert not missing and t6 is not None and t6["负责人"] == "W2"

        # ⑥ 做 W2 的状态确认：读取恢复接管单并回写停服清单，T5 负责人维持 W3。
        w2 = next(r for r in store.rows("worker") if r["执行器编号"] == "W2")
        result, _ = SERVICES["worker"].run_action(w2["id"], "状态确认")
        assert result is not None and result["status"] == "已确认"
        lease_t5_after = next(r for r in store.rows("lease") if r["租约编号"] == "LEAS-T5")
        assert lease_t5_after["负责人"] == "W3"
        drain_row = next(r for r in store.rows("drain") if "T4" in r["未完成任务"])
        assert "T4" in drain_row["处理结果"] and "T5" in drain_row["处理结果"]

        # ⑦ W2 重连补报 T4 接单回执（迟到凭证）。
        with store.edit("callback"):
            _row("callback", 回执编号="CALL-T4-LATE", 关联租约="LEAS-T4",
                 回执状态="已补报", 回执时间="2026-12-04 09:50",
                 负责人="W2", 附注="W2 重连补报")
            _save("callback")

        # ⑧ 重送同一份恢复接管单：第一次仍按待核清单重新裁决，办结后取回原结果。
        first_result, first_msg = SERVICES["recovery"].run_action(order_t4["id"], "提交接管")
        assert first_result["status"] == "已办结"
        assert "W2" in first_result["处理结果"] and "LEAS-T4" in first_result["处理结果"]
        # T4 的实际负责人仍是 W2，租约没有换手。
        lease_t4_after = next(r for r in store.rows("lease") if r["租约编号"] == "LEAS-T4")
        assert lease_t4_after["负责人"] == "W2"
        owner = SERVICES["recovery"].task_owner("T4")
        assert owner == "W2"

        # ⑨ 重复提交同一份接管单只认一次办结：原样回第一次结果，无二次副作用。
        drain_before = next(r for r in store.rows("drain") if "T4" in r["未完成任务"])["处理结果"]
        again_result, again_msg = SERVICES["recovery"].run_action(order_t4["id"], "提交接管")
        assert again_result["id"] == order_t4["id"]
        assert again_result["处理结果"] == first_result["处理结果"]
        assert "原处理结果" in again_msg
        drain_after = next(r for r in store.rows("drain") if "T4" in r["未完成任务"])["处理结果"]
        assert drain_before == drain_after

        # ⑩ 已办结后仍不允许把 T4 再发给 W3（原执行器已核清开工）。
        with pytest.raises(DomainReject):
            SERVICES["lease"].create_entry({
                "租约编号": "LEAS-T4-AGAIN", "任务类型": "T4",
                "分配时间": "2026-12-04 09:55", "负责人": "W3", "附注": "",
            })

        # 接管单全程保留原租约关联。
        stored_order = SERVICES["recovery"].get_entry(order_t4["id"])
        assert stored_order["关联租约"] == "LEAS-T4"

    def test_duplicate_takeover_application_rejected(self):
        self._seed_drain_window()
        order = self._create_recovery("RECV-DUP", "LEAS-T5", "T5", "W2", "W3", "未开工")
        result, _ = SERVICES["recovery"].run_action(order["id"], "提交接管")
        assert result["status"] == "已办结"
        # 此时再提交一份把同一任务交给同一接管人的单子，应被领域规则拒绝。
        dup = self._create_recovery("RECV-DUP2", "LEAS-T5", "T5", "W2", "W3", "未开工")
        with pytest.raises(DomainReject) as exc:
            SERVICES["recovery"].run_action(dup["id"], "提交接管")
        assert "已由 W3 接管" in str(exc.value)

    def test_manual_finish_keeps_original_lease(self):
        self._seed_drain_window()
        order = self._create_recovery("RECV-MANUAL", "LEAS-T4", "T4", "W2", "W3", "回执丢失")
        held, _ = SERVICES["recovery"].run_action(order["id"], "提交接管")
        assert held["status"] == "待核清"
        done, _ = SERVICES["recovery"].run_action(order["id"], "办结确认")
        assert done["status"] == "已办结"
        assert "LEAS-T4" in done["处理结果"]
        lease = next(r for r in store.rows("lease") if r["租约编号"] == "LEAS-T4")
        assert lease["负责人"] == "W2"  # 未核清前人工办结也不换手、不标可再发
        # 人工办结后重送仍是幂等的。
        again, msg = SERVICES["recovery"].run_action(order["id"], "提交接管")
        assert again["status"] == "已办结" and "原处理结果" in msg
