from typing import TypedDict

from app.memory.session_memory import SessionTurn
from app.recommend.chain import RecommendChain


class RecommendAgentInput(TypedDict, total=False):
    message: str
    user_message: str
    split_recommendations: bool
    session_history: list[SessionTurn]
    memory_context: dict


def recommend_agent_node(state: RecommendAgentInput) -> dict[str, object]:
    objective = state["message"]
    return RecommendChain().run(
        state.get("user_message") or objective,
        session_history=state.get("session_history", []),
        memory_context=state.get("memory_context", {}),
        task_objective=objective if state.get("split_recommendations") else "",
    ).model_dump()


async def arecommend_agent_node(state: RecommendAgentInput) -> dict[str, object]:
    objective = state["message"]
    result = await RecommendChain().arun(
        state.get("user_message") or objective,
        session_history=state.get("session_history", []),
        memory_context=state.get("memory_context", {}),
        task_objective=objective if state.get("split_recommendations") else "",
    )
    return result.model_dump()
