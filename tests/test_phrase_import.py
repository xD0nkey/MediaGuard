import sqlite3
import threading
from types import SimpleNamespace

import discord
import pytest
from fastapi.testclient import TestClient

from mediaguard.api import create_app
from mediaguard.configuration import (ConfigurationError, save_audio_formats, save_filename_phrase, save_phrase,
                                      set_filename_phrase_enabled, set_filename_phrase_match)
from mediaguard.database import RULE_LIMIT
from mediaguard.discord_commands import _paged
from mediaguard.phrase_import import parse_import, plan_import, run_import

from test_discord_commands import Interaction, command_app, invoke
from test_enforcement import Channel, Message, handle
from test_filename_protection import PNG, api, database, guarded
from test_inspection import attachment


def filename_rules(db, guild_id=1):
    return [(rule["phrase"], rule["match_mode"], rule["enabled"]) for rule in db.filename_rules(guild_id)]


@pytest.mark.parametrize("text, expected", [
    ("prohibitedword, blocked phrase, unwantedword", ["prohibitedword", "blocked phrase", "unwantedword"]),
    ("  alpha  ,\tbeta gamma\t", ["alpha", "beta gamma"]),
    ("alpha,,beta,", ["alpha", "", "beta", ""]),
    ("\ufeffalpha, beta", ["alpha", "beta"]),
    ("alpha,\r\nbeta,\r\ngamma\r\n", ["alpha", "beta", "gamma"]),
    ("alpha,\nbeta,\ngamma\n", ["alpha", "beta", "gamma"]),
    ("ünïcödé, 日本語", ["ünïcödé", "日本語"]),
    ("", [""]),
])
def test_parse_import(text, expected):
    assert parse_import(text) == expected


@pytest.mark.parametrize("text, message", [
    ("a" * (128 * 1024 + 1), "128 KiB"),
    ("é" * (64 * 1024 + 1), "128 KiB"),
    ("," * 2000, "2,000 entry"),
    ("alpha, \ud800", "UTF-8"),
    (b"alpha", "string"),
    (None, "string"),
])
def test_parse_rejects_oversized_and_invalid_text(text, message):
    with pytest.raises(ConfigurationError, match=message):
        parse_import(text)


def test_exactly_at_limits_is_accepted():
    assert len(parse_import("a" * (128 * 1024))) == 1
    assert len(parse_import("," * 1999)) == 2000


def test_newlines_are_not_delimiters(tmp_path):
    plan = plan_import(database(tmp_path), 1, "filename", "alpha\nbeta, gamma")
    assert plan["invalid_count"] == 1 and "line break" in plan["invalid"][0]["reason"]
    assert plan["allowed"] is False and plan["new_count"] == 1


@pytest.mark.parametrize("destination, mode, message", [
    ("other", None, "destination"),
    (None, None, "destination"),
    ("filename", "regex", "match mode"),
    ("filename", "", "match mode"),
    ("embed", "contains", "only to filename"),
])
def test_invalid_destination_and_mode(tmp_path, destination, mode, message):
    with pytest.raises(ConfigurationError, match=message):
        plan_import(database(tmp_path), 1, destination, "alpha", mode)


@pytest.mark.parametrize("destination, entry", [
    ("filename", "x" * 161), ("filename", "___"), ("filename", "--"), ("filename", "!!!"),
    ("embed", "x" * 161), ("embed", "!!!"), ("embed", "https://example.org/x"),
])
def test_invalid_entries_block_the_whole_import(tmp_path, destination, entry):
    db = database(tmp_path)
    plan = plan_import(db, 1, destination, f"alpha, {entry}, beta")
    assert (plan["invalid_count"], plan["new_count"], plan["allowed"]) == (1, 2, False)
    assert plan["blocked_reason"] == "Fix invalid phrases before importing"
    imported, _ = run_import(db, 1, destination, f"alpha, {entry}, beta")
    assert imported is False and db.filename_rules(1) == [] and db.embed_rules(1) == []


