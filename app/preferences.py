"""Expose saved task presets, places and defaults scoped to the signed-in account."""

import json
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .auth import CurrentUser, UNAUTHENTICATED
from .auth_store import connect
from .config import get_settings
from .role_context import TaskProfile
from .llm_keys import LLMKeyRequest, LLMKeyStatus, delete_key, key_status, save_key
from .schemas import Role


router = APIRouter(prefix="/api/v1/me", tags=["preferences"], responses=UNAUTHENTICATED)
ItemKind = Literal["presets", "places"]


class PresetRequest(BaseModel):
    """Validate a saved task using the explanation role and profile schema."""

    name: str
    role: Role
    profile: TaskProfile


class Preset(PresetRequest):
    """Return a saved task with its identifier."""

    id: str


class PlaceRequest(BaseModel):
    """Validate coordinates and an optional note for a named place."""

    name: str
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    note: str | None = None


class Place(PlaceRequest):
    """Return a saved place with its identifier."""

    id: str


class Defaults(BaseModel):
    """Represent the preferred role and station codes, or empty defaults."""

    role: Role | None
    stations: list[str]


def list_items(user_id: int, kind: ItemKind) -> list[dict]:
    with connect(get_settings().auth_db_path) as db:
        rows = db.execute("SELECT id, payload FROM saved_items WHERE user_id = ? AND kind = ? ORDER BY rowid",
                          (user_id, kind)).fetchall()
    return [{"id": row["id"], **json.loads(row["payload"])} for row in rows]


def create_item(user_id: int, kind: ItemKind, body: PresetRequest | PlaceRequest) -> dict:
    item_id = uuid4().hex
    payload = body.model_dump(mode="json", exclude_unset=True)
    with connect(get_settings().auth_db_path, write=True) as db:
        db.execute("INSERT INTO saved_items(id, user_id, kind, payload) VALUES (?, ?, ?, ?)",
                   (item_id, user_id, kind, json.dumps(payload)))
    return {"id": item_id, **payload}


def replace_item(user_id: int, kind: ItemKind, item_id: str, body: PresetRequest | PlaceRequest) -> dict:
    payload = body.model_dump(mode="json", exclude_unset=True)
    with connect(get_settings().auth_db_path, write=True) as db:
        result = db.execute("UPDATE saved_items SET payload = ? WHERE id = ? AND user_id = ? AND kind = ?",
                            (json.dumps(payload), item_id, user_id, kind))
        if not result.rowcount:
            raise HTTPException(404, detail={"code": "not_found", "message": "Saved item not found"})
    return {"id": item_id, **payload}


def delete_item(user_id: int, kind: ItemKind, item_id: str) -> None:
    with connect(get_settings().auth_db_path, write=True) as db:
        result = db.execute("DELETE FROM saved_items WHERE id = ? AND user_id = ? AND kind = ?",
                            (item_id, user_id, kind))
        if not result.rowcount:
            raise HTTPException(404, detail={"code": "not_found", "message": "Saved item not found"})


@router.get("/presets", response_model=list[Preset], response_model_exclude_unset=True)
def list_presets(user: CurrentUser) -> list[dict]:
    return list_items(user["id"], "presets")


@router.post("/presets", status_code=201, response_model=Preset, response_model_exclude_unset=True)
def create_preset(body: PresetRequest, user: CurrentUser) -> dict:
    return create_item(user["id"], "presets", body)


@router.put("/presets/{id}", response_model=Preset, response_model_exclude_unset=True)
def replace_preset(id: str, body: PresetRequest, user: CurrentUser) -> dict:
    return replace_item(user["id"], "presets", id, body)


@router.delete("/presets/{id}", status_code=204)
def delete_preset(id: str, user: CurrentUser) -> None:
    delete_item(user["id"], "presets", id)


@router.get("/places", response_model=list[Place])
def list_places(user: CurrentUser) -> list[dict]:
    return list_items(user["id"], "places")


@router.post("/places", status_code=201, response_model=Place)
def create_place(body: PlaceRequest, user: CurrentUser) -> dict:
    return create_item(user["id"], "places", body)


@router.put("/places/{id}", response_model=Place)
def replace_place(id: str, body: PlaceRequest, user: CurrentUser) -> dict:
    return replace_item(user["id"], "places", id, body)


@router.delete("/places/{id}", status_code=204)
def delete_place(id: str, user: CurrentUser) -> None:
    delete_item(user["id"], "places", id)


@router.get("/defaults")
def get_defaults(user: CurrentUser) -> Defaults:
    with connect(get_settings().auth_db_path) as db:
        row = db.execute("SELECT payload FROM user_defaults WHERE user_id = ?", (user["id"],)).fetchone()
    return Defaults.model_validate_json(row["payload"]) if row else Defaults(role=None, stations=[])


@router.put("/defaults")
def replace_defaults(body: Defaults, user: CurrentUser) -> Defaults:
    with connect(get_settings().auth_db_path, write=True) as db:
        db.execute(
            """INSERT INTO user_defaults(user_id, payload) VALUES (?, ?)
               ON CONFLICT(user_id) DO UPDATE SET payload = excluded.payload""",
            (user["id"], body.model_dump_json()),
        )
    return body


@router.get("/llm-key")
def get_llm_key(user: CurrentUser) -> LLMKeyStatus:
    return key_status(user["id"], get_settings())


@router.put("/llm-key")
def put_llm_key(body: LLMKeyRequest, user: CurrentUser) -> LLMKeyStatus:
    return save_key(user["id"], body, get_settings())


@router.delete("/llm-key", status_code=204)
def delete_llm_key(user: CurrentUser) -> None:
    delete_key(user["id"], get_settings())
