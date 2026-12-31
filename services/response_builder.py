"""统一响应构造：全站只经此处产出 ChatResponseDTO。"""
import json
from typing import Dict, Optional, Union

from models.dtos import ChatResponseDTO, ContentDTO, OtherInfo


def success_response(
        question: str,
        answer: Union[str, Dict],
        type_val: str = None,
        class_type: int = 0,
        other: Optional[Union[OtherInfo, str]] = None,
        msg: str = "success",
) -> ChatResponseDTO:
    return ChatResponseDTO(
        question=question,
        code=0,
        content=ContentDTO(type=type_val, answer=answer, class_type=class_type, other=other),
        msg=msg,
    )


def error_response(
        question: str,
        error_msg: str,
        type_val: str = "None",
        answer: str = "系统异常",
) -> ChatResponseDTO:
    return ChatResponseDTO(
        question=question,
        code=1,
        content=ContentDTO(type=type_val, answer=answer, class_type=0),
        msg=error_msg,
    )


def article_other_json(imagelink: str, jumplink: str, title: str,
                       phone_number: str = None) -> str:
    """宣发 other 固定为 JSON 字符串；phoneNumber 只追加键，不覆盖图文信息。"""
    data = {"imagelink": imagelink, "jumplink": jumplink, "title": title}
    if phone_number:
        data["phoneNumber"] = phone_number
    return json.dumps(data, ensure_ascii=False)
