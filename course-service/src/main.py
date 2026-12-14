"""ASGI entry point: ``uvicorn src.main:app``."""

import logging.config
from pathlib import Path

import yaml

from src.web.app import create_app


def configure_logging() -> None:
    config_path = Path(__file__).resolve().parents[1] / "log-config.yaml"
    with config_path.open("r", encoding="utf-8") as stream:
        logging.config.dictConfig(yaml.safe_load(stream))


configure_logging()
app = create_app()
