"""在线 API 入口：lifespan 装配、业务路由、请求级编排、响应组装与知识库同步。

端口唯一来源是项目根 .env 的 WGT_PORT，由 app_config.load_settings() 在模块导入时
一次装配并写入 FASTAPI_CONFIG；端口写错直接 fail-fast。
同一份 settings 按作用域下发给服务容器与两个旁路，单实例常驻，单进程内只读一次 .env
（run.sh / 容器入口 / HEALTHCHECK 是各自独立进程，各自装配一次，但读同一份 .env）。

知识库同步分两段，共用 knowledge.sync.sync_if_changed() 的同一套检测口径：
- 启动同步：库缺失 / Excel 已变更 / 库损坏时先全量重灌，再装配服务容器，
  非容器部署也无需手动跑 python -m knowledge；
- 运行中轮询：每 POLL_INTERVAL_SEC 秒只读比对 source_hash，有变更则重灌并走
  与 /api/admin/reload 共用的热重载路径，重建索引无需重启进程。
"""
import asyncio
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

import uvicorn
from fastapi import FastAPI, Request

import call_stat
import req_log
from app_config import load_settings
from models.dtos import AbilityCode, ChatRequestDTO, ChatResponseDTO
from services.container import ServiceContainer
from services.response_builder import error_response, success_response
from services.routing import RouteKey
from src import timing as _TIMING
from src.exceptions import register_errors_handlers
from src.log_util import configure_logging, logger

_SETTINGS = load_settings()      # 模块导入期唯一一次装配：端口非法即 fail-fast
FASTAPI_CONFIG = {"host": "0.0.0.0", "port": _SETTINGS["app"]["PORT"]}
# 数值唯一来源 src/timing.py，大小关系由该模块的 assert 与静态检查共同锁定
_OLD_CONTAINER_GRACE_SEC = _TIMING.OLD_CONTAINER_GRACE_SEC
_RELOAD_MIN_INTERVAL_SEC = _TIMING.RELOAD_MIN_INTERVAL_SEC
_SHUTDOWN_SIDECAR_TIMEOUT_SEC = _TIMING.SHUTDOWN_SIDECAR_TIMEOUT_SEC
_SHUTDOWN_PENDING_CLOSES_TIMEOUT_SEC = _TIMING.SHUTDOWN_PENDING_CLOSES_TIMEOUT_SEC
_SHUTDOWN_CONTAINER_TIMEOUT_SEC = _TIMING.SHUTDOWN_CONTAINER_TIMEOUT_SEC


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    logger.info("🚀 应用正在启动，正在装配服务容器...")
    settings = _SETTINGS                # 复用模块导入期装配结果，不再二次读 .env
    from knowledge.sync import POLL_INTERVAL_SEC, sync_if_changed  # 入口函数内延迟加载

    app.state.settings = settings
    app.state.reload_lock = asyncio.Lock()
    app.state.pending_closes = set()
    app.state.last_reload = time.monotonic() - _RELOAD_MIN_INTERVAL_SEC

    # 启动同步：写库与读 Excel 放线程池，不占事件循环；库已有效时只读校验即返回。
    # db_path 取在线侧装配结果，保证与 reader.load_snapshot() 读同一个文件。
    db_path = settings["services"]["KNOWLEDGE_DB_PATH"]
    if await asyncio.to_thread(sync_if_changed, db_path):
        logger.info("启动同步：知识库已全量重灌，随后按新库装配容器")

    container = ServiceContainer.startup(settings["services"], settings["matchers"])  # 缺库/缺表/水位不一致 → fail-fast
    # 旁路启动单独防护：统计/采集库损坏只降级旁路，不能拖垮在线服务启动。
    # 降级必须显式 disable：否则 record_* 会在没有刷盘线程 / 已损坏的库上继续累计，
    # 采集的离线退化分支甚至会在请求线程里连 SQLite。
    for label, start, degrade, cfg in (("调用量统计", call_stat.startup, call_stat.disable,
                                        settings["call_stat"]),
                                       ("请求采集", req_log.startup, req_log.disable,
                                        settings["req_log"])):
        try:
            start(cfg)
        except Exception as exc:
            logger.error(f"{label}旁路启动失败，降级为不可用（不影响在线服务）：{exc}")
            try:
                degrade()
            except Exception as degrade_exc:
                logger.error(f"{label}旁路降级失败：{degrade_exc}")
    app.state.container = container
    app.state.knowledge_poll_task = None
    if POLL_INTERVAL_SEC > 0:
        app.state.knowledge_poll_task = asyncio.create_task(_knowledge_poll_loop(app))
        logger.info(f"✅ 知识库自动同步已启动：每 {POLL_INTERVAL_SEC:.0f}s 轮询 Excel 变更")
    logger.info(f"✅ 服务就绪：{container.summary()}")
    try:
        yield
    finally:
        logger.info("🧹 应用正在关闭...")
        # 轮询任务先停，避免退出过程中还在重灌 / 重建容器
        poll_task = app.state.knowledge_poll_task
        if poll_task is not None:
            poll_task.cancel()
            try:
                await poll_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.error(f"知识库轮询任务关闭失败：{exc}")
        # uvicorn 的 SIGTERM 退出路径不经过 atexit，两个旁路都要显式刷净。
        # 每段都有有界超时：任何一段卡住只记日志并继续下一段，保证总关闭窗口
        # 小于 src/timing.py 的 DOCKER_STOP_GRACE_SEC（run.sh 的 docker stop --time），
        # 不让 docker stop 超时转 SIGKILL 后跳过统计 5s / 采集 0.5s 的尾部增量。
        for label, fn in (("调用量统计", lambda: call_stat.shutdown()),
                          ("请求采集", lambda: req_log.shutdown())):
            await _bounded_shutdown(
                label, asyncio.to_thread(fn), _SHUTDOWN_SIDECAR_TIMEOUT_SEC)
        # reload 遗留的旧容器延迟关闭任务先收敛，再由当前容器统一释放
        pending = list(app.state.pending_closes)
        if pending:
            done, remaining = await asyncio.wait(
                pending, timeout=_SHUTDOWN_PENDING_CLOSES_TIMEOUT_SEC)
            for task in done:
                try:
                    await task
                except asyncio.CancelledError:
                    logger.error("旧服务容器延迟关闭任务已被取消")
                except Exception as exc:
                    logger.error(f"旧服务容器延迟关闭失败：{exc}")
            if remaining:
                logger.error(f"旧服务容器延迟关闭超时，仍有 {len(remaining)} 个任务未收敛")
        await _bounded_shutdown(
            "服务容器", asyncio.to_thread(app.state.container.close),
            _SHUTDOWN_CONTAINER_TIMEOUT_SEC)


