"""M0 探针：验证 LangGraph 的 interrupt 能跨进程恢复。

这个脚本故意跑在两个独立的进程中，用来证明"关掉旧进程后，新进程能从
同一个 SQLite checkpoint 接续到原来的中断点"。单进程内 resume 不能作为证据。

用法（在 backend 目录下）::

    ..\\.venv\\Scripts\\python.exe scripts\\verify_langgraph_resume.py start --food 鸡蛋
    # 进程已退出，下面这条是新进程
    ..\\.venv\\Scripts\\python.exe scripts\\verify_langgraph_resume.py resume --value 100

两次输出里的 checkpoint_id 应是同一条，且 resume 后 state 含 quantity_g=100。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = BACKEND_ROOT / "var" / "langgraph" / "probe" / "checkpoints.sqlite"
THREAD_ID = "probe-diet-record"


class ProbeState(TypedDict, total=False):
    food_name: str
    quantity_g: int
    missing: list[str]
    preview: dict
    saved: bool


def extract(state: ProbeState) -> ProbeState:
    """确定性解析：不调模型，只把已有槽位整理成待校验状态。"""
    missing = []
    if not state.get("food_name"):
        missing.append("food_name")
    if not state.get("quantity_g"):
        missing.append("quantity_g")
    return {"missing": missing}


def need_weight(state: ProbeState) -> ProbeState:
    """缺克数时中断等待。恢复时会重放本节点，interrupt 直接返回用户输入。"""
    if state.get("quantity_g"):
        return {}
    value = interrupt(
        {"kind": "need_weight", "food_name": state.get("food_name"), "missing": state.get("missing")}
    )
    return {"quantity_g": int(value), "missing": []}


def make_preview(state: ProbeState) -> ProbeState:
    return {"preview": {"foodName": state.get("food_name"), "quantityG": state.get("quantity_g")}}


def build_graph(saver: AsyncSqliteSaver):
    builder = StateGraph(ProbeState)
    builder.add_node("extract", extract)
    builder.add_node("need_weight", need_weight)
    builder.add_node("make_preview", make_preview)
    builder.add_edge(START, "extract")
    builder.add_edge("extract", "need_weight")
    builder.add_edge("need_weight", "make_preview")
    builder.add_edge("make_preview", END)
    return builder.compile(checkpointer=saver)


def _config() -> dict:
    return {"configurable": {"thread_id": THREAD_ID}}


async def _run(args: argparse.Namespace) -> int:
    db_path: Path = args.db
    db_path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict = {"db": str(db_path), "thread_id": THREAD_ID}

    async with AsyncSqliteSaver.from_conn_string(str(db_path)) as saver:
        graph = build_graph(saver)
        if args.phase == "start":
            if db_path.exists() and args.reset is False:
                # 已有库时先确认没有遗留中断，避免拿旧 checkpoint 冒充本次结果。
                snapshot = await graph.aget_state(_config())
                if snapshot.next:
                    print(
                        json.dumps(
                            {"error": "线程上已有未完成中断，先加 --reset 或换 --db", "next": list(snapshot.next)},
                            ensure_ascii=False,
                        )
                    )
                    return 2
            result = await graph.ainvoke({"food_name": args.food}, _config())
            snapshot = await graph.aget_state(_config())
            payload.update(
                phase="start",
                interrupted=bool(snapshot.next),
                next=list(snapshot.next),
                values=result,
                checkpoint_id=snapshot.config["configurable"].get("checkpoint_id"),
            )
        else:
            snapshot = await graph.aget_state(_config())
            if not snapshot.next:
                print(json.dumps({"error": "该线程没有等待中的中断，先跑 start"}, ensure_ascii=False))
                return 3
            payload["before"] = {
                "next": list(snapshot.next),
                "checkpoint_id": snapshot.config["configurable"].get("checkpoint_id"),
                "values": snapshot.values,
            }
            result = await graph.ainvoke(Command(resume=args.value), _config())
            after = await graph.aget_state(_config())
            payload.update(
                phase="resume",
                values=result,
                resumed_from=payload["before"]["checkpoint_id"],
                checkpoint_id=after.config["configurable"].get("checkpoint_id"),
                finished=not after.next,
            )

    print(json.dumps(payload, ensure_ascii=False, default=str))
    return 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["start", "resume"])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--food", default="鸡蛋")
    parser.add_argument("--value", default="100")
    parser.add_argument("--reset", action="store_true", help="start 前忽略残留中断检查")
    return asyncio.run(_run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
