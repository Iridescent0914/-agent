"""Stable identifiers for knowledge points in the checked-in curriculum catalog."""

from __future__ import annotations

import uuid

from app.services.knowledge_catalog import load_catalog


def knowledge_point_key(chapter: dict, point: dict) -> str:
    if point.get("code"):
        return point["code"]
    path = "\x1f".join((chapter["grade"], chapter["name"], point["section"], point["name"]))
    return f"catalog:{uuid.uuid5(uuid.NAMESPACE_URL, path).hex}"


def chapter_key(chapter: dict) -> str:
    if chapter.get("code"):
        return chapter["code"]
    path = "\x1f".join((chapter["grade"], chapter["name"]))
    return f"catalog-chapter:{uuid.uuid5(uuid.NAMESPACE_URL, path).hex}"


def catalog_points() -> list[tuple[str, dict, dict]]:
    return [
        (knowledge_point_key(chapter, point), chapter, point)
        for chapter in load_catalog()["chapters"]
        for point in chapter["knowledge_points"]
    ]
