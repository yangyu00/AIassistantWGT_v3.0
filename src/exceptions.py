"""异常收敛：所有参数校验错误与内部异常都转成 HTTP 200 的统一响应结构。

import 期只依赖 fastapi（见 requirements.txt 在线侧）。响应构造函数由装配层
main.py 注入，公共设施包 src 不再以任何形式反向依赖业务层 services。
"""
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


def _json(dto) -> JSONResponse:
    return JSONResponse(content=jsonable_encoder(dto, by_alias=True))


def register_errors_handlers(app: FastAPI, error_response) -> None:
    """error_response 由 main.py 注入（services.response_builder.error_response）。"""
    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        try:
            req_json = await request.json()
            question = req_json.get("question", "") if isinstance(req_json, dict) else ""
        except Exception:
            question = ""

        for error in exc.errors():
            if "abilityCode" in str(error):
                return _json(error_response(question, "abilityCode参数输入错误，请输入0或1或2",
                                            answer="abilityCode参数输入错误，请输入0或1或2"))
        return _json(error_response(question, "参数校验错误", answer="参数校验错误"))

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        # 内部异常不向前端泄露堆栈，只留日志；响应形状与编排内兜底保持一致
        from src.log_util import logger
        logger.exception(f"未处理异常 - path={request.url.path} - {exc}")
        try:
            req_json = await request.json()
            question = req_json.get("question", "") if isinstance(req_json, dict) else ""
        except Exception:
            question = ""
        return _json(error_response(question, "未知的终点"))
