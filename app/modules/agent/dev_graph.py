"""LangGraph CLI entrypoint exposing the production assistant workflow nodes."""

from app.modules.agent.graph import build_financial_agent_graph

graph = build_financial_agent_graph(include_initializer=True)
