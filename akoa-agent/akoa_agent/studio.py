from contextlib import asynccontextmanager
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_ollama import ChatOllama

from config import AgentConfig
from graph import build_graph


@asynccontextmanager
async def get_graph():
    cfg = AgentConfig.from_env()

    llm = ChatOllama(
        model=cfg.model,
        base_url=cfg.ollama_url,
        num_ctx=cfg.num_ctx,
        temperature=cfg.temperature,
        reasoning=cfg.think,
    )

    if cfg.mcp_transport == "http":
        server_cfg = {"akoa": {"transport": "streamable_http", "url": cfg.mcp_http_url}}
    else:
        server_cfg = {
            "akoa": {
                "transport": "stdio",
                "command": cfg.mcp_python,
                "args": ["-m", "akoa_mcp"],
                "cwd": cfg.mcp_dir,
            }
        }

    client = MultiServerMCPClient(server_cfg)
    tools = await client.get_tools()
    yield build_graph(llm=llm, tools=tools, cfg=cfg)
