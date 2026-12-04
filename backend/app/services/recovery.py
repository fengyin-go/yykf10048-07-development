"""恢复接管单领域服务。

优雅停服后，恢复网关凭恢复接管单接回排空窗口内未完成的任务。核心约束：

- 停服后未完成任务必须保留原租约关联：接管单全程记录「关联租约」，
  接管成功也只改租约负责人，不换租约编号。
- 原执行器接单回执迟到、且可能离线继续工作时，尚未核清的任务不能标为可再发：
  接管单进入「待核清」，租约登记守卫据此拒绝再发登记。
- 同一份接管单重复提交只认一次办结：已办结/已撤回的单子重送，
  原样返回第一次的办结结果，不产生任何二次副作用。
"""
from __future__ import annotations

from app.services.base import BaseModuleService, DomainReject, writeback_drain
from app.store import store

# 回执处于这些状态时，说明原执行器已经实际开工，不能把任务再发给别人。
STARTED_RECEIPT_STATES = ("已确认", "已开工", "已补报")
# 接管单上明确登记原执行器未开工、可安全换手的回执情况。
NOT_STARTED_RECEIPT_STATES = ("未开工", "无接单记录", "无回执")


class RecoveryService(BaseModuleService):
    MODULE = "recovery"
    ENTITY = "恢复接管单"
    OPERATION_TERM = "接管提交"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "接管单编号", "关联租约", "任务编号", "原执行器", "接管执行器",
        "回执情况", "处理结果", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["接管单编号", "关联租约", "任务编号", "原执行器", "接管执行器", "回执情况"]
    STATUS_ORDER = ["草稿", "待核清", "已办结", "已撤回"]
    ACTION_RULES = {"提交接管": "待核清", "办结确认": "已办结", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---- 动作 ----
    def _run_action(self, entry_id: int, action: str) -> tuple[dict | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action not in self.ACTION_RULES:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 幂等：同一份接管单重送，只认一次办结，原样回第一次的结果。
        if entry["status"] in ("已办结", "已撤回"):
            return entry, f"接管单已办结，原处理结果：{entry.get('处理结果') or entry['status']}"

        if action == "撤回记录":
            entry["status"] = "已撤回"
            entry["pending"] = False
            entry["abnormal"] = True
            self.after_action(entry, action)
            return entry, "恢复接管单已撤回"

        if action == "办结确认":
            # 人工核清办结：没有开工凭证前仍不标可再发，保留原租约关联。
            self._finish_hold(entry)
            return entry, f"恢复接管单已办结：{entry['处理结果']}"

        # action == "提交接管"
        return self._submit(entry)

    def _submit(self, entry: dict) -> tuple[dict, str]:
        task = str(entry.get("任务编号", "")).strip()
        original = str(entry.get("原执行器", "")).strip()
        target = str(entry.get("接管执行器", "")).strip()
        lease_no = str(entry.get("关联租约", "")).strip()
        receipt = str(entry.get("回执情况", "")).strip()
        lease = self._find_lease(lease_no)

        # 已由其他执行器接管的任务不能再次交还（也不能被重复接管）。
        if lease is not None:
            current_owner = str(lease.get("负责人", "")).strip()
            if current_owner and current_owner != original:
                if current_owner == target:
                    raise DomainReject(f"任务 {task} 已由 {target} 接管，无需重复提交接管单")
                raise DomainReject(
                    f"任务 {task} 已由其他执行器 {current_owner} 接管，不能再次交还 {target}"
                )

        if self._has_started_evidence(lease_no):
            # 回执（含迟到补报）证明原执行器已开工：其离线工作成果受保护，
            # 任务不标可再发，租约仍挂原执行器。
            self._finish_started(entry)
            return entry, f"恢复接管单已办结：{entry['处理结果']}"

        if receipt in NOT_STARTED_RECEIPT_STATES:
            # 已核清原执行器未开工：可安全换手，租约编号保留、负责人改为接管执行器。
            self._finish_reassign(entry)
            return entry, f"恢复接管单已办结：{entry['处理结果']}"

        # 回执迟到/缺失且原执行器可能离线继续工作：挂起待核清，禁止再发。
        entry["status"] = "待核清"
        entry["pending"] = True
        entry["abnormal"] = True
        entry["处理结果"] = (
            f"任务 {task} 接单回执未核清，暂缓再发；保留原租约 {lease_no}（{original}）"
        )
        writeback_drain(task, entry["处理结果"])
        return entry, f"任务 {task} 尚未核清，恢复接管单挂起待核清，未标记可再发"

    # ---- 办结分支 ----
    def _finish_started(self, entry: dict) -> None:
        task = str(entry.get("任务编号", "")).strip()
        original = str(entry.get("原执行器", "")).strip()
        target = str(entry.get("接管执行器", "")).strip()
        lease_no = str(entry.get("关联租约", "")).strip()
        entry["status"] = "已办结"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["处理结果"] = (
            f"任务 {task} 已核清原执行器 {original} 开工，维持原租约 {lease_no}，"
            f"实际负责人 {original}，不再发往 {target}"
        )
        writeback_drain(task, entry["处理结果"])

    def _finish_reassign(self, entry: dict) -> None:
        task = str(entry.get("任务编号", "")).strip()
        original = str(entry.get("原执行器", "")).strip()
        target = str(entry.get("接管执行器", "")).strip()
        lease_no = str(entry.get("关联租约", "")).strip()
        leases = store.rows("lease")
        for row in leases:
            if str(row.get("租约编号", "")).strip() == lease_no:
                row["负责人"] = target
                row["附注"] = f"恢复接管：原执行器 {original}，现执行器 {target}，租约编号不变"
        store.save("lease", leases)
        entry["status"] = "已办结"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["处理结果"] = (
            f"任务 {task} 核清未开工，由 {target} 凭原租约 {lease_no} 接管，"
            f"原租约关联保留（原执行器 {original}）"
        )
        writeback_drain(task, entry["处理结果"])

    def _finish_hold(self, entry: dict) -> None:
        task = str(entry.get("任务编号", "")).strip()
        original = str(entry.get("原执行器", "")).strip()
        lease_no = str(entry.get("关联租约", "")).strip()
        entry["status"] = "已办结"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["处理结果"] = (
            f"任务 {task} 人工办结时仍未取得开工凭证，保留原租约 {lease_no}（{original}），"
            "维持暂缓再发，待原执行器补报后核清"
        )
        writeback_drain(task, entry["处理结果"])

    # ---- 查询辅助 ----
    def _find_lease(self, lease_no: str) -> dict | None:
        return next(
            (row for row in store.rows("lease") if str(row.get("租约编号", "")).strip() == lease_no),
            None,
        )

    def _has_started_evidence(self, lease_no: str) -> bool:
        """回执核验模块里该租约是否已有「已开工」类凭证（含迟到补报）。"""
        for row in store.rows("callback"):
            if str(row.get("关联租约", "")).strip() != lease_no:
                continue
            if str(row.get("回执状态", "")).strip() in STARTED_RECEIPT_STATES:
                return True
        return False

    def is_pending(self, task: str) -> bool:
        """任务是否仍处于未核清、不可再发状态。"""
        return any(
            str(row.get("任务编号", "")).strip() == task and row.get("status") == "待核清"
            for row in store.rows(self.MODULE)
        )

    def pending_tasks(self) -> set[str]:
        """仍未核清、不可再发的停服任务编号集合，供租约登记守卫读取。"""
        return {
            str(row.get("任务编号", "")).strip()
            for row in store.rows(self.MODULE)
            if row.get("status") == "待核清" and row.get("任务编号")
        }

    def task_owner(self, task: str) -> str | None:
        """查任务实际负责人：以租约表当前负责人为准（接管成功只改负责人不改编号），
        租约缺失时回退到接管单登记的原执行器。"""
        rows = [
            row for row in store.rows(self.MODULE)
            if str(row.get("任务编号", "")).strip() == task
        ]
        if not rows:
            return None
        lease_no = str(rows[0].get("关联租约", "")).strip()
        lease = self._find_lease(lease_no)
        if lease is not None and lease.get("负责人"):
            return str(lease["负责人"]).strip()
        return str(rows[0].get("原执行器", "")).strip() or None
