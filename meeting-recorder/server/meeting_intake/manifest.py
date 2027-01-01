import hashlib
import json
import os
import re
import stat
from datetime import datetime

MANIFEST = "manifest.json"


def component(value):
    if (not isinstance(value, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}", value)
            or ".." in value):
        raise ValueError("unsafe path component")
    return value


def fields(value, **required):
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    for key, expected in required.items():
        if type(value.get(key)) is not expected:
            raise ValueError(f"invalid or missing field: {key}")


def choice(value, key, *allowed):
    if value[key] not in allowed:
        raise ValueError(f"invalid field: {key}")


def regular_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        raise ValueError("expected an unlinked regular file")
    return os.fdopen(fd, "rb")


def snapshot(session):
    entries = {}
    for child in session.iterdir():
        info = child.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("session contains a non-regular or linked entry")
        entries[child.name] = (
            info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        )
    return entries


def read_manifest(session):
    with regular_file(session / MANIFEST) as stream:
        manifest = json.load(stream)
    fields(manifest, schema=str, session_id=str, device_id=str, recorder=dict,
           started_at=str, ended_at=str, ended_reason=str, trigger=dict, tracks=list)
    choice(manifest, "schema", "meeting-recording/v1")
    component(manifest["session_id"])
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                        manifest["session_id"]):
        raise ValueError("session_id must be a lowercase UUIDv7")
    fields(manifest["recorder"], name=str, version=str, os=str)
    times = [datetime.fromisoformat(manifest[key]) for key in ("started_at", "ended_at")]
    if any(value.utcoffset() is None for value in times) or times[1] < times[0]:
        raise ValueError("invalid session timestamps")
    choice(manifest, "ended_reason", "mic_released", "manual_stop", "silence",
           "max_duration", "crash_recovered")
    trigger = manifest["trigger"]
    fields(trigger, mode=str, service=str, signals=list)
    choice(trigger, "service", "google_meet", "teams", "discord", "unknown")
    if ("app_bundle_id" in trigger and not isinstance(trigger["app_bundle_id"], str)
            or any(not isinstance(signal, str) for signal in trigger["signals"])):
        raise ValueError("invalid trigger metadata")

    if "calendar" in manifest:
        calendar = manifest["calendar"]
        fields(calendar, matched=bool)
        if "title" in calendar:
            fields(calendar, title=str)
        if "attendee_count" in calendar:
            fields(calendar, attendee_count=int)
            if calendar["attendee_count"] < 0:
                raise ValueError("invalid attendee_count")
    if "consent" in manifest:
        fields(manifest["consent"], announced=bool)
        if "method" in manifest["consent"]:
            fields(manifest["consent"], method=str)
    if "audio_route" in manifest:
        fields(manifest["audio_route"], output=str, input=str, bluetooth=bool)
    if "policy" in manifest:
        policy = manifest["policy"]
        fields(policy, external_ai=str)
        days = policy.get("audio_retention_days")
        if days is not None and (type(days) is not int or days < 0):
            raise ValueError("invalid audio_retention_days")

    files = {}
    if not manifest["tracks"]:
        raise ValueError("no tracks")
    for track in manifest["tracks"]:
        fields(track, role=str, codec=str, sample_rate=int, channels=int, files=list)
        choice(track, "role", "mic", "system", "mixed")
        if track["sample_rate"] <= 0 or track["channels"] <= 0 or not track["files"]:
            raise ValueError("invalid track")
        for entry in track["files"]:
            fields(entry, name=str, start_offset_ms=int, duration_ms=int, bytes=int, sha256=str)
            name = component(entry["name"])
            if name in files or name in (MANIFEST, "state.json"):
                raise ValueError("duplicate or reserved file name")
            if min(entry["start_offset_ms"], entry["duration_ms"], entry["bytes"]) < 0:
                raise ValueError("negative file metadata")
            if not re.fullmatch(r"[0-9a-fA-F]{64}", entry["sha256"]):
                raise ValueError("invalid sha256")
            files[name] = (entry["bytes"], entry["sha256"].lower())
    return manifest["session_id"], files


def verify_files(session, files, entries):
    if entries.keys() - {MANIFEST} - files.keys():
        raise ValueError("session contains an unlisted entry")
    for name, (size, digest) in files.items():
        try:
            with regular_file(session / name) as stream:
                if os.fstat(stream.fileno()).st_size != size:
                    raise ValueError(f"size mismatch: {name}")
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError(f"sha256 mismatch: {name}")
                os.fsync(stream.fileno())
        except FileNotFoundError:
            raise ValueError(f"listed file is missing: {name}") from None
    with regular_file(session / MANIFEST) as stream:
        os.fsync(stream.fileno())
