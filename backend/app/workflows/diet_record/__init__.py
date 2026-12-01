"""饮食记录工作流（LangGraph）。

入口：`graph.build_graph(deps)` + `runtime.compile_graph(saver, deps)`。
状态契约见 `state.py`，确定性解析见 `parse.py`。
"""

from app.workflows.diet_record.state import GRAPH_VERSION, STATE_SCHEMA_VERSION

__all__ = ["GRAPH_VERSION", "STATE_SCHEMA_VERSION"]
