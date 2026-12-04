"""执行 coding A2A 子图的图节点构造器。"""

from k8s_ops_agent.a2a_client import build_a2a_task_graph


def build_a2a_node():
    """构造自动测试流程使用的 A2A coding 子图节点。

    参数：无。
    返回值：负责处理 A2A coding 任务的 LangGraph 子图。
    """
    return build_a2a_task_graph()