def test_empty_import_creates_nothing(tmp_path):
    db = database(tmp_path)
    imported, plan = run_import(db, 1, "filename", " , ,\n, ")
    assert imported is False and plan["blocked_reason"] == "No phrases found" and plan["ignored_empty"] == 4
    assert db.filename_rules(1) == []


def test_filename_defaults_to_contains_and_supports_whole_word(tmp_path):
    db = database(tmp_path)
    run_import(db, 1, "filename", "alpha, beta")
    run_import(db, 1, "filename", "gamma", "whole_word")
    assert filename_rules(db) == [("alpha", "contains", 1), ("beta", "contains", 1), ("gamma", "whole_word", 1)]


def test_embed_import_reuses_embed_rules(tmp_path):
    db = database(tmp_path)
    long_phrase = "word " * 30
    imported, plan = run_import(db, 1, "embed", f"Blocked  Phrase, {long_phrase.strip()}, blocked phrase")
    assert imported and plan["new_count"] == 2 and plan["duplicates_in_file"] == 1
    rules = db.embed_rules(1)
    assert [rule["normalized_phrase"] for rule in rules] == ["blocked phrase", long_phrase.strip()]
    assert rules[1]["name"] == long_phrase.strip()[:80].strip() and all(rule["enabled"] for rule in rules)
    assert "match_mode" not in rules[0]


def test_additive_import_reports_existing_duplicates(tmp_path):
    db = database(tmp_path)
    run_import(db, 1, "filename", "alpha, beta, gamma")
    imported, plan = run_import(db, 1, "filename", "beta, delta, epsilon")
    assert imported and (plan["new_count"], plan["existing_duplicates"]) == (2, 1)
    assert [rule["phrase"] for rule in db.filename_rules(1)] == ["alpha", "beta", "gamma", "delta", "epsilon"]


def test_normalized_duplicates_and_deterministic_counts(tmp_path):
    db = database(tmp_path)
    save_filename_phrase(db, 1, "blocked phrase", True)
    plan = plan_import(db, 1, "filename",
                       "Blocked_Phrase, blocked-phrase, newphrase, NEWPHRASE, newphrase, , BLOCKED PHRASE")
    assert {key: plan[key] for key in ("parsed_entries", "ignored_empty", "unique_phrases", "duplicates_in_file",
                                       "existing_duplicates", "invalid_count", "new_count")} == {
        "parsed_entries": 7, "ignored_empty": 1, "unique_phrases": 2, "duplicates_in_file": 4,
        "existing_duplicates": 1, "invalid_count": 0, "new_count": 1}
    assert plan["new_phrases"] == ["newphrase"]


def test_existing_rules_keep_id_state_and_mode(tmp_path):
    db = database(tmp_path)
    run_import(db, 1, "filename", "alpha, beta")
    alpha, beta = db.filename_rules(1)
    set_filename_phrase_enabled(db, 1, alpha["rule_id"], False)
    set_filename_phrase_match(db, 1, beta["rule_id"], "whole_word")
    before = db.filename_rules(1)
    imported, plan = run_import(db, 1, "filename", "ALPHA, Beta, gamma", "whole_word")
    assert imported and plan["existing_duplicates"] == 2
    assert db.filename_rules(1)[:2] == before
    assert filename_rules(db)[2] == ("gamma", "whole_word", 1)
    imported, plan = run_import(db, 1, "filename", "alpha, beta", "contains")
    assert imported and plan["new_count"] == 0 and db.filename_rules(1)[:2] == before


def test_collections_are_independent(tmp_path):
    db = database(tmp_path)
    run_import(db, 1, "filename", "prohibitedword")
    assert db.embed_rules(1) == []
    imported, plan = run_import(db, 1, "embed", "prohibitedword")
    assert imported and plan["new_count"] == 1
    assert len(db.filename_rules(1)) == 1 and len(db.embed_rules(1)) == 1


