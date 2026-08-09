"""MCP entry point: python -m rustdesk_mcp."""
import asyncio
from .server import _run

def main():
    import rustdesk_mcp
    global __version__
    __version__ = getattr(rustdesk_mcp, "__version__", "0.1.0")
    asyncio.run(_run())

if __name__ == "__main__":
    main()