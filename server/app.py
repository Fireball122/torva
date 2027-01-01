"""Compatibility entry point: re-exports the v2 app from server.main.

The original service unit ran `uvicorn server.app:app`; new installs point at
`server.main:app`, and this shim keeps older commands and tests working.
"""

from server.main import app, create_app, ServerRuntime

__all__ = ["app", "create_app", "ServerRuntime"]
