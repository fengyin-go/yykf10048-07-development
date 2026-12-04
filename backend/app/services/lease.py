"""租约分配领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService, DomainReject
from app.store import store


class LeaseService(BaseModuleService):
    def create_entry(self, values: dict) -> tuple[dict | None, list[str]]:
        with store.edit(self.MODULE):
            return self._guarded_create(values)

    def _guarded_create(self, values: dict) -> tuple[dict | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        task = str(values.get("任务类型", "")).strip()
        target_owner = str(values.get("负责人", "")).strip()
        recovery = self._recovery_service()

        # 停服后未核清的任务不能标为可再发：租约登记直接拦下。
        if recovery is not None and recovery.is_pending(task):
            raise DomainReject(
                f"任务 {task} 接单回执尚未核清，恢复接管单处于待核清，暂缓再发；"
                "请先核清原执行器是否已开工"
            )

        # 已由其他执行器接管的任务不能再次交还：以接管单关联租约的现负责人为准。
        if recovery is not None:
            owner = recovery.task_owner(task)
            if owner and owner != target_owner:
                raise DomainReject(
                    f"任务 {task} 已由执行器 {owner} 接管，不能再次交还 {target_owner}"
                )

        return self._create_entry(values)

    @staticmethod
    def _recovery_service():
        # 延迟导入，避免服务注册阶段的循环依赖。
        from app.services import SERVICES
        return SERVICES.get("recovery")

    def after_create(self, entry):
        ttype = entry.get("任务类型", "")
        for row in store.rows("quota"):
            if row.get("配额名称", "") == ttype:
                rem = int(row.get("剩余额度", 0))
                if rem <= 0:
                    entry["abnormal"] = True
                    entry["附注"] = "配额已用完"
                else:
                    row["剩余额度"] = str(rem - 1)
                break

    def after_action(self, entry, action):
        if action == "回收确认" or entry.get("status") == "已撤回":
            dr = store.rows("deadletter")
            did = max((int(r.get("id", 0)) for r in dr), default=0) + 1
            dr.append({"id": did, "死信编号": f"DL-{entry['id']}",
                "原始队列": entry.get("任务类型", ""), "失败原因": "租约超时未确认",
                "重投次数": 0, "负责人": entry.get("负责人", ""), "附注": "",
                "status": "草稿", "pending": True, "abnormal": True})
    MODULE = "lease"
    ENTITY = "租约"
    OPERATION_TERM = "租约确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["租约编号", "任务类型", "分配时间", "过期时间", "负责人", "附注"]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "分配时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"租约确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
