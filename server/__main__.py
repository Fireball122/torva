"""Starts Torva: `python -m server`. Says what is missing in .env, fetches missing speech models, then serves."""
from __future__ import annotations

import sys

from pydantic import ValidationError

from server import config_check, fetch_models
from server.config import Settings


def main() -> int:
    config_check.main()
    try:
        settings = Settings()
    except ValidationError:
        print("Torva cannot start until the values above are fixed.", flush=True)
        return 1
    fetch_models.main()  # a model that could not be had is reported there; the rest of Torva still works
    import uvicorn

    uvicorn.run("server.main:app", host=settings.server_host, port=settings.server_port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
