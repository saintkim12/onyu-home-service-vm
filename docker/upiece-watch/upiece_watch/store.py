"""Saved state: one JSON file, written atomically; an unreadable file is never replaced."""

import json
import os
import uuid

from .listing import part_label

SCHEMA = 1


class StateError(Exception):
    """The state file exists but cannot be used."""


def load(path):
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateError(f"cannot read it ({exc.strerror or type(exc).__name__})") from None
    try:
        state = json.loads(raw)
    except ValueError:
        raise StateError("not valid JSON") from None
    _validate(state)
    return state


def _str_list(value):
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _validate(state):
    if not (
        isinstance(state, dict)
        and state.get("schema") == SCHEMA
        and isinstance(state.get("week"), str)
        and isinstance(state.get("songs"), dict)
        and isinstance(state.get("pending"), list)
    ):
        raise StateError("unexpected structure")
    for song in state["songs"].values():
        if not (isinstance(song, dict) and isinstance(song.get("title"), str) and _str_list(song.get("parts"))):
            raise StateError("unexpected song entry")
    for entry in state["pending"]:
        if not (
            isinstance(entry, dict)
            and isinstance(entry.get("delivery_id"), str)
            and isinstance(entry.get("count"), int)
            and isinstance(entry.get("body"), str)
        ):
            raise StateError("unexpected pending entry")
        try:
            json.loads(entry["body"])
        except ValueError:
            raise StateError("pending body is not valid JSON") from None


def save(path, state):
    atomic_write(path, (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def atomic_write(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def saved_songs(songs):
    return {song["id"]: {"title": song["title"], "parts": list(song["parts"])} for song in songs}


def new_items(saved, songs):
    """Songs absent from the saved list, or with a part the saved list lacks. Parts are the song's full current list."""
    items = []
    for song in songs:
        known = saved.get(song["id"])
        if known is not None and set(song["parts"]) <= set(known["parts"]):
            continue
        items.append(
            {
                "id": song["id"],
                "title": song["title"],
                "artist": song["artist"],
                "album": song["album"],
                "parts": [part_label(number) for number in song["parts"]],
                "url": song["url"],
            }
        )
    return items


def new_entry(week, items):
    """One pending change. The body is serialized once here and resent byte-identical."""
    delivery_id = uuid.uuid4().hex
    body = json.dumps(
        {"event": "list_changed", "delivery_id": delivery_id, "week": week, "items": items},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return {"delivery_id": delivery_id, "count": len(items), "body": body}
