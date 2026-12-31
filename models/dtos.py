"""对外接口 DTO 与能力码枚举（Pydantic v2）。

统一启用 populate_by_name，保证 class_type= 与 **{"class": ...} 两种写法行为一致。
"""
from enum import IntEnum
from typing import Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field


class AbilityCode(IntEnum):
    """能力编码枚举。"""
    SCRIPT = 0       # 标签查询话术（已废弃，主链路直接返回空 answer）
    AI_ASSISTANT = 1  # AI 助手：业务跳转 / 电话号 / 缴费意图
    ARTICLE = 2       # 产品宣发：按关键字返回文章 ID 与图文链接


class ChatRequestDTO(BaseModel):
    """POST /api/chat_agent 请求体。"""
    question: str = Field(..., max_length=1000, description="用户输入文字（最长 1000 字符）")
    user: Literal["网格通"] = Field(..., description="确定用户身份，固定（网格通）")
    abilityCode: AbilityCode = Field(..., description="能力编码: 0-话术, 1-AI助手, 2-宣发")

    user_id: Optional[str] = Field(None, description="用户ID，用于上下文")
    phonenum: Optional[str] = Field(None, description="电话号，other.phoneNumber 的兜底来源")
    label1: Optional[str] = Field(None, description="标签1（话术能力历史字段，现未参与匹配）")
    label2: Optional[str] = Field(None, description="标签2（话术能力历史字段，现未参与匹配）")
    history: List[List[str]] = Field(default_factory=list, description="历史聊天记录")


class OtherInfo(BaseModel):
    """AI 助手侧 other 的对象形态。"""
    phoneNumber: Optional[str] = Field(None, description="电话号码")
    money: Optional[str] = Field(None, description="金额")


class ContentDTO(BaseModel):
    """响应内容。other 允许对象（AI 助手）或 JSON 字符串（宣发）。"""
    model_config = ConfigDict(populate_by_name=True)

    type: Optional[str] = Field(None, description="内容描述；异常时为字符串 'None'（历史契约）")
    answer: Union[str, Dict] = Field(..., description="输出内容/跳转ID/电话号码")
    class_type: Optional[int] = Field(
        None, alias="class",
        description="0-话术, 1-单一常规展位跳转, 2-智能宣发, 3-电话号, 4-多个常规展位跳转, 7-单一特殊展位跳转",
    )
    other: Optional[Union[OtherInfo, str]] = Field(None, description="附加参数，对象或 JSON 字符串")


class ChatResponseDTO(BaseModel):
    """统一响应。"""
    question: str = Field(..., description="用户问题回显")
    code: int = Field(..., description="状态码: 0-成功, 1-失败")
    content: Optional[ContentDTO] = Field(None, description="返回内容对象")
    msg: str = Field(..., description="返回信息描述")
