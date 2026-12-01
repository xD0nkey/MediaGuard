import json
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from urllib.parse import urlsplit
from fastapi.staticfiles import StaticFiles
from .runtime import Runtime
from .phrase_import import run_import, plan_import, public_plan
from .configuration import (ConfigurationError, delete_filename_phrase, delete_phrase, discord_id,
                            save_filename_phrase, save_filename_protection, save_phrase,
                            save_protection as save_guild_protection, AUDIO_FORMATS)


MEDIA_TYPES = list(AUDIO_FORMATS.values())
IMPORT_REQUEST_BYTES = 512 * 1024
def _id(value):
    try:
        return discord_id(value)
    except ConfigurationError as error:
        raise HTTPException(422, str(error)) from None


def _protection_payload(settings):
    return {"enabled": settings["enabled"], "action": "DELETE",
            "channel_ids": [str(value) for value in settings["channel_ids"]],
            "notifications_enabled": settings["notifications_enabled"],
            "detection_channel_id": str(settings["detection_channel_id"]) if settings["detection_channel_id"] else None,
            "exempt_role_ids": [str(value) for value in settings["exempt_role_ids"]],
            "unresolved_action": settings["unresolved_action"],
            "moderation_mode": settings["moderation_mode"],
            "filename_protection_enabled": settings.get("filename_protection_enabled", False),
            "media_types": MEDIA_TYPES}


def _filename_rule_payload(rule):
    payload = {key: rule[key] for key in ("rule_id", "guild_id", "phrase", "match_mode", "created_at", "updated_at")}
    payload["enabled"] = bool(rule["enabled"])
    return payload


def _rule_payload(rule):
    payload = {key: rule[key] for key in ("rule_id", "guild_id", "name", "phrase", "created_at", "updated_at")}
    payload["enabled"] = bool(rule["enabled"])
    return payload


def _rule_id(value):
    if len(value) != 32 or any(char not in "0123456789abcdef" for char in value):
        raise HTTPException(422, "Invalid rule ID")
    return value