def dump(db):
    with db.connect() as connection:
        return list(connection.iterdump())


def test_preview_is_read_only_and_bounded(tmp_path):
    db = database(tmp_path)
    save_filename_phrase(db, 1, "existing", True)
    before = dump(db)
    text = ", ".join([f"phrase{index}" for index in range(1500)] + ["x" * 200] * 150 + ["existing"])
    plan = plan_import(db, 1, "filename", text)
    assert dump(db) == before and len(db.filename_rules(1)) == 1
    assert plan["new_count"] == 1500 and len(plan["new_phrases"]) == 100
    assert plan["invalid_count"] == 150 and len(plan["invalid"]) == 100
    assert all(len(item["phrase"]) <= 200 for item in plan["invalid"])
    assert (plan["current_count"], plan["max_count"], plan["remaining"], plan["projected_count"]) == (1, 500, 499, 1501)
    assert not any(key.startswith("_") for key in __import__("mediaguard.phrase_import").phrase_import.public_plan(plan))


def test_capacity_exceeding_import_is_blocked_without_insertion(tmp_path):
    db = database(tmp_path)
    run_import(db, 1, "filename", ", ".join(f"rule{index}" for index in range(498)))
    plan = plan_import(db, 1, "filename", "rule1, new1, new2, new3")
    assert (plan["remaining"], plan["new_count"], plan["allowed"]) == (2, 3, False)
    assert "only 2 remaining" in plan["blocked_reason"]
    imported, _ = run_import(db, 1, "filename", "rule1, new1, new2, new3")
    assert imported is False and len(db.filename_rules(1)) == 498
    imported, plan = run_import(db, 1, "filename", "rule1, rule2, new1, new2")
    assert imported and plan["projected_count"] == 500 and len(db.filename_rules(1)) == 500


def test_database_failure_rolls_back_entire_batch(tmp_path):
    db = database(tmp_path)
    save_filename_phrase(db, 1, "conflict", True)
    rows = [(f"{index:032x}", f"new{index}", f"new{index}", True, "contains") for index in range(5)]
    rows.append(("f" * 32, "conflict", "conflict", True, "contains"))
    with pytest.raises(sqlite3.IntegrityError):
        db.insert_rules("filename", 1, rows)
    assert [rule["phrase"] for rule in db.filename_rules(1)] == ["conflict"]


def test_failure_during_run_import_inserts_nothing(tmp_path, monkeypatch):
    db = database(tmp_path)
    original = db.insert_rules

    def failing(collection, guild_id, rows):
        original(collection, guild_id, rows + [rows[0]])

    monkeypatch.setattr(db, "insert_rules", failing)
    with pytest.raises(ConfigurationError, match="preview again"):
        run_import(db, 1, "embed", "alpha, beta, gamma")
    assert db.embed_rules(1) == []


def test_execution_revalidates_against_current_state(tmp_path):
    db = database(tmp_path)
    text = "alpha, beta, gamma"
    preview = plan_import(db, 1, "filename", text)
    assert preview["new_count"] == 3
    save_filename_phrase(db, 1, "BETA", False, match_mode="whole_word")
    imported, plan = run_import(db, 1, "filename", text)
    assert imported and (plan["new_count"], plan["existing_duplicates"]) == (2, 1)
    assert ("BETA", "whole_word", 0) in filename_rules(db)
    run_import(db, 1, "filename", ", ".join(f"fill{index}" for index in range(495)))
    preview = plan_import(db, 1, "filename", "x1, x2")
    assert preview["allowed"]
    save_filename_phrase(db, 1, "late", True)
    imported, plan = run_import(db, 1, "filename", "x1, x2")
    assert imported is False and plan["remaining"] == 1 and len(db.filename_rules(1)) == 499


