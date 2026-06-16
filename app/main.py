"""Entry point: load config and run the API + proxy listeners on one loop."""
from __future__ import annotations

import logging
import os

import uvicorn

from .api import create_app
from .config import load_config


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config_path = os.environ.get("CONFIG_PATH", "config.yaml")
    config = load_config(config_path)
    app = create_app(config)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=config.api_port,
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
        access_log=False,
    )


if __name__ == "__main__":
    main()
