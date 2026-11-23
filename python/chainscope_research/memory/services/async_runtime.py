"""Windows/Linux 共用的异步入口；Psycopg 在 Windows 要求 Selector 事件循环。"""

import asyncio
import selectors
import sys


def create_loop():
    """Uvicorn 自定义路径直接指向此工厂；Windows 明确选择 Psycopg 兼容循环。"""
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop(selectors.SelectSelector())
    return asyncio.new_event_loop()


def loop_factory(use_subprocess=False):
    """为独立 Runner 返回工厂，不在导入时更改全局事件循环策略。"""
    return create_loop


def run_async(awaitable):
    """独立 Worker/工具执行一次协程，退出时回收该循环，不跨任务复用异步池。"""
    return asyncio.run(awaitable, loop_factory=loop_factory())
