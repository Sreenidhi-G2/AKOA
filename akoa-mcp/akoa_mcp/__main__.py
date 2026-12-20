"""Run:  python -m akoa_mcp                      (stdio, for an agent that spawns it)
        python -m akoa_mcp --transport http     (streamable HTTP on 127.0.0.1:8090)
"""
import argparse
import logging
import sys

from .client import AkoaApi
from .config import Config
from .server import build_server


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="akoa_mcp", description="Read-only AKOA tools over MCP")
    p.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8090)
    args = p.parse_args(argv)

    # stdout belongs to the MCP protocol in stdio mode, so all logging goes to stderr.
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    cfg = Config.from_env()
    server = build_server(AkoaApi(cfg), cfg, host=args.host, port=args.port)
    if args.transport == "http" and cfg.api_token:
        logging.getLogger("akoa_mcp").warning(
            "AKOA_API_TOKEN is set: callers without their own Authorization header will use that identity."
        )
    server.run("streamable-http" if args.transport == "http" else "stdio")


if __name__ == "__main__":
    main()