app = FastAPI(lifespan=lifespan, title="AIassistantWGT v3.0")
register_errors_handlers(app, error_response)


@app.get("/health")
async def health() -> dict:
    """容器健康检查：不碰业务库、旁路存储与计数，供 Dockerfile HEALTHCHECK 使用。"""
    return {"status": "ok"}


async def _bounded_shutdown(label: str, awaitable, timeout: float) -> None:
    """关闭链的单段护栏：超时/异常都只记日志，绝不阻断后续释放动作。

    to_thread 里的线程无法被强杀，但各旁路 shutdown 自带 join(timeout=5) 收敛；
    这里给出比它略大的协程侧窗口，避免整条 finally 被一段卡住拖过 docker stop 宽限。
    """
    try:
        await asyncio.wait_for(awaitable, timeout=timeout)
    except asyncio.TimeoutError:
        logger.error(f"{label}关闭超时（{timeout:.0f}s），放弃等待以保住其余关闭段")
    except Exception as exc:
        logger.error(f"{label}关闭失败：{exc}")


async def _close_container_after_grace(old: ServiceContainer) -> None:
    """等旧请求（最长 2s 召回 + 余量）跑完，再释放旧容器的向量资源与线程池。"""
    try:
        await asyncio.sleep(_OLD_CONTAINER_GRACE_SEC)
        await asyncio.to_thread(old.close)
    except Exception as exc:
        logger.error(f"旧服务容器释放失败：{exc}")


async def _reload_container(app: FastAPI) -> dict:
    """重建内存索引 / 规则 / 向量：手动端点与自动轮询共用的唯一路径。

    构造在线程池完成，失败不动旧容器（fail-fast）。两次重载至少间隔
    _RELOAD_MIN_INTERVAL_SEC（大于旧容器 5s 释放窗口），避免反复重建向量矩阵与线程池。
    reload_lock 同时把手动端点与自动轮询串行化，不会并发替换 app.state.container。
    """
    async with app.state.reload_lock:
        elapsed = time.monotonic() - app.state.last_reload
        if elapsed < _RELOAD_MIN_INTERVAL_SEC:
            return {"code": 1, "msg": f"知识库热重载过于频繁，请 "
                                      f"{_RELOAD_MIN_INTERVAL_SEC - elapsed:.1f}s 后重试"}
        settings = app.state.settings
        try:
            new = await asyncio.to_thread(
                ServiceContainer.startup, settings["services"], settings["matchers"])
        except Exception as exc:
            logger.error(f"知识库热重载失败，保持旧容器：{exc}")
            return {"code": 1, "msg": f"知识库热重载失败：{type(exc).__name__}: {exc}"}
        old = app.state.container
        # 只承接熔断保护态；召回缓存与知识库版本绑定，换库后必须重建，不能迁移旧结果
        new.assistant.adopt_protection_state(old.assistant)
        app.state.container = new
        app.state.last_reload = time.monotonic()
        task = asyncio.create_task(_close_container_after_grace(old))
        app.state.pending_closes.add(task)
        task.add_done_callback(app.state.pending_closes.discard)
        logger.info(f"✅ 知识库热重载完成：{new.summary()}")
        return {"code": 0, "msg": "success", "summary": new.summary()}


