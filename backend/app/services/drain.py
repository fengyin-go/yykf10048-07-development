"""优雅停服领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class DrainService(BaseModuleService):
    MODULE = "drain"
    ENTITY = "优雅停服"
    OPERATION_TERM = "停服确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["停服时间", "排空窗口", "未完成任务", "恢复方式", "处理结果", "负责人", "附注"]
    REQUIRED_FIELDS = ["停服时间", "排空窗口", "未完成任务"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"停服确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
