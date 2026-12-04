"""执行器状态领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService, writeback_drain
from app.store import store


class WorkerService(BaseModuleService):
    def after_create(self, entry):
        from datetime import datetime, timedelta
        try:
            last = datetime.strptime(entry.get("上次心跳", ""), "%Y-%m-%d %H:%M")
            if datetime.now() - last > timedelta(seconds=30):
                entry["abnormal"] = True
                for lr in store.rows("lease"):
                    if lr.get("负责人") == entry.get("执行器编号"):
                        lr["status"] = "已撤回"
                        lr["abnormal"] = True
        except:
            pass

    def after_action(self, entry, action):
        # 状态确认必须读取恢复接管单：把该执行器名下停服任务的接管处理结果
        # 回写到停服清单，且不得改动已经由其他执行器接管的任务。
        if action != "状态确认":
            return
        worker_no = str(entry.get("执行器编号", "")).strip()
        from app.services import SERVICES
        recovery = SERVICES.get("recovery")
        if recovery is None:
            return
        for order in store.rows("recovery"):
            if str(order.get("原执行器", "")).strip() != worker_no:
                continue
            task = str(order.get("任务编号", "")).strip()
            owner = recovery.task_owner(task)
            result = str(order.get("处理结果", "") or "").strip() or (
                f"任务 {task} 恢复接管单状态：{order.get('status')}"
            )
            if owner and owner != worker_no:
                result = f"{result}；状态确认核对：任务实际负责人为 {owner}，维持不变"
            writeback_drain(task, result)

    MODULE = "worker"
    ENTITY = "执行器"
    OPERATION_TERM = "状态确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["执行器编号", "运行状态", "当前任务", "上次心跳", "负责人", "附注"]
    REQUIRED_FIELDS = ["执行器编号", "运行状态", "当前任务"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"状态确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