async def _knowledge_poll_loop(app: FastAPI) -> None:
    """每 POLL_INTERVAL_SEC 秒检测 Excel 变更；有变更则灌库 + 自动热重载。

    检测与重建解耦：每轮都比对 source_hash，即使上一轮 reload 被限频 / 构造失败，
    Excel 的后续变更也不会被饿死在 pending_reload 分支里。pending_reload 只负责
    让未完成的 reload 下一轮继续重试，不把「库已更新但索引还是旧的」状态永久留在进程里。
    同步检测与灌库都在线程池，事件循环只做 sleep 与调度；异常只在轮询内收敛，
    绝不外溢到在线服务。
    """
    from knowledge.sync import POLL_INTERVAL_SEC, sync_if_changed

    db_path = app.state.settings["services"]["KNOWLEDGE_DB_PATH"]
    pending_reload = False
    while True:
        await asyncio.sleep(POLL_INTERVAL_SEC)
        try:
            changed = await asyncio.to_thread(sync_if_changed, db_path)
            if changed:
                logger.info("知识库轮询检测到 Excel 变更，已重灌，开始自动热重载")
                pending_reload = True
            if not pending_reload:
                continue
            result = await _reload_container(app)
            if result["code"] == 0:
                pending_reload = False
                logger.info("✅ 知识库自动同步完成：索引已按新库重建")
            else:
                logger.warning(f"知识库自动热重载未完成，下一轮重试：{result['msg']}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"知识库轮询失败（不影响在线服务，下一轮重试）：{exc}")


@app.post("/api/admin/reload")
async def admin_reload(request: Request) -> dict:
    """运维手动触发热重载；不走 chat_agent 编排，不计入 call_stat 口径。

    自动轮询已在跑，本端点保留用于改完 Excel 后想立即生效、或重灌后手动复核的场景。
    """
    return await _reload_container(request.app)


@app.post("/api/chat_agent")
async def chat_agent(args: ChatRequestDTO, request: Request) -> ChatResponseDTO:
    start = time.perf_counter()
    route_key = ""
    try:
        container: ServiceContainer = request.app.state.container

        # 话术能力已废弃：直接返回空 answer 的成功响应（契约保持）
        if args.abilityCode == AbilityCode.SCRIPT:
            route_key = RouteKey.SCRIPT
            response = success_response(args.question, "", "success", 0, None)
        elif args.abilityCode == AbilityCode.ARTICLE:
            hit = await asyncio.to_thread(container.article.search, args.question, args.phonenum)
            route_key, response = hit.key, hit.response
        elif args.abilityCode == AbilityCode.AI_ASSISTANT:
            hit = await container.assistant.search(args.question, args.phonenum)
            route_key, response = hit.key, hit.response
        else:
            return error_response(args.question, "未知的终点")
        return response
    except Exception as exc:
        logger.exception(f"请求编排异常 - {exc}")
        return error_response(args.question, "未知的终点")
    finally:
        duration = time.perf_counter() - start
        # 整个旁路块统一防护：统计/采集任何异常都不得覆盖正常 return
        try:
            # 旁路统计：总量含本请求，分业务只计主链路命中的终点 key
            call_stat.record_http()
            if route_key:
                call_stat.record_business(route_key)
            # 旁路采集：内存缓冲 + 后台批量落库，失败只记日志，不影响响应
            req_log.record_request(
                user_id=args.user_id or "",
                question=args.question,
                route_key=route_key,
            )
        except Exception as exc:
            logger.error(f"旁路统计/采集失败（不影响响应）：{exc}")
        logger.info(f"请求处理完成 - 耗时: {duration:.3f}秒 - route={route_key or 'none'}")


@app.get("/api/callStat")
async def call_stat_api(date: Optional[str] = None, month: Optional[str] = None,
                        business: Optional[str] = None) -> dict:
    """调用量统计（GET /api/callStat）。"""
    try:
        # 同步的 flush / SQLite 查询放线程池，不占事件循环；异常也收敛为统计形状
        result = await asyncio.to_thread(call_stat.query_stat, date, month, business)
    except ValueError as exc:
        return {"code": 1, "msg": str(exc), "result": None}
    except Exception as exc:
        logger.error(f"调用量统计查询失败：{exc}")
        return {"code": 1, "msg": "统计查询失败", "result": None}
    finally:
        # GET 自身计入总量，但计数在 finally 阶段，本次返回值不含本次请求
        try:
            call_stat.record_http()
        except Exception as exc:
            logger.error(f"GET 统计计数失败（不影响响应）：{exc}")
    return {"code": 0, "msg": "success", "result": result}


if __name__ == "__main__":
    # 传 app 对象而非 "main:app" 字符串，避免 uvicorn 二次导入模块、重复装配
    uvicorn.run(app, host=FASTAPI_CONFIG["host"], port=FASTAPI_CONFIG["port"],
                reload=False)
