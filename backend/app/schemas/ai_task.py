"""记录任务接口的请求/响应模型。

命令按 `action` 做服务端校验：`confirm` 只允许引用服务端预览（带 previewVersion），
不接受任何营养值或卡路里；`modify` 只接受白名单字段。字段多了不必报错，但绝不会透传。

饮食与运动共用一套命令结构，各自的创建请求单独定义：两者的必填槽位不同，
混成一个模型会让"至少提供一个"的校验失去意义。
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, field_validator, model_validator

TaskAction = Literal[
    "supplement",
    "select_food",
    "select_exercise",
    "modify",
    "confirm",
    "cancel",
]


class DietTaskCreateRequest(BaseModel):
    """显式新建饮食任务。聊天入口也会复用它，把意图槽位直接带进来。"""

    message: str | None = None
    foodName: str | None = None
    quantity: float | None = None
    unit: str | None = None
    quantityG: float | None = None
    mealType: str | None = None
    recordDate: str | None = None
    conversationId: str | None = None

    @field_validator("message")
    @classmethod
    def _strip_message(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        return text or None

    @model_validator(mode="after")
    def _need_something(self) -> "DietTaskCreateRequest":
        if not any((self.foodName, self.message)):
            raise ValueError("至少提供食物名或原始描述")
        return self


class ExerciseTaskCreateRequest(BaseModel):
    """显式新建运动任务。运动没有克数与餐次，只有项目、时长和可选距离。"""

    message: str | None = None
    exerciseName: str | None = None
    durationMin: float | None = None
    distanceKm: float | None = None
    recordDate: str | None = None
    conversationId: str | None = None

    @field_validator("message")
    @classmethod
    def _strip_message(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        return text or None

    @model_validator(mode="after")
    def _need_something(self) -> "ExerciseTaskCreateRequest":
        if not any((self.exerciseName, self.message)):
            raise ValueError("至少提供运动项目或原始描述")
        return self


class TaskResumeRequest(BaseModel):
    """恢复命令。requestId 走 `X-Request-Id` 请求头，不放 body。"""

    expectedVersion: int | None = None
    previewVersion: int | None = None
    action: TaskAction
    text: str | None = None
    foodItemId: int | None = None
    exerciseItemId: int | None = None
    fields: dict[str, Any] | None = None

    @field_validator("text")
    @classmethod
    def _strip_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        return text or None

    @model_validator(mode="after")
    def _check_action_payload(self) -> "TaskResumeRequest":
        if self.action == "supplement" and not self.text:
            raise ValueError("补充内容不能为空")
        if self.action == "select_food" and self.foodItemId is None:
            raise ValueError("请选择食物")
        if self.action == "select_exercise" and self.exerciseItemId is None:
            raise ValueError("请选择运动项目")
        if self.action == "modify" and not self.fields:
            raise ValueError("没有要修改的字段")
        return self


class TaskCommand(TaskResumeRequest):
    """供服务层使用的别名，语义上强调已经过校验。"""
