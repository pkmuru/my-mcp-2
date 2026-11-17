"""ASGI entry point for deployments:

    STAAT_MCP_CONFIG=/etc/staat-mcp/config.yaml uvicorn staat_mcp.asgi:app --host 0.0.0.0 --port 8000

For local development use `staat-mcp serve` instead (adds --reload and friendly config errors).
"""

from .app import create_app

app = create_app()
