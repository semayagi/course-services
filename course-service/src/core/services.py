"""Service metadata helper (retained from Lab 1 skeleton)."""

from __future__ import annotations

from src.web.schemas import ServiceInfo


def get_service_info() -> ServiceInfo:
    return ServiceInfo()