def test_concurrent_imports_and_individual_additions(tmp_path):
    db = database(tmp_path)
    errors = []

    def guarded_call(action):
        try:
            action()
        except Exception as error:
            errors.append(error)

    calls = [lambda index=index: run_import(db, 1, "filename", ", ".join(f"shared{item}" for item in range(40)))
             for index in range(4)]
    calls += [lambda index=index: save_filename_phrase(db, 1, f"single{index}", True) for index in range(10)]
    calls += [lambda: run_import(db, 1, "embed", "shared0, shared1")]
    threads = [threading.Thread(target=guarded_call, args=(call,)) for call in calls]
    for item in threads:
        item.start()
    for item in threads:
        item.join()
    assert errors == []
    names = [rule["normalized_phrase"] for rule in db.filename_rules(1)]
    assert len(names) == len(set(names)) == 50
    assert len(db.embed_rules(1)) == 2


def test_import_leaves_settings_and_other_guilds_unchanged(tmp_path):
    db = database(tmp_path)
    config = SimpleNamespace(protection_enabled=False, protected_channel_ids=(), notifications_enabled=False,
                             detection_channel_id=None, moderation_mode="auto_delete")
    db.save_protection(1, False, [11], True, 13, (70,), "report", "warn_only")
    save_audio_formats(db, config, 1, ["mp3"])
    run_import(db, 2, "filename", "other")
    before = db.protection_for(1, config)
    run_import(db, 1, "filename", "alpha, other")
    run_import(db, 1, "embed", "alpha")
    assert db.protection_for(1, config) == before
    assert before["filename_protection_enabled"] is False and before["enabled"] is False
    assert [rule["phrase"] for rule in db.filename_rules(2)] == ["other"]
    assert [rule["phrase"] for rule in db.filename_rules(1)] == ["alpha", "other"]


def import_call(client, path="/api/phrase-import/preview", action="preview-phrase-import", **body):
    payload = {"guild_id": "1", "destination": "filename", "text": "alpha, beta", **body}
    return client.post(path, json=payload, headers={"x-mediaguard-action": action})


def test_api_preview_and_import(api):
    app, client = api
    preview = import_call(client)
    assert preview.status_code == 200 and preview.json()["new_count"] == 2 and preview.json()["allowed"]
    assert client.get("/api/filename-rules?guild_id=1").json() == []
    result = import_call(client, "/api/phrase-import", "import-phrases", match_mode="whole_word")
    assert result.json() == {"imported": True, "added": 2, "existing_duplicates": 0, "duplicates_in_file": 0,
                             "ignored_empty": 0, "rule_count": 2, "max_count": 500, "destination": "filename"}
    rules = client.get("/api/filename-rules?guild_id=1").json()
    assert [(rule["phrase"], rule["match_mode"], rule["enabled"]) for rule in rules] == [
        ("alpha", "whole_word", True), ("beta", "whole_word", True)]
    embed = import_call(client, "/api/phrase-import", "import-phrases", destination="embed")
    assert embed.json()["added"] == 2
    assert [rule["phrase"] for rule in client.get("/api/embed-rules?guild_id=1").json()] == ["alpha", "beta"]
    assert client.get("/api/protection?guild_id=1").json()["filename_protection_enabled"] is False


def test_api_blocked_import_returns_fresh_preview(api):
    _, client = api
    response = import_call(client, "/api/phrase-import", "import-phrases", text="alpha, " + "x" * 161)
    assert response.status_code == 422
    assert response.json()["detail"] == "Fix invalid phrases before importing"
    assert response.json()["preview"]["invalid_count"] == 1
    assert client.get("/api/filename-rules?guild_id=1").json() == []


@pytest.mark.parametrize("path, action", [("/api/phrase-import/preview", "preview-phrase-import"),
                                          ("/api/phrase-import", "import-phrases")])