def create_app(runtime: Runtime, web_dist: Path | None = None):
    app = FastAPI(title="MediaGuard", docs_url=None, redoc_url=None, openapi_url=None)

    def connected_guild(guild_id):
        guild_id = str(_id(guild_id))
        try:
            guild = next((item for item in runtime.discord.inventory() if item["id"] == guild_id), None)
        except Exception:
            raise HTTPException(503, "Discord channel list unavailable") from None
        if guild is None:
            raise HTTPException(404, "Guild unavailable")
        return guild

    async def rule_request(request, action):
        if request.headers.get("x-mediaguard-action") != action:
            raise HTTPException(403, "Explicit action required")
        if not request.headers.get("content-type", "").startswith("application/json"):
            raise HTTPException(415, "JSON required")
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(422, "Invalid rule") from None
        if not isinstance(data, dict) or set(data) != {"guild_id", "name", "phrase", "enabled"}:
            raise HTTPException(422, "Invalid rule")
        guild = connected_guild(data["guild_id"])
        return guild["id"], data["name"], data["phrase"], data["enabled"]

    async def bounded_body(request, limit):
        declared = request.headers.get("content-length")
        if declared is not None and (not declared.isdecimal() or int(declared) > limit):
            raise HTTPException(413, "Request too large")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > limit:
                raise HTTPException(413, "Request too large")
        return bytes(body)

    async def json_request(request, action, fields, invalid, optional=frozenset(), limit=None):
        if request.headers.get("x-mediaguard-action") != action:
            raise HTTPException(403, "Explicit action required")
        if not request.headers.get("content-type", "").startswith("application/json"):
            raise HTTPException(415, "JSON required")
        try:
            data = json.loads(await bounded_body(request, limit)) if limit else await request.json()
        except ValueError:
            raise HTTPException(422, invalid) from None
        if not isinstance(data, dict) or not fields <= set(data) <= fields | optional:
            raise HTTPException(422, invalid)
        return connected_guild(data["guild_id"])["id"], data

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = request.url.hostname
        if host not in {"localhost", "127.0.0.1", "::1", "testserver"}:
            return JSONResponse({"detail": "Local operator access only"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and (urlsplit(origin).scheme != "http" or urlsplit(origin).hostname not in {"localhost", "127.0.0.1", "::1"}):
            return JSONResponse({"detail": "Untrusted origin"}, status_code=403)
        if request.method not in {"GET", "HEAD"} and origin and urlsplit(origin).netloc != request.url.netloc:
            return JSONResponse({"detail": "Untrusted origin"}, status_code=403)
        return await call_next(request)

    @app.get("/api/status")
    def status():
        return runtime.snapshot()

    @app.get("/api/activity")
    def activity():
        return runtime.activity.recent()

    @app.get("/api/protection")
    def protection(guild_id: str | None = None):
        if guild_id is not None:
            settings = runtime.database.protection_for(connected_guild(guild_id)["id"], runtime.config)
        else:
            settings = runtime.database.protection_for("0", runtime.config)
        return _protection_payload(settings)

    @app.get("/api/guilds")
    def guilds():
        try:
            return runtime.discord.inventory()
        except Exception:
            raise HTTPException(503, "Discord channel list unavailable") from None

    @app.post("/api/protection")
    async def save_protection(request: Request):
        if request.headers.get("x-mediaguard-action") != "save-protection":
            raise HTTPException(403, "Explicit save required")
        if not request.headers.get("content-type", "").startswith("application/json"):
            raise HTTPException(415, "JSON required")
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(422, "Invalid configuration") from None
        if not isinstance(data, dict) or "guild_id" not in data:
            raise HTTPException(422, "Invalid configuration")
        guild_id = _id(data["guild_id"])
        try:
            guild = next((item for item in runtime.discord.inventory() if item["id"] == str(guild_id)), None)
        except Exception:
            raise HTTPException(503, "Discord channel list unavailable") from None
        if guild is None:
            raise HTTPException(422, "Guild unavailable")
        try:
            settings = save_guild_protection(runtime.database, runtime.config, guild, data)
        except ConfigurationError as error:
            raise HTTPException(422, str(error)) from None
        runtime.activity.record("System", "protection_configuration_saved")
        return _protection_payload(settings)

    @app.get("/api/embed-rules")
    def embed_rules(guild_id: str):
        guild = connected_guild(guild_id)
        return [_rule_payload(rule) for rule in runtime.database.embed_rules(guild["id"])]

    @app.post("/api/embed-rules")
    async def create_embed_rule(request: Request):
        guild_id, name, phrase, enabled = await rule_request(request, "save-embed-rule")
        try:
            rule = save_phrase(runtime.database, guild_id, name, phrase, enabled)
        except ConfigurationError as error:
            raise HTTPException(422, str(error)) from None
        runtime.activity.record("System", "embed_rule_saved")
        return _rule_payload(rule)

    @app.put("/api/embed-rules/{rule_id}")
    async def update_embed_rule(rule_id: str, request: Request):
        rule_id = _rule_id(rule_id)
        guild_id, name, phrase, enabled = await rule_request(request, "save-embed-rule")
        try:
            rule = save_phrase(runtime.database, guild_id, name, phrase, enabled, rule_id)
        except ConfigurationError as error:
            raise HTTPException(404 if str(error) == "Rule unavailable" else 422, str(error)) from None
        runtime.activity.record("System", "embed_rule_saved")
        return _rule_payload(rule)

    @app.delete("/api/embed-rules/{rule_id}")
    def delete_embed_rule(rule_id: str, guild_id: str, request: Request):
        if request.headers.get("x-mediaguard-action") != "delete-embed-rule":
            raise HTTPException(403, "Explicit action required")
        guild_id = connected_guild(guild_id)["id"]
        try:
            delete_phrase(runtime.database, guild_id, _rule_id(rule_id))
        except ConfigurationError as error:
            raise HTTPException(404, str(error)) from None
        runtime.activity.record("System", "embed_rule_deleted")
        return {"deleted": True}

    @app.post("/api/filename-protection")
    async def update_filename_protection(request: Request):
        guild_id, data = await json_request(request, "save-filename-protection", {"guild_id", "enabled"},
                                            "Invalid configuration")
        try:
            settings = save_filename_protection(runtime.database, runtime.config, guild_id, data["enabled"])
        except ConfigurationError as error:
            raise HTTPException(422, str(error)) from None
        runtime.activity.record("System", "filename_protection_saved")
        return _protection_payload(settings)

    @app.get("/api/filename-rules")
    def filename_rules(guild_id: str):
        guild = connected_guild(guild_id)
        return [_filename_rule_payload(rule) for rule in runtime.database.filename_rules(guild["id"])]

    @app.post("/api/filename-rules")
    async def create_filename_rule(request: Request):
        guild_id, data = await json_request(request, "save-filename-rule", {"guild_id", "phrase", "enabled"},
                                            "Invalid rule", {"match_mode"})
        if "match_mode" in data and data["match_mode"] is None:
            raise HTTPException(422, "Invalid match mode")
        try:
            rule = save_filename_phrase(runtime.database, guild_id, data["phrase"], data["enabled"],
                                        match_mode=data.get("match_mode", "contains"))
        except ConfigurationError as error:
            raise HTTPException(422, str(error)) from None
        runtime.activity.record("System", "filename_rule_saved")
        return _filename_rule_payload(rule)

    @app.put("/api/filename-rules/{rule_id}")
    async def update_filename_rule(rule_id: str, request: Request):
        rule_id = _rule_id(rule_id)
        guild_id, data = await json_request(request, "save-filename-rule", {"guild_id", "phrase", "enabled"},
                                            "Invalid rule", {"match_mode"})
        if "match_mode" in data and data["match_mode"] is None:
            raise HTTPException(422, "Invalid match mode")
        try:
            rule = save_filename_phrase(runtime.database, guild_id, data["phrase"], data["enabled"], rule_id,
                                        data.get("match_mode"))
        except ConfigurationError as error:
            raise HTTPException(404 if str(error) == "Rule unavailable" else 422, str(error)) from None
        runtime.activity.record("System", "filename_rule_saved")
        return _filename_rule_payload(rule)

    @app.delete("/api/filename-rules/{rule_id}")
    def delete_filename_rule(rule_id: str, guild_id: str, request: Request):
        if request.headers.get("x-mediaguard-action") != "delete-filename-rule":
            raise HTTPException(403, "Explicit action required")
        guild_id = connected_guild(guild_id)["id"]
        try:
            delete_filename_phrase(runtime.database, guild_id, _rule_id(rule_id))
        except ConfigurationError as error:
            raise HTTPException(404, str(error)) from None
        runtime.activity.record("System", "filename_rule_deleted")
        return {"deleted": True}

    async def import_request(request, action):
        guild_id, data = await json_request(request, action, {"guild_id", "destination", "text"},
                                            "Invalid import", {"match_mode"}, IMPORT_REQUEST_BYTES)
        if "match_mode" in data and data["match_mode"] is None:
            raise HTTPException(422, "Invalid match mode")
        return guild_id, data

    @app.post("/api/phrase-import/preview")
    async def preview_phrase_import(request: Request):
        guild_id, data = await import_request(request, "preview-phrase-import")
        try:
            plan = plan_import(runtime.database, guild_id, data["destination"], data["text"], data.get("match_mode"))
        except ConfigurationError as error:
            raise HTTPException(422, str(error)) from None
        return public_plan(plan)

    @app.post("/api/phrase-import")
    async def execute_phrase_import(request: Request):
        guild_id, data = await import_request(request, "import-phrases")
        try:
            imported, plan = run_import(runtime.database, guild_id, data["destination"], data["text"],
                                        data.get("match_mode"))
        except ConfigurationError as error:
            raise HTTPException(422, str(error)) from None
        if not imported:
            return JSONResponse({"detail": plan["blocked_reason"], "preview": plan}, status_code=422)
        runtime.activity.record("System", "phrase_import_saved")
        return {"imported": True, "added": plan["new_count"], "existing_duplicates": plan["existing_duplicates"],
                "duplicates_in_file": plan["duplicates_in_file"], "ignored_empty": plan["ignored_empty"],
                "rule_count": plan["projected_count"], "max_count": plan["max_count"],
                "destination": plan["destination"]}

    if web_dist and web_dist.exists():
        app.mount("/assets", StaticFiles(directory=web_dist / "assets"), name="assets")

        @app.get("/{path:path}")
        def frontend(path: str):
            if path.startswith("api/"):
                raise HTTPException(404, "Not found")
            return FileResponse(web_dist / "index.html")
    return app
