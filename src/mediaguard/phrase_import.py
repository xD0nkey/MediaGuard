import sqlite3
import uuid

from .configuration import ConfigurationError, validate_filename_phrase, validate_match_mode, validate_phrase
from .database import RULE_LIMIT


IMPORT_BYTES = 128 * 1024
IMPORT_ENTRIES = 2000
PREVIEW_LIMIT = 100
DESTINATIONS = {"filename": "Blocked Filename Phrases", "embed": "Blocked Embed Phrases"}


def parse_import(text):
    if not isinstance(text, str):
        raise ConfigurationError("Import text must be a string")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise ConfigurationError("Import text is not valid UTF-8") from None
    if size > IMPORT_BYTES:
        raise ConfigurationError("Import exceeds the 128 KiB limit")
    entries = text.removeprefix("﻿").split(",")
    if len(entries) > IMPORT_ENTRIES:
        raise ConfigurationError(f"Import exceeds the {IMPORT_ENTRIES:,} entry limit")
    return [entry.strip() for entry in entries]


def _validate(destination, entry):
    if "\n" in entry or "\r" in entry:
        raise ConfigurationError("Contains a line break; separate phrases with commas")
    if destination == "filename":
        phrase, normalized = validate_filename_phrase(entry, True)
        return (phrase,), normalized
    name, phrase, normalized = validate_phrase(entry[:80], entry, True)
    return (name, phrase), normalized


def _existing(database, destination, guild_id):
    rules = database.filename_rules(guild_id) if destination == "filename" else database.embed_rules(guild_id)
    return {rule["normalized_phrase"] for rule in rules}


def plan_import(database, guild_id, destination, text, match_mode=None):
    if not isinstance(destination, str) or destination not in DESTINATIONS:
        raise ConfigurationError("Invalid import destination")
    if destination == "filename":
        match_mode = validate_match_mode("contains" if match_mode is None else match_mode)
    elif match_mode is not None:
        raise ConfigurationError("Match mode applies only to filename phrases")
    entries = parse_import(text)
    existing = _existing(database, destination, guild_id)
    seen = set()
    new = []
    invalid = []
    empty = in_file = already = 0
    for entry in entries:
        if not entry:
            empty += 1
            continue
        try:
            fields, normalized = _validate(destination, entry)
        except ConfigurationError as error:
            invalid.append({"phrase": entry[:200], "reason": str(error)})
            continue
        if normalized in seen:
            in_file += 1
            continue
        seen.add(normalized)
        if normalized in existing:
            already += 1
            continue
        new.append((fields, normalized))
    remaining = max(RULE_LIMIT - len(existing), 0)
    if not seen and not invalid:
        reason = "No phrases found"
    elif invalid:
        reason = "Fix invalid phrases before importing"
    elif len(new) > remaining:
        reason = f"Not enough capacity: {len(new)} new phrases but only {remaining} remaining"
    else:
        reason = None
    return {
        "destination": destination,
        "destination_label": DESTINATIONS[destination],
        "match_mode": match_mode,
        "parsed_entries": len(entries),
        "ignored_empty": empty,
        "unique_phrases": len(seen),
        "duplicates_in_file": in_file,
        "existing_duplicates": already,
        "invalid_count": len(invalid),
        "invalid": invalid[:PREVIEW_LIMIT],
        "new_count": len(new),
        "new_phrases": [fields[-1] for fields, _ in new[:PREVIEW_LIMIT]],
        "current_count": len(existing),
        "max_count": RULE_LIMIT,
        "remaining": remaining,
        "projected_count": len(existing) + len(new),
        "allowed": reason is None,
        "blocked_reason": reason,
        "_new": new,
    }


def public_plan(plan):
    return {key: value for key, value in plan.items() if not key.startswith("_")}


def run_import(database, guild_id, destination, text, match_mode=None):
    with database.mutation_lock:
        plan = plan_import(database, guild_id, destination, text, match_mode)
        if not plan["allowed"]:
            return False, public_plan(plan)
        rows = [(uuid.uuid4().hex, *fields, normalized, True, *((plan["match_mode"],) if destination == "filename" else ()))
                for fields, normalized in plan["_new"]]
        try:
            database.insert_rules(destination, guild_id, rows)
        except sqlite3.IntegrityError:
            raise ConfigurationError("A phrase was added at the same time; preview again") from None
        except ValueError as error:
            raise ConfigurationError(str(error)) from None
        return True, public_plan(plan)