def test_api_security_and_validation(api, tmp_path, path, action):
    app, client = api
    files_before = sorted(item.name for item in tmp_path.rglob("*") if "sqlite" not in item.name)
    body = {"guild_id": "1", "destination": "filename", "text": "alpha"}
    assert client.post(path, json=body).status_code == 403
    assert client.post(path, json=body, headers={"x-mediaguard-action": "save-filename-rule"}).status_code == 403
    assert client.post(path, content=b"{}", headers={"x-mediaguard-action": action}).status_code == 415
    assert client.post(path, json=body, headers={"x-mediaguard-action": action,
                                                 "origin": "http://example.org"}).status_code == 403
    remote = TestClient(create_app(app), base_url="http://example.org")
    assert remote.post(path, json=body, headers={"x-mediaguard-action": action}).status_code == 403
    for changes in ({"path": "C:/words.txt"}, {"file": "words.txt"}, {"destination": "audio"},
                    {"match_mode": None}, {"match_mode": "regex"}, {"text": 5}, {"guild_id": "999"}):
        response = client.post(path, json={**body, **changes}, headers={"x-mediaguard-action": action})
        assert response.status_code in (404, 422), changes
    missing = {key: value for key, value in body.items() if key != "text"}
    assert client.post(path, json=missing, headers={"x-mediaguard-action": action}).status_code == 422
    assert client.post(path, content=b"{not json", headers={"x-mediaguard-action": action,
                                                            "content-type": "application/json"}).status_code == 422
    assert client.post(path, content=b"\xff\xfe", headers={"x-mediaguard-action": action,
                                                           "content-type": "application/json"}).status_code == 422
    huge = {**body, "text": "a" * (600 * 1024)}
    assert client.post(path, json=huge, headers={"x-mediaguard-action": action}).status_code == 413
    large = {**body, "text": "a" * (128 * 1024 + 1)}
    assert client.post(path, json=large, headers={"x-mediaguard-action": action}).status_code == 422
    assert client.post(path, content=b"x" * 10, headers={"x-mediaguard-action": action,
                                                         "content-type": "application/json",
                                                         "content-length": "999999999"}).status_code == 413
    assert sorted(item.name for item in tmp_path.rglob("*") if "sqlite" not in item.name) == files_before
    assert client.get("/api/filename-rules?guild_id=1").json() == []


def run_command(client, guild, group, command, **options):
    interaction = Interaction(guild)
    invoke(client, group, command, interaction, **options)
    return interaction.response.messages[-1][0]


def test_imported_rules_work_with_existing_commands(command_app):
    app, client, guild = command_app
    run_import(app.database, 1, "filename", "alpha, beta")
    run_import(app.database, 1, "embed", "gamma")
    assert "1. alpha (enabled, Contains)" in run_command(client, guild, "blocked-filename", "list")
    assert "1. gamma (enabled)" in run_command(client, guild, "blocked-phrase", "list")
    assert run_command(client, guild, "blocked-filename", "disable", phrase="alpha") == "Filename phrase disabled."
    assert run_command(client, guild, "blocked-filename", "set-match", phrase="beta",
                       match=SimpleNamespace(value="whole_word")) == "Filename phrase now uses Whole Word matching."
    assert run_command(client, guild, "blocked-filename", "remove", phrase="alpha") == "Filename phrase removed."
    assert run_command(client, guild, "blocked-phrase", "disable", phrase="gamma") == "Blocked phrase disabled."
    assert run_command(client, guild, "blocked-phrase", "remove", phrase="gamma") == "Blocked phrase removed."
    assert [(rule["phrase"], rule["match_mode"]) for rule in app.database.filename_rules(1)] == [("beta", "whole_word")]
    names = {command.qualified_name for command in client.tree.walk_commands()}
    assert not any("import" in name for name in names)
    with app.database.connect() as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == {"schema_migrations", "guild_protection", "blocked_embed_phrases", "blocked_filename_phrases"}


def test_list_commands_paginate_large_collections(command_app):
    app, client, guild = command_app
    phrases = [f"{index:03d}-" + "*" * 150 for index in range(500)]
    run_import(app.database, 1, "filename", ", ".join(phrases))
    run_import(app.database, 1, "embed", ", ".join(f"embed{index:03d} " + "w" * 150 for index in range(500)))
    for group in ("blocked-filename", "blocked-phrase"):
        first = run_command(client, guild, group, "list")
        assert "(page 1 of " in first and "Use page:2" in first and len(first) <= 1950
        total = int(first.split("(page 1 of ")[1].split(")")[0])
        seen = set()
        for page in range(1, total + 1):
            output = run_command(client, guild, group, "list", page=page)
            assert len(output) <= 1950
            seen.update(line.split(".")[0] for line in output.split("\n")[1:] if line[:1].isdigit())
        assert seen == {str(index) for index in range(1, 501)}
        assert f"(page {total} of {total})" in run_command(client, guild, group, "list", page=500)


def test_paged_single_page_keeps_existing_format():
    assert _paged("Blocked filename phrases:", [], 1) == "Blocked filename phrases:\nNone"
    assert _paged("Blocked filename phrases:", ["1. a (enabled, Contains)"], 3) == (
        "Blocked filename phrases:\n1. a (enabled, Contains)")


@pytest.mark.parametrize("collection", ["filename", "embed"])
def test_capacity_is_500_for_individual_and_bulk_additions(tmp_path, collection):
    db = database(tmp_path)
    assert RULE_LIMIT == 500
    imported, _ = run_import(db, 1, collection, ", ".join(f"rule{index}" for index in range(499)))
    assert imported
    rules = db.filename_rules if collection == "filename" else db.embed_rules
    first = rules(1)[0]
    if collection == "filename":
        set_filename_phrase_enabled(db, 1, first["rule_id"], False)
        save_filename_phrase(db, 1, "last", True)
        with pytest.raises(ConfigurationError, match="Rule limit reached"):
            save_filename_phrase(db, 1, "overflow", True)
    else:
        save_phrase(db, 1, "Last", "last", True)
        with pytest.raises(ConfigurationError, match="Rule limit reached"):
            save_phrase(db, 1, "Overflow", "overflow", True)
    assert len(rules(1)) == 500
    imported, plan = run_import(db, 1, collection, "rule1, last")
    assert imported and plan["new_count"] == 0
    imported, plan = run_import(db, 1, collection, "overflow")
    assert imported is False and plan["remaining"] == 0
    assert len(rules(1)) == 500


def test_imported_rules_drive_live_detection(tmp_path):
    runtime, fetches = guarded(tmp_path, phrases=())
    run_import(runtime.database, 1, "filename", "importedword", "whole_word")
    run_import(runtime.database, 1, "embed", "imported phrase")
    destination = Channel(40)
    loose = Message(attachment("importedwords.png", PNG, "image/png"), detection_channel=destination)
    loose.embeds = []
    handle(runtime, loose)
    exact = Message(attachment("importedword.png", PNG, "image/png"), detection_channel=destination, message_id=31)
    exact.embeds = []
    handle(runtime, exact)
    embed = Message(detection_channel=destination, message_id=32)
    embed.embeds = [discord.Embed(title="an imported phrase here")]
    handle(runtime, embed)
    assert (loose.deletes, exact.deletes, embed.deletes) == (0, 1, 1)
    assert [sent["embed"].title for sent in destination.sent] == ["Prohibited attachment filename",
                                                                  "Blocked embed phrase"]


def test_import_alone_triggers_no_moderation(tmp_path):
    runtime, _ = guarded(tmp_path, phrases=())
    calls = []
    runtime.discord.handle_message = lambda *args, **kwargs: calls.append(args)
    with TestClient(create_app(runtime)) as client:
        runtime.discord.inventory = lambda: [{"id": "1", "name": "One", "channels": [], "roles": []}]
        assert import_call(client, "/api/phrase-import", "import-phrases").status_code == 200
    assert calls == [] and runtime.discord._historical_cleanups == {}
