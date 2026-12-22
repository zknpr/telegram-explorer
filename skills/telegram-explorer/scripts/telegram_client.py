#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["telethon==1.46.0"]
# ///
"""
Telegram client CLI for AI coding agents.

Wraps Telethon into a CLI with JSON output for all operations:
dialogs, messages, send, reply, forward, react, edit, delete,
info, participants, download, upload, search, pinned, buttons, click.

State lives in one per-account directory (see HOME_DIR below):
  credentials.json   api_id / api_hash (or TELEGRAM_API_ID / TELEGRAM_API_HASH)
  telegram.session   Telethon session, created by the `login` subcommand
  cache.json         chat/alias cache

All output is JSON to stdout. Errors go to stderr with non-zero exit.
"""

import argparse
import asyncio
import base64
import contextlib
import getpass
import json
import os
import re
import sys
from pathlib import Path

# --- Resolve paths for config, session, and cache ---
# TELEGRAM_EXPLORER_HOME selects the account directory; point it at a different
# directory per account. Credentials, session, and cache all live inside it, so
# an alias learned on one account can never resolve (and send) to a chat ID
# from another.
HOME_DIR = Path(os.environ.get(
    "TELEGRAM_EXPLORER_HOME",
    Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "telegram-explorer",
)).expanduser()
CREDS_PATH = HOME_DIR / "credentials.json"
# Telethon appends ".session" to the name it is given.
SESSION_PATH = HOME_DIR / "telegram"
SESSION_FILE = HOME_DIR / "telegram.session"
# Cache file location; overridable via TELEGRAM_CACHE_PATH for tests.
CACHE_PATH = Path(os.environ.get("TELEGRAM_CACHE_PATH", HOME_DIR / "cache.json"))
# Default media download directory. Deliberately outside the current working
# directory: media filenames are chosen by the sender, and dropping e.g. an
# attacker-named conftest.py into whatever repo the agent is working in is a
# code-execution foothold.
DOWNLOAD_DIR = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") \
    / "telegram-explorer" / "downloads"

# Import the cache module (same directory as this file).
from cache import AmbiguousMatchError, Cache

# Module-level cache instance. Loaded once per script invocation.
# Each CLI call is a fresh process, so there is no cross-invocation memory
# concern; state lives entirely in the on-disk JSON file.
_CACHE = Cache(CACHE_PATH)

# Bot API tokens, as BotFather sends them in clear text. Output goes into agent
# transcripts that stay on disk, and a token is full control of the bot, so it is
# hidden unless --show-tokens is given. The part before the colon is the bot's
# public ID and stays readable.
_BOT_TOKEN_RE = re.compile(r"(\d{8,12}):[A-Za-z0-9_-]{30,}")
_SHOW_TOKENS = False


def _hide_bot_tokens(data):
    """Return `data` with every bot token inside its strings masked."""
    if isinstance(data, str):
        return _BOT_TOKEN_RE.sub(r"\1:[bot token hidden, use --show-tokens]", data)
    if isinstance(data, dict):
        return {k: _hide_bot_tokens(v) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [_hide_bot_tokens(v) for v in data]
    return data


def _emit_json(data):
    """
    Emit JSON to stdout with a 'warnings' field if the cache recorded any
    (e.g. from corrupt-file recovery). This is the standard output envelope
    for commands that want to surface cache warnings alongside their
    results.

    When _CACHE.warnings is non-empty the payload is wrapped:
      {"warnings": [...], "data": <original payload>}
    When empty the original payload is printed directly so existing callers
    are not broken (no wrapping on the happy path).
    """
    if _CACHE.warnings:
        # Wrap the result in an envelope only when warnings exist; otherwise
        # preserve the original shape (plain array or object) so existing
        # callers are not broken.
        data = {"warnings": list(_CACHE.warnings), "data": data}
    if not _SHOW_TOKENS:
        # After wrapping: warnings can quote titles that other people chose.
        data = _hide_bot_tokens(data)
    print(json.dumps(data, indent=2, ensure_ascii=False))


class NotLoggedInError(RuntimeError):
    """Raised when credentials or an authorized session are missing."""


def _creds_from_env():
    """
    Return (api_id, api_hash) from TELEGRAM_API_ID / TELEGRAM_API_HASH, or
    None if either is unset. Env vars take precedence over credentials.json
    so harnesses that inject secrets via environment need no file at all.
    """
    api_id = os.environ.get("TELEGRAM_API_ID")
    api_hash = os.environ.get("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        return None
    try:
        return int(api_id), api_hash
    except ValueError:
        raise ValueError("TELEGRAM_API_ID must be an integer") from None


def load_creds():
    """
    Load api_id and api_hash from the environment, falling back to
    HOME_DIR/credentials.json. Raises NotLoggedInError if neither exists,
    ValueError if the file is malformed.
    """
    env = _creds_from_env()
    if env:
        return env
    if not CREDS_PATH.exists():
        raise NotLoggedInError(
            f"No Telegram API credentials: set TELEGRAM_API_ID/TELEGRAM_API_HASH "
            f"or run the `login` subcommand in a terminal to create {CREDS_PATH}"
        )
    with open(CREDS_PATH, "r") as f:
        creds = json.load(f)
    if "api_id" not in creds or "api_hash" not in creds:
        raise ValueError(f"{CREDS_PATH} must contain 'api_id' and 'api_hash'")
    return creds["api_id"], creds["api_hash"]


def _write_creds(api_id, api_hash):
    """Write credentials.json, owner-only (0600) from the moment it exists."""
    HOME_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(CREDS_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"api_id": api_id, "api_hash": api_hash}, f, indent=2)
    # O_CREAT's mode only applies to new files; tighten a pre-existing one too.
    os.chmod(CREDS_PATH, 0o600)


def _restrict_permissions():
    """
    chmod the session and credentials files to 0600 if they exist.

    The session file holds the account's MTProto auth key: anyone who can
    read it is logged in as the user, with no login code or 2FA prompt.
    Telethon creates it with the process umask (0644 under the common 022),
    which on a multi-user machine hands the account to every local user.
    """
    for path in (SESSION_FILE, CREDS_PATH):
        if path.exists():
            os.chmod(path, 0o600)


def make_client():
    """
    Create and return a TelegramClient using stored creds and session.
    The session file in HOME_DIR is reused across calls so no
    re-authentication is needed.
    """
    from telethon import TelegramClient
    api_id, api_hash = load_creds()
    HOME_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)

    class Client(TelegramClient):
        async def __call__(self, request, *args, **kwargs):
            return _without_communities(await super().__call__(request, *args, **kwargs))

    client = Client(str(SESSION_PATH), api_id, api_hash)
    _restrict_permissions()
    # Disable default markdown parsing to prevent escaping special chars
    # like ! → \! in sent/edited messages.
    client.parse_mode = None
    return client


@contextlib.asynccontextmanager
async def open_client():
    """
    Connect an already-authorized client, without Telethon's interactive
    start(). `async with TelegramClient` calls start(), which prompts on
    stdin for a phone number when the session is not authorized; under an
    agent harness that either fails with an opaque EOFError or hangs on a
    pty. Fail fast with an actionable error instead.
    """
    client = make_client()
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise NotLoggedInError(
                f"No authorized Telegram session at {SESSION_FILE}. The user must "
                f"run the `login` subcommand themselves in an interactive terminal."
            )
        yield client
    finally:
        await client.disconnect()


def _without_communities(result):
    """
    Telethon 1.46 breaks on a chat list that contains one of Telegram's "communities": DialogCommunity
    has no peer. Point each one at a chat that isn't there, which Telethon skips. Taking them out
    would shorten the page, and Telethon reads a short page as the end of the list.
    """
    from telethon.tl.types import Community, PeerChannel

    found = [d for d in getattr(result, "dialogs", None) or [] if type(d).__name__ == "DialogCommunity"]
    if found:
        titles = {c.id: c.title for c in result.chats if isinstance(c, Community)}
        result.chats = [c for c in result.chats if not isinstance(c, Community)]
        for dialog in found:
            dialog.peer, dialog.top_message = PeerChannel(0), 0
            _CACHE.warnings.append(f"the community {titles.get(dialog.community_id, dialog.community_id)!r} "
                                   "is not in this list; communities are not supported yet")
    return result


async def resolve_entity(client, identifier):
    """
    Resolve a chat identifier to a Telethon entity.
    Handles numeric IDs correctly by detecting the ID range:
      - IDs starting with -100 are channels/supergroups (strip -100 prefix)
      - Negative IDs are legacy group chats
      - Positive IDs are users
    Strings (usernames, phones, links) are passed through to get_entity directly.
    """
    from telethon.tl.types import PeerUser, PeerChat, PeerChannel

    # --- Try to parse as integer for numeric ID handling ---
    try:
        num_id = int(identifier)
    except (ValueError, TypeError):
        # Not numeric — treat as username, phone, or link
        return await client.get_entity(identifier)

    # --- Numeric ID: determine type from sign and prefix ---
    if num_id > 0:
        # Positive = user ID
        return await client.get_entity(PeerUser(num_id))
    elif str(num_id).startswith("-100"):
        # Channel/supergroup: strip the -100 prefix to get the real channel ID
        channel_id = int(str(num_id)[4:])
        return await client.get_entity(PeerChannel(channel_id))
    else:
        # Negative without -100 prefix = legacy group chat
        return await client.get_entity(PeerChat(abs(num_id)))


def _entity_to_cache_dict(entity):
    """
    Convert a Telethon entity (User/Chat/Channel) into the dict shape
    that cache.upsert_* methods expect.

    The `id` field stores Telegram's SIGNED WIRE-FORMAT id, not Telethon's
    raw positive `entity.id`. This matters because:

      - Telegram's own URLs, share sheets, and official clients all use
        the signed form (`-1001234567890` for channels). Storing the same
        format means `cache-list` output is copy-pasteable into other
        contexts and matches what `dialogs` already emits via `dialog.id`.
      - It lets us re-resolve cache hits with a single call to
        `resolve_entity(client, cached["id"])`, whose existing int-sign
        branching handles each type correctly. No type-dispatched
        `_entity_from_cached` helper is needed.

    Wire-form encoding per Telethon convention:
      - User: `entity.id` (positive)
      - Chat (legacy group): `-entity.id`
      - Channel / supergroup: `-(1_000_000_000_000 + entity.id)` (the
        `-100…` prefix form)
    """
    entity_type = type(entity).__name__
    if entity_type == "User":
        simple_type = "user"
        wire_id = entity.id
        first = getattr(entity, "first_name", None) or ""
        last = getattr(entity, "last_name", None) or ""
        display = f"{first} {last}".strip() or getattr(entity, "username", None) or str(entity.id)
    elif entity_type == "Chat":
        simple_type = "group"
        # Legacy chat ids go negative in wire form.
        wire_id = -entity.id
        display = getattr(entity, "title", None) or str(entity.id)
    elif entity_type == "Channel":
        # Channels and supergroups share wire-form: -1000000000000 - id.
        simple_type = "channel"
        wire_id = -(1_000_000_000_000 + entity.id)
        display = getattr(entity, "title", None) or str(entity.id)
    else:
        # Unknown entity class — fall back to the bare id and let downstream
        # callers decide.
        simple_type = entity_type.lower()
        wire_id = entity.id
        display = str(entity.id)

    return {
        "id": str(wire_id),
        "name": display,
        "type": simple_type,
    }



def _migrated_to(entity):
    """Signed ID of the supergroup a basic group was converted to, or None."""
    target = getattr(entity, "migrated_to", None)
    return -(1_000_000_000_000 + target.channel_id) if target else None


def _remember_migration(chat):
    """Fold a converted basic group's cache entry into its supergroup's."""
    new_id = str(_migrated_to(chat))
    # The old title is frozen at conversion; prefer the name already known.
    name = _CACHE.entries.get(new_id, {}).get("name") or chat.title
    _CACHE.merge_migrated(str(-chat.id), {"id": new_id, "name": name, "type": "channel"})


async def _merge_migrated_groups(client, chat_ids):
    """Ask Telegram which of these basic groups were converted and merge those.
    Returns whether any was."""
    from telethon.tl.functions.messages import GetChatsRequest

    if not chat_ids:
        return False
    found = await client(GetChatsRequest([abs(int(i)) for i in chat_ids]))
    converted = [c for c in found.chats if _migrated_to(c)]
    for chat in converted:
        _remember_migration(chat)
    return bool(converted)


_SELF_NAMES = ("me", "self")  # Telethon's names for the account itself (Saved Messages)


def _is_guess(query):
    """
    True unless `query` names exactly one account by itself: a numeric ID,
    +phone, valid @username, t.me link, or me/self.

    get_entity() reads a bare word as a public username ("marco" becomes
    whoever owns @marco) and falls back to a display-name match for an invalid
    one ("@Marco Rossi"). Both are chosen by strangers, so outbound commands
    must never hand it text that did not resolve from the cache, and what a read
    finds this way is cached as `guessed`.
    """
    from telethon.utils import parse_username

    if query.lower() in _SELF_NAMES:
        return False
    if not _CACHE.looks_like_id(query):
        return True
    is_link_or_username = query.startswith("@") or "/" in query
    return is_link_or_username and not parse_username(query)[0]


def _refuse_guess(query):
    if not _is_guess(query):
        return
    raise LookupError(
        f"{query!r} is not a known chat name or alias, so nothing was done. Use "
        "@username, a numeric ID or a t.me link, or run `dialogs` to cache chat names."
    )


async def resolve_chat_with_cache(client, query, strict=False, touch=True, history=True,
                                  message_ids=False):
    """
    Resolve a <chat> argument via the cache first, with invalidate-on-failure
    and retry. On any non-synthetic resolution path (cache hit, cache miss,
    or direct-ID), the fresh Telethon entity is upserted operationally so
    the cache accretes from every call.

    Direct IDs (numeric, -100..., @username, +phone, t.me/...) skip the
    cache LOOKUP (cache.resolve returns a `_synthetic` dict) but still
    populate the cache afterwards — this fixes the inconsistency where
    `send "dev chat"` would cache but `send -1001234567890` would not.

    strict=True (outbound commands) disables the recency tiebreak between
    several partial name matches, so a look-alike display name whose chat
    was merely read more recently can't silently receive outbound content.
    It also refuses text that only Telethon could guess at (_refuse_guess).

    touch=False caches the entity without making it the `last` used chat, for
    arguments that are not the conversation itself (the <user> of `promote`).

    Converted groups: a name, alias or `last` that leads to a basic group which
    became a supergroup follows Telegram's pointer to the new chat. The old ID
    itself still reads the old history, but is refused when strict: message IDs
    start over in the supergroup, so `delete <old id> --message-ids 5` must not
    be redirected to an unrelated message. history=False refuses it as well, for
    reads about members, which the old group no longer has. For the same reason
    message_ids=True (the command names messages by ID) refuses the one call
    that discovers a conversion: the caller's IDs may come from the old group.

    Invalidation: if a cache-hit's re-resolution fails with "not found" /
    "invalid peer" class errors, drop the stale entry and retry via the
    original query string. Does NOT retry for `last` (no meaningful query
    to retry against) — clean error instead.

    Returns: the Telethon entity object.
    """
    from telethon.errors import (
        PeerIdInvalidError, ChannelPrivateError,
        UsernameNotOccupiedError, UserIdInvalidError,
    )
    STALE_ERRORS = (PeerIdInvalidError, ChannelPrivateError,
                    UsernameNotOccupiedError, UserIdInvalidError)

    cached, guessed, discovered = None, False, False
    # me/self skip the cache: "me" would otherwise partially match "James".
    if query.lower() not in _SELF_NAMES:
        try:
            try:
                cached = _CACHE.resolve(query, api_fallback_fn=None, strict=strict)
            except AmbiguousMatchError as exc:
                # The usual cause is a converted group beside its supergroup.
                groups = [c["id"] for c in exc.candidates
                          if _CACHE.entries[c["id"]].get("type") == "group"]
                if not await _merge_migrated_groups(client, groups):
                    raise
                _CACHE.save_atomic()
                discovered = True
                cached = _CACHE.resolve(query, api_fallback_fn=None, strict=strict)
        except LookupError:
            pass  # cache miss — use the query string directly

    # Pick the identifier we'll hand to Telethon. For a cache hit, that's
    # the stored wire-form id; for miss or direct-ID, it's the raw query.
    if cached is not None and not cached.get("_synthetic"):
        # Cache hit (non-direct): use the stored wire-form id.
        ident = cached["id"]
        guessed = bool(cached.get("guessed"))  # reading it again confirms nothing
        try:
            entity = await resolve_entity(client, ident)
        except STALE_ERRORS:
            # Stale cached entry: drop it and retry with the original query.
            # Works for direct-ID forms and @usernames; a plain name that only
            # matched via cache partial-match has no retry target and will
            # surface the Telethon error to the caller. `last` has no
            # meaningful retry target — raise a clean LookupError instead.
            _CACHE.drop(cached["id"])
            _CACHE.save_atomic()
            if query == "last":
                raise LookupError(
                    "last-used chat no longer exists; cache entry removed"
                )
            if strict:
                _refuse_guess(query)
            guessed = _is_guess(query)
            entity = await resolve_entity(client, query)
    else:
        # Direct-ID short-circuit OR cache miss: resolve via the raw query.
        # `resolve_entity` already handles all direct-ID forms and will
        # raise a Telethon error if the chat is unknown.
        if strict:
            _refuse_guess(query)
        guessed = _is_guess(query)
        entity = await resolve_entity(client, query)

    if _migrated_to(entity):
        _remember_migration(entity)
        _CACHE.save_atomic()
        if cached is None or cached.get("_synthetic"):
            moved = (f"group {-entity.id} became the supergroup {_migrated_to(entity)}; "
                     "message IDs are different there")
            if strict or not history:
                raise ValueError(f"{moved}. Nothing was done; use the new ID")
            print(json.dumps({"warning": f"{moved}. This reads the old group's history"}), file=sys.stderr)
            return entity
        discovered = True
        entity = await client.get_entity(entity.migrated_to)
    if discovered and message_ids:
        raise ValueError(f"{query!r} became a supergroup, where message IDs start over. Nothing was "
                         "done; read the messages again and use the new IDs")

    # Always populate the cache operationally post-resolution. This is the
    # unified tail for all three paths (hit, miss, direct-ID): keeps the
    # cache in sync with server-side renames, records last_used_at, and
    # makes `cmd_alias_add` work uniformly on direct-ID input without any
    # special case.
    if touch:
        _CACHE.upsert_from_operation(_entity_to_cache_dict(entity), guessed=guessed)
    else:
        _CACHE.upsert_from_listing(_entity_to_cache_dict(entity))
    _CACHE.save_atomic()
    return entity


def resolve_cached_only(query):
    """
    Cache-only resolver for destructive commands (cache remove, alias remove).
    Returns the cache entry dict on hit; raises LookupError on miss.
    Never hits the network. This is a thin wrapper around Cache.resolve_cached_only
    that gives callers a module-level function to call without accessing _CACHE
    directly.
    """
    return _CACHE.resolve_cached_only(query)


def _describe_action(action):
    """What a button does: its `type`, plus everything readable that this type carries."""
    kind = type(action).__name__
    if kind == "InlineButtonTypeCallback":
        # data is bytes, encode as base64 for JSON safety
        data = {"type": "callback", "data": base64.b64encode(action.data).decode("ascii") if action.data else None}
        if action.requires_password:
            data["requires_password"] = True
        return data
    if kind == "InlineButtonTypeUrl":
        return {"type": "url", "url": action.url}
    if kind == "InlineButtonTypeSwitchInline":
        return {"type": "switch_inline", "query": action.query}
    if kind == "InlineButtonTypeUrlAuth":
        return {"type": "url_auth", "url": action.url}
    if kind == "InlineButtonTypeCopy":
        # The label is free text: it can show one address while another one gets copied.
        return {"type": "copy", "copy_text": action.copy_text}
    if kind == "ButtonTypeDefault":
        return {"type": "text"}
    # Never call an unknown kind "text": after Telethon renamed these classes, that made every
    # button look harmless. Show Telegram's own name and whatever the button holds instead.
    return {"type": kind, **{k: v for k, v in vars(action).items() if isinstance(v, (str, int))}}


# Kinds that Telethon can press. It ignores the others without an error.
_PRESSABLE = ("callback", "url", "switch_inline", "text", "InlineButtonTypeGame",
              "ButtonTypeRequestPhone", "ButtonTypeRequestGeoLocation")


def serialize_buttons(reply_markup):
    """
    Extract inline keyboard buttons from a message's reply_markup.
    Parses each button's type, text label, and type-specific data:
      - callback: has 'data' field (base64-encoded callback bytes)
      - url: has 'url' field
      - switch_inline: has 'query' field (inline query string)
      - copy: has 'copy_text' field (what lands in the clipboard)
      - text: plain keyboard button with no extra data
      - anything else: Telegram's type name with the fields it carries
    Returns a flat list of button dicts with row/col indices for click targeting.
    Returns None if no reply_markup or no rows present.
    """
    if not reply_markup or not hasattr(reply_markup, "rows"):
        return None

    buttons = []
    for row_idx, row in enumerate(reply_markup.rows):
        for col_idx, btn in enumerate(row.buttons):
            # --- Base button info: position and visible label ---
            btn_data = {
                "row": row_idx,
                "col": col_idx,
                "text": btn.text,
            }

            btn_data.update(_describe_action(btn.type))

            buttons.append(btn_data)

    return buttons if buttons else None


_RICH_CONTENT = ("title", "author", "text", "cover", "rows", "items", "blocks", "articles", "description")


def _render_rich(node, links, buttons):
    """
    Plain text of a node in Telegram's formatted messages (`rich_message`), adding the link targets
    and buttons inside it to the two lists. A kind without content of its own, or one that is newer
    than this code, shows as its type name: dropping it silently would hide part of the message.
    """
    def text(part):
        return _render_rich(part, links, buttons)

    kind = type(node).__name__
    if node is None or kind in ("TextEmpty", "PageBlockAnchor"):
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, (list, tuple)):
        return "\n".join(filter(None, map(text, node)))
    if kind == "TextConcat":
        return "".join(map(text, node.texts))
    if kind == "TextCustomEmoji":
        return node.alt
    if kind in ("TextMath", "PageBlockMath"):
        return node.source
    if kind == "TextDiff":
        return f"{text(node.text)} [was: {text(node.old_text)}]"
    if kind == "PageBlockDivider":
        return "---"
    if kind == "PageBlockChannel":
        return f"[Channel: {getattr(node.channel, 'title', None) or node.channel.id}]"
    if kind in ("TextButton", "PageButton"):
        label = text(node.text)
        buttons.append({"text": label, **_describe_action(node.type)})
        return f"[{label}]"
    if kind == "PageBlockButtonRow":
        return " ".join(map(text, node.buttons))
    if kind == "PageCaption":
        return "\n".join(filter(None, (text(node.text), text(node.credit))))
    if kind == "PageTableRow":
        return " | ".join(text(cell.text) for cell in node.cells)
    if kind == "PageBlockOrderedList":
        number = node.start if node.start is not None else len(node.items) if node.reversed else 1
        lines = []
        for item in node.items:
            number = number if item.value is None else item.value
            lines.append(f"{item.num or number}. {text(item)}")
            number += -1 if node.reversed else 1
        return "\n".join(lines)

    shown = "\n".join(filter(None, (text(getattr(node, name, None)) for name in _RICH_CONTENT)))
    if kind.startswith("PageList"):
        shown = (f"[{'x' if node.checked else ' '}] " if node.checkbox else "") + shown
        return shown if "Ordered" in kind else f"- {shown}"
    if not any(hasattr(node, name) for name in _RICH_CONTENT):
        shown = f"[{kind.removeprefix('PageBlock').removeprefix('Text')}]"  # e.g. [Photo]
    target = {"TextEmail": "mailto:{0.email}", "TextPhone": "tel:{0.phone}",
              "TextMentionName": "tg://user?id={0.user_id}"}.get(kind, "").format(node) or getattr(node, "url", None)
    if target:
        links.append({"text": shown, "url": target})
    # A caption belongs under the picture, or is the source line of a quote.
    return "\n".join(filter(None, (shown, text(getattr(node, "caption", None)))))


def serialize_message(msg):
    """
    Convert a Telethon Message object into a JSON-serializable dict.
    Extracts: id, date, sender_id, text, link targets, reply_to, media type,
    forward info, reactions, views, edit_date, and inline keyboard buttons.
    """
    from telethon.tl.types import MessageEntityMentionName, MessageEntityTextUrl, MessageEntityUrl

    # Targets the text itself does not show; a plain URL is already readable in it.
    links = [{"text": label, "url": getattr(e, "url", None) or f"tg://user?id={e.user_id}"}
             for e, label in msg.get_entities_text((MessageEntityTextUrl, MessageEntityMentionName))]
    text, text_buttons = msg.raw_text or "", []
    if msg.rich_message:
        rich = _render_rich(msg.rich_message.blocks, links, text_buttons)
        text = "\n".join(filter(None, (text, rich)))
    # The sender can attach a preview of a page that the message does not mention anywhere.
    preview = getattr(getattr(msg.media, "webpage", None), "url", None) if getattr(msg.media, "manual", None) else None
    mentioned = {link["url"] for link in links} | {url for _, url in msg.get_entities_text(MessageEntityUrl)}
    if preview and preview not in mentioned:
        links.append({"text": "[link preview]", "url": preview})
    data = {
        "id": msg.id,
        "date": msg.date.isoformat() if msg.date else None,
        "sender_id": msg.sender_id,
        "text": text,
        "links": links,
        "reply_to_msg_id": msg.reply_to.reply_to_msg_id if msg.reply_to else None,
    }

    # --- Media detection: report the type string if media is attached ---
    if msg.media:
        media_type = type(msg.media).__name__
        data["media_type"] = media_type
    else:
        data["media_type"] = None

    # --- Forward info: who originally sent the forwarded message ---
    if msg.forward:
        data["forward"] = {
            "from_id": getattr(msg.forward, "from_id", None),
            "from_name": getattr(msg.forward, "from_name", None),
            "date": msg.forward.date.isoformat() if msg.forward.date else None,
        }
        # from_id can be a PeerUser/PeerChannel object, extract the raw int
        fid = data["forward"]["from_id"]
        if fid and hasattr(fid, "user_id"):
            data["forward"]["from_id"] = fid.user_id
        elif fid and hasattr(fid, "channel_id"):
            data["forward"]["from_id"] = fid.channel_id
    else:
        data["forward"] = None

    # --- Reactions: list of (emoji, count) pairs if present ---
    if msg.reactions and msg.reactions.results:
        data["reactions"] = [
            {"emoji": str(r.reaction.emoticon) if hasattr(r.reaction, "emoticon") else str(r.reaction), "count": r.count}
            for r in msg.reactions.results
        ]
    else:
        data["reactions"] = []

    data["views"] = msg.views
    data["edit_date"] = msg.edit_date.isoformat() if msg.edit_date else None

    # --- Inline keyboard buttons: extract from reply_markup if present ---
    data["buttons"] = serialize_buttons(msg.reply_markup)
    # Not in `buttons`: these have no row and column that `click` could use.
    if text_buttons:
        data["text_buttons"] = text_buttons
    if msg.rich_message and msg.rich_message.part:
        data["text_incomplete"] = True

    return data


def serialize_dialog(dialog):
    """
    Convert a Telethon Dialog object into a JSON-serializable dict.
    Includes: entity id, name, type (User/Chat/Channel), unread count,
    last message date, and pinned status.
    """
    entity = dialog.entity
    entity_type = type(entity).__name__  # User, Chat, Channel, etc.

    return {
        "id": dialog.id,
        "name": dialog.name,
        "type": entity_type,
        "unread_count": dialog.unread_count,
        "last_message_date": dialog.date.isoformat() if dialog.date else None,
        "pinned": dialog.pinned,
    }


def serialize_entity(entity):
    """
    Convert a Telethon entity (User, Chat, Channel) into a JSON-serializable dict.
    Handles User fields (first_name, last_name, username, phone, bot, verified)
    and Chat/Channel fields (title, username, megagroup, participants_count).
    """
    data = {
        "id": entity.id,
        "type": type(entity).__name__,
    }
    # --- User-specific fields ---
    if hasattr(entity, "first_name"):
        data["first_name"] = entity.first_name
        data["last_name"] = entity.last_name
        data["username"] = entity.username
        data["phone"] = entity.phone
        data["bot"] = getattr(entity, "bot", False)
        data["verified"] = getattr(entity, "verified", False)
    # --- Chat/Channel-specific fields ---
    if hasattr(entity, "title"):
        # `id` is Telegram's bare number; commands need the signed form.
        data["chat_id"] = int(_entity_to_cache_dict(entity)["id"])
        data["migrated_to"] = _migrated_to(entity)
        data["title"] = entity.title
        data["username"] = getattr(entity, "username", None)
        data["megagroup"] = getattr(entity, "megagroup", False)
        data["participants_count"] = getattr(entity, "participants_count", None)
    return data


def serialize_participant(p):
    """
    Convert a Telethon participant (ChatParticipant or ChannelParticipant)
    into a JSON-serializable dict. Extracts user id, name, username, and role
    (admin/creator/banned/member).
    """
    data = {
        "id": p.id,
        "first_name": getattr(p, "first_name", None),
        "last_name": getattr(p, "last_name", None),
        "username": getattr(p, "username", None),
        "bot": getattr(p, "bot", False),
    }
    # --- Determine participant role from the Telethon type name ---
    ptype = type(p.participant).__name__ if hasattr(p, "participant") else ""
    if "Admin" in ptype:
        data["role"] = "admin"
    elif "Creator" in ptype:
        data["role"] = "creator"
    elif "Banned" in ptype:
        data["role"] = "banned"
    else:
        data["role"] = "member"
    return data


# ============================================================
# Subcommand handlers — each is an async function that receives
# the parsed args, creates a client, does the work, and prints
# JSON output.
# ============================================================


async def cmd_login(args):
    """
    One-time interactive setup, run by the human in a real terminal:
    prompts for api_id/api_hash (if not configured), then Telethon prompts
    for the phone number, the login code Telegram sends, and the 2FA
    password if one is set. Writes credentials.json and the session file
    with 0600 permissions.
    Output: JSON object with the logged-in account.
    """
    if not sys.stdin.isatty():
        raise NotLoggedInError(
            "login is interactive and must be run by the user in a terminal "
            "(it asks for the phone number, login code, and 2FA password)"
        )
    if _creds_from_env() is None and not CREDS_PATH.exists():
        print("Create an app at https://my.telegram.org/apps to get these.", file=sys.stderr)
        api_id = input("api_id: ").strip()
        api_hash = getpass.getpass("api_hash: ").strip()
        if not api_id.isdigit() or not api_hash:
            raise ValueError("api_id must be an integer and api_hash must be non-empty")
        _write_creds(int(api_id), api_hash)
    client = make_client()
    try:
        # start() is Telethon's interactive login (phone, code, 2FA password).
        await client.start()
        _restrict_permissions()
        me = await client.get_me()
        _emit_json({"ok": True, "account": serialize_entity(me), "session": str(SESSION_FILE)})
    finally:
        await client.disconnect()


async def cmd_dialogs(args):
    """
    List recent dialogs (chats, channels, groups, DMs).
    --limit controls how many to fetch (default 20).
    Output: JSON array of dialog objects. A group that became a supergroup is
    listed once, under its new ID, with the old one in `migrated_from`.
    Side effect: upserts each returned dialog into the persistent cache
    (listing-style — does not bump last_used_at).
    """
    async with open_client() as client:
        dialogs = await client.get_dialogs(limit=args.limit)
        converted = [d.entity for d in dialogs if _migrated_to(d.entity)]
        dialogs = [d for d in dialogs if not _migrated_to(d.entity)]
        result = [serialize_dialog(d) for d in dialogs]
        # --- Populate cache from the listing. Each dialog's underlying entity
        # is upserted as a listing entry (first_seen_at set, last_used_at None). ---
        for d in dialogs:
            _CACHE.upsert_from_listing(_entity_to_cache_dict(d.entity))
        for chat in converted:
            _remember_migration(chat)
        _CACHE.save_atomic()
        for item in result:
            old_id = _CACHE.entries.get(str(item["id"]), {}).get("migrated_from")
            if old_id:
                item["migrated_from"] = int(old_id)
        _emit_json(result)


async def cmd_topics(args):
    """
    List forum topics in a group/channel that has topics enabled.
    Scans recent messages for MessageActionTopicCreate service messages
    to discover topic IDs and titles (Telethon 1.x lacks GetForumTopicsRequest).
    --limit controls how many messages to scan (default 1000, higher = more topics found).
    Output: JSON array of {topic_id, title} objects.
    """
    from telethon.tl.types import MessageActionTopicCreate

    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat)
        topics = []
        seen = set()
        # --- Scan messages for topic-creation service messages ---
        async for msg in client.iter_messages(entity, limit=args.limit):
            if msg.action and isinstance(msg.action, MessageActionTopicCreate):
                if msg.id not in seen:
                    seen.add(msg.id)
                    topics.append({"topic_id": msg.id, "title": msg.action.title})
            # --- Also collect topic IDs from reply_to fields of regular messages ---
            elif msg.reply_to and hasattr(msg.reply_to, "forum_topic") and msg.reply_to.forum_topic:
                tid = msg.reply_to.reply_to_top_id or msg.reply_to.reply_to_msg_id
                if tid and tid not in seen:
                    seen.add(tid)
                    # Try to fetch the topic-creation message to get the title
                    try:
                        topic_msg = await client.get_messages(entity, ids=tid)
                        if topic_msg and topic_msg.action and hasattr(topic_msg.action, "title"):
                            topics.append({"topic_id": tid, "title": topic_msg.action.title})
                        else:
                            topics.append({"topic_id": tid, "title": None})
                    except Exception:
                        topics.append({"topic_id": tid, "title": None})
        # Sort by topic_id ascending for stable output
        topics.sort(key=lambda t: t["topic_id"])
        _emit_json(topics)


async def cmd_messages(args):
    """
    Fetch recent messages from a chat/channel/group.
    <chat> can be a username, phone, numeric ID, or invite link.
    --limit controls count (default 20).
    --search filters messages by text content.
    --min-id / --max-id constrain the message ID range.
    --topic restricts to a specific forum topic by its ID.
    Output: JSON array of message objects (newest first).
    """
    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat)
        kwargs = {"entity": entity, "limit": args.limit}
        if args.search:
            kwargs["search"] = args.search
        if args.min_id:
            kwargs["min_id"] = args.min_id
        if args.max_id:
            kwargs["max_id"] = args.max_id
        if args.topic:
            # reply_to filters messages within a specific forum topic thread
            kwargs["reply_to"] = args.topic
        messages = await client.get_messages(**kwargs)
        result = [serialize_message(m) for m in messages]
        _emit_json(result)


def _parse_at(text):
    """--at as an aware datetime (local time unless it has an offset), or None."""
    from datetime import datetime, timedelta, timezone

    if text is None:
        return None
    try:
        at = datetime.fromisoformat(text).astimezone()
    except ValueError:
        raise ValueError(f"--at needs a time like 2026-12-31T09:00, got {text!r}") from None
    # Telegram sends a message scheduled for right now immediately.
    if at < datetime.now(timezone.utc) + timedelta(minutes=1):
        raise ValueError(f"--at {at.isoformat()} is not at least a minute ahead; nothing was sent")
    return at


# The only intervals Telegram accepts, in seconds.
_REPEAT = {name: days * 86400 for name, days in (
    ("daily", 1), ("weekly", 7), ("biweekly", 14), ("monthly", 30), ("quarterly", 91), ("half-yearly", 182),
    ("yearly", 365))}


def _parse_repeat(args):
    """--repeat in seconds, or None."""
    if args.repeat and not args.at:
        raise ValueError("--repeat needs --at for the first time to send; nothing was sent")
    return _REPEAT.get(args.repeat)


def _serialize_scheduled(msg):
    """Scheduled messages have their own numbering. Calling theirs `scheduled_id`
    keeps it out of `delete` or `edit`, where it would name an unrelated message."""
    data = serialize_message(msg)
    period = msg.schedule_repeat_period
    repeats = next((name for name, s in _REPEAT.items() if s == period), f"every {period} seconds") if period else None
    return {"scheduled_id": data.pop("id"), "sends_at": data.pop("date"), "repeats": repeats, **data}


def _emit_sent(msg, at):
    _emit_json(_serialize_scheduled(msg) if at else serialize_message(msg))


async def cmd_send(args):
    """
    Send a new text message to a chat.
    --topic sends to a specific forum topic by its ID; --at schedules it, --repeat sends it again and again.
    Output: JSON object of the sent message.
    """
    at, repeat = _parse_at(args.at), _parse_repeat(args)
    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat, strict=True)
        kwargs = {"entity": entity, "message": args.text, "parse_mode": None}
        if args.topic:
            # reply_to=topic_id sends the message into that forum topic thread
            kwargs["reply_to"] = args.topic
        if at:
            kwargs["schedule"], kwargs["schedule_repeat_period"] = at, repeat
        msg = await client.send_message(**kwargs)
        _emit_sent(msg, at)


async def cmd_reply(args):
    """
    Reply to a specific message by its ID.
    --message-id is the target message, --text is the reply body.
    Output: JSON object of the sent reply message.
    """
    at, repeat = _parse_at(args.at), _parse_repeat(args)
    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat, strict=True, message_ids=True)
        msg = await client.send_message(entity, args.text, reply_to=args.message_id, parse_mode=None,
                                        schedule=at, schedule_repeat_period=repeat)
        _emit_sent(msg, at)


async def cmd_forward(args):
    """
    Forward a message from one chat to another.
    --message-id is the message to forward in <from_chat>.
    <to_chat> is the destination.
    Output: JSON object of the forwarded message.
    """
    at, repeat = _parse_at(args.at), _parse_repeat(args)
    async with open_client() as client:
        # Strict as well: a wrong source would hand someone else's message to <to_chat>.
        from_entity = await resolve_chat_with_cache(client, args.from_chat, strict=True, message_ids=True)
        to_entity = await resolve_chat_with_cache(client, args.to_chat, strict=True)
        result = await client.forward_messages(to_entity, args.message_id, from_entity, schedule=at,
                                               schedule_repeat_period=repeat)
        # forward_messages returns a list when given a single ID; unwrap it
        if isinstance(result, list):
            result = result[0]
        _emit_sent(result, at)


async def cmd_edit(args):
    """
    Edit an existing message sent by the authenticated user.
    --message-id targets the message, --text is the new content.
    Output: JSON object of the edited message.
    """
    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat, strict=True, message_ids=True)
        msg = await client.edit_message(entity, args.message_id, args.text, parse_mode=None)
        _emit_json(serialize_message(msg))


async def cmd_delete(args):
    """
    Delete one or more messages by ID from a chat.
    --message-ids is a comma-separated list of IDs.
    Output: JSON object with list of deleted IDs and success status.
    """
    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat, strict=True, message_ids=True)
        ids = [int(x.strip()) for x in args.message_ids.split(",")]
        result = await client.delete_messages(entity, ids)
        _emit_json({"deleted_ids": ids, "affected_messages": getattr(result, "pts_count", len(ids))})


async def cmd_react(args):
    """
    Send a reaction emoji to a specific message.
    --message-id targets the message, --emoji is the reaction (e.g. "👍").
    Output: confirmation JSON with chat, message_id, and emoji.
    """
    from telethon.tl.functions.messages import SendReactionRequest
    from telethon.tl.types import ReactionEmoji

    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat, strict=True, message_ids=True)
        await client(SendReactionRequest(
            peer=entity,
            msg_id=args.message_id,
            reaction=[ReactionEmoji(emoticon=args.emoji)]
        ))
        _emit_json({"ok": True, "chat": str(args.chat), "message_id": args.message_id, "emoji": args.emoji})


async def cmd_info(args):
    """
    Get detailed info about a Telegram entity (user, chat, or channel).
    <entity> can be a username, phone number, or numeric ID.
    Output: JSON object with entity details. For a user, `risky_unofficial_app` is Telegram's own
    warning that they use an unofficial app and messages to them may be less secure.
    Side effect: upserts the entity into the cache as an operational use.
    """
    from telethon.errors import RPCError
    from telethon.tl.functions.users import GetFullUserRequest

    async with open_client() as client:
        # resolve_chat_with_cache already upserts on miss. If it's a cache
        # hit, we still want last_used_at bumped (which the wrapper does).
        entity = await resolve_chat_with_cache(client, args.entity)
        data = serialize_entity(entity)
        if type(entity).__name__ == "User":
            try:
                full = await client(GetFullUserRequest(entity))
                data["risky_unofficial_app"] = bool(full.full_user.unofficial_security_risk)
            except RPCError as exc:  # the rest is still worth showing
                data["risky_unofficial_app"] = f"unknown: {exc}"
        _emit_json(data)


async def cmd_participants(args):
    """
    List participants of a group or channel.
    --limit caps the number returned (default 50).
    --search filters by name/username.
    Output: JSON array of participant objects.
    """
    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat, history=False)
        kwargs = {"entity": entity, "limit": args.limit}
        if args.search:
            kwargs["search"] = args.search
        participants = await client.get_participants(**kwargs)
        result = [serialize_participant(p) for p in participants]
        # Upsert each participant as a listing entry (they are users whose IDs
        # we may reference later). The parent chat was already upserted
        # operationally by resolve_chat_with_cache.
        for p in participants:
            _CACHE.upsert_from_listing({
                "id": str(p.id),
                "name": f"{getattr(p, 'first_name', '') or ''} {getattr(p, 'last_name', '') or ''}".strip()
                        or getattr(p, "username", None) or str(p.id),
                "type": "user",
            })
        _CACHE.save_atomic()
        _emit_json(result)


async def cmd_download(args):
    """
    Download media from a specific message.
    --message-id targets the message with media attached.
    --out sets the output directory (default: DOWNLOAD_DIR).
    Output: JSON object with the downloaded file path.
    """
    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat, message_ids=True)
        # Fetch the specific message by ID
        msgs = await client.get_messages(entity, ids=args.message_id)
        msg = msgs if not isinstance(msgs, list) else msgs[0] if msgs else None
        if not msg:
            print(json.dumps({"error": f"Message {args.message_id} not found"}), file=sys.stderr)
            sys.exit(1)
        if not msg.media:
            print(json.dumps({"error": f"Message {args.message_id} has no media"}), file=sys.stderr)
            sys.exit(1)
        # Ensure output directory exists
        out_dir = Path(args.out) if args.out else DOWNLOAD_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        # Download the media file to the output directory
        path = await client.download_media(msg, file=str(out_dir))
        _emit_json({"ok": True, "path": str(path)})


def _refuse_secret_upload(file_path):
    """
    Refuse to upload this tool's own secrets: anything inside HOME_DIR
    (session, credentials, cache) or a hard link to one of those files.

    Message text read by the agent is attacker-controlled, and a single
    injected `upload @attacker --file <session>` would hand over the account.
    resolve() follows symlinks; the inode comparison catches hard links.
    A prior copy of the file defeats this check — it narrows the one-step
    path, the harness's command approval is the real control.
    """
    target = file_path.resolve()
    home = HOME_DIR.resolve()
    if target == home or home in target.parents:
        raise PermissionError(
            f"refusing to upload {target}: it is inside the telegram-explorer "
            f"state directory {home} (session/credentials/cache)"
        )
    st = target.stat()
    for protected in (SESSION_FILE, CREDS_PATH, CACHE_PATH):
        try:
            ps = protected.stat()
        except FileNotFoundError:
            continue
        if (ps.st_dev, ps.st_ino) == (st.st_dev, st.st_ino):
            raise PermissionError(f"refusing to upload {target}: it is a link to {protected}")


async def cmd_upload(args):
    """
    Upload and send a file (photo, video, document) to a chat.
    --file is the local path to the file.
    --caption is optional text sent alongside the file.
    Output: JSON object of the sent message with media.
    """
    # Validate before connecting so a refused upload never touches the network.
    at = _parse_at(args.at)
    file_path = Path(args.file)
    if not file_path.exists():
        print(json.dumps({"error": f"File not found: {args.file}"}), file=sys.stderr)
        sys.exit(1)
    _refuse_secret_upload(file_path)
    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat, strict=True)
        # Detect video files. For Telegram to render the upload as an inline playable
        # video (rather than a download-only document) we need:
        #   1. force_document=False
        #   2. supports_streaming=True
        #   3. an explicit DocumentAttributeVideo with duration + dimensions
        # ffprobe gives us the duration / dimensions reliably.
        video_exts = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
        is_video = file_path.suffix.lower() in video_exts
        # voice_note=True sends the file as a playable voice message in Telegram
        send_kwargs = {"caption": args.caption or "", "voice_note": getattr(args, "voice_note", False),
                       "schedule": at}
        if is_video:
            try:
                import subprocess
                from telethon.tl.types import DocumentAttributeVideo

                probe = subprocess.run(
                    [
                        "ffprobe", "-v", "error",
                        "-select_streams", "v:0",
                        "-show_entries", "stream=width,height,duration",
                        "-of", "default=noprint_wrappers=1:nokey=1",
                        str(file_path),
                    ],
                    capture_output=True, text=True, check=True,
                )
                w_s, h_s, dur_s = probe.stdout.strip().split("\n")
                attrs = [DocumentAttributeVideo(
                    duration=int(float(dur_s)),
                    w=int(w_s), h=int(h_s),
                    supports_streaming=True,
                    round_message=False,
                )]
                send_kwargs["attributes"] = attrs
                send_kwargs["supports_streaming"] = True
                send_kwargs["force_document"] = False
            except Exception as e:
                # ffprobe missing or failed — fall back to plain send (will likely
                # render as document but the upload still goes through).
                print(json.dumps({"warning": f"video probe failed: {e}; sending as document"}), file=sys.stderr)
        msg = await client.send_file(entity, str(file_path), **send_kwargs)
        _emit_sent(msg, at)


async def cmd_pinned(args):
    """
    Fetch pinned messages from a chat/channel.
    --limit caps the number returned (default 10).
    Output: JSON array of pinned message objects.
    """
    from telethon.tl.types import InputMessagesFilterPinned

    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat)
        # search with pinned filter returns only pinned messages
        messages = await client.get_messages(entity, limit=args.limit, filter=InputMessagesFilterPinned)
        result = [serialize_message(m) for m in messages]
        _emit_json(result)


async def cmd_buttons(args):
    """
    Inspect inline keyboard buttons on a specific message.
    Fetches a single message by ID and returns its button layout as JSON.
    Each button includes row/col indices (for use with the 'click' command),
    the visible text label, button type, and type-specific data (callback data, URL, etc.).
    Output: JSON object with message_id and buttons array, or error if no buttons found.
    """
    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat, message_ids=True)
        # --- Fetch the single message by its ID ---
        msg = await client.get_messages(entity, ids=args.message_id)
        if not msg:
            print(json.dumps({"error": f"Message {args.message_id} not found"}), file=sys.stderr)
            sys.exit(1)

        buttons = serialize_buttons(msg.reply_markup)
        if not buttons:
            print(json.dumps({"error": f"Message {args.message_id} has no inline buttons"}), file=sys.stderr)
            sys.exit(1)

        _emit_json({
            "message_id": msg.id,
            "chat": str(args.chat),
            "buttons": buttons
        })


async def cmd_click(args):
    """
    Click an inline keyboard button on a bot message.
    Targets a button by its row and column index (0-based, as shown by 'buttons' command).
    Uses the click() of Telethon's button, which handles the underlying
    GetBotCallbackAnswerRequest automatically.
    Output: JSON object with the bot's callback response (message and/or alert text).
    """
    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat, strict=True, message_ids=True)
        # --- Fetch the target message ---
        msg = await client.get_messages(entity, ids=args.message_id)
        if not msg:
            print(json.dumps({"error": f"Message {args.message_id} not found"}), file=sys.stderr)
            sys.exit(1)

        if not msg.reply_markup or not hasattr(msg.reply_markup, "rows"):
            print(json.dumps({"error": f"Message {args.message_id} has no clickable buttons"}), file=sys.stderr)
            sys.exit(1)

        # --- Validate row/col bounds before clicking ---
        rows = msg.reply_markup.rows
        if args.row >= len(rows):
            print(json.dumps({"error": f"Row {args.row} out of range (message has {len(rows)} rows)"}), file=sys.stderr)
            sys.exit(1)
        if args.col >= len(rows[args.row].buttons):
            print(json.dumps({"error": f"Col {args.col} out of range (row {args.row} has {len(rows[args.row].buttons)} buttons)"}), file=sys.stderr)
            sys.exit(1)

        kind = _describe_action(rows[args.row].buttons[args.col].type)["type"]
        if kind not in _PRESSABLE:
            raise ValueError(f"a {kind!r} button can't be pressed from here, so nothing was done; "
                             "`buttons` shows what it holds")

        # --- Click the button; Telethon sends the callback query to the bot ---
        # Not msg.click(row, col): when the message also holds a poll, that votes for answer `row`.
        pressable = await msg.get_buttons()
        if not pressable:
            raise RuntimeError("Telethon could not prepare the buttons of this message; nothing was done")
        result = await pressable[args.row][args.col].click()

        # --- Build response from the callback answer ---
        response = {
            "ok": True,
            "chat": str(args.chat),
            "message_id": args.message_id,
            "button_text": rows[args.row].buttons[args.col].text,
            "row": args.row,
            "col": args.col,
        }

        # result can be a MessagesBotCallbackAnswer or an updated Message
        if result is None:
            response["callback_response"] = None
        elif hasattr(result, "message") and hasattr(result, "alert"):
            # BotCallbackAnswer: contains optional message/alert from the bot
            response["callback_response"] = {
                "message": result.message,
                "alert": result.alert,
                "url": getattr(result, "url", None),
            }
        else:
            # Updated message returned (e.g., URL button opened, or message edited)
            response["callback_response"] = serialize_message(result) if hasattr(result, "id") else str(result)

        _emit_json(response)


async def cmd_search_global(args):
    """
    Search messages globally across all chats.
    --query is the search term, --limit caps results (default 20).
    Output: JSON array of message objects with an added 'chat_id' field.
    """
    async with open_client() as client:
        results = []
        async for msg in client.iter_messages(None, search=args.query, limit=args.limit):
            data = serialize_message(msg)
            data["chat_id"] = msg.chat_id
            results.append(data)
        _emit_json(results)


# ------------------------------------------------------------
# Administrators, membership and folders
# ------------------------------------------------------------

_ADMIN_RIGHT_ALIASES = {
    "post": "post_messages", "edit": "edit_messages", "delete": "delete_messages",
    "ban": "ban_users", "invite": "invite_users", "pin": "pin_messages",
    "info": "change_info", "topics": "manage_topics", "calls": "manage_call",
}


def _flags_on(rights):
    """Names of the flags that are set on a ChatAdminRights/ChatBannedRights."""
    return sorted(k for k, v in vars(rights).items() if v is True) if rights else []


_RESTRICTION_ALIASES = {
    "messages": "send_messages", "media": "send_media", "links": "embed_links", "polls": "send_polls",
    "info": "change_info", "invite": "invite_users", "pin": "pin_messages", "topics": "manage_topics",
}


def _parse_flags(spec, flags_class, aliases):
    """Turn "post,edit" into sorted full flag names of a Telethon class, refusing unknown ones."""
    import inspect

    known = [n for n in inspect.signature(flags_class).parameters if n != "until_date"]
    names = {aliases.get(n, n) for n in
             (part.strip().lower().replace("-", "_") for part in spec.split(",")) if n}
    unknown = sorted(names - set(known))
    if unknown:
        raise ValueError(f"unknown rights: {', '.join(unknown)}. Known: {', '.join(known)}; "
                         f"short forms: {', '.join(aliases)}")
    return sorted(names)


def _parse_admin_rights(spec, allow_add_admins):
    """
    Rights for `promote`. add_admins lets its holder create more administrators, so naming it is not
    enough: it also needs --allow-add-admins.
    """
    from telethon.tl.types import ChatAdminRights

    names = _parse_flags(spec, ChatAdminRights, _ADMIN_RIGHT_ALIASES)
    if not names:
        raise ValueError("--rights is empty; use `demote` to take all rights away")
    if "add_admins" in names and not allow_add_admins:
        raise ValueError("add_admins lets this account appoint further administrators; "
                         "add --allow-add-admins if that is really wanted")
    return names


def _is_basic_group(chat):
    """True for a basic group (Chat), False for a channel/supergroup."""
    kind = type(chat).__name__
    if kind not in ("Chat", "Channel"):
        raise ValueError(f"expected a group or channel, got a {kind}")
    return kind == "Chat"


def _describe_user(user):
    full = f"{getattr(user, 'first_name', None) or ''} {getattr(user, 'last_name', None) or ''}".strip()
    return {
        "id": user.id,
        "name": full or None,
        "username": getattr(user, "username", None),
        "is_bot": bool(getattr(user, "bot", False)),
        "is_self": bool(getattr(user, "is_self", False)),
    }


def _describe_chat(chat):
    info = _entity_to_cache_dict(chat)
    return {"id": int(info["id"]), "name": info["name"]}


def _describe_membership(participant):
    """
    One shape for every participant type. `rights` is None for administrators
    of basic groups, where Telegram has a single fixed set and lists nothing.
    """
    if participant is None:
        return {"in_chat": False, "role": None}
    kind = type(participant).__name__
    if kind.endswith("Creator"):
        role = "owner"
    elif kind.endswith("Admin"):
        role = "admin"
    elif kind.endswith("Left"):
        return {"in_chat": False, "role": None}
    elif kind.endswith("Banned"):
        denied = _flags_on(participant.banned_rights)
        until = participant.banned_rights.until_date
        return {
            "in_chat": not participant.left,
            "role": "banned" if "view_messages" in denied else "restricted",
            "denied": denied,
            "until": until.isoformat() if until else None,
        }
    else:
        return {"in_chat": True, "role": "member"}

    data = {"in_chat": True, "role": role,
            "rights": _flags_on(participant.admin_rights) if hasattr(participant, "admin_rights") else None,
            "title": getattr(participant, "rank", None)}
    if kind == "ChannelParticipantAdmin":
        data["promoted_by"] = participant.promoted_by
        data["can_be_edited"] = bool(participant.can_edit)
    return data


async def _basic_group_members(client, chat):
    """(participants, users by id) of a basic group."""
    from telethon.tl.functions.messages import GetFullChatRequest

    full = await client(GetFullChatRequest(chat.id))
    listed = getattr(full.full_chat.participants, "participants", None)
    if listed is None:  # ChatParticipantsForbidden
        raise PermissionError("Telegram does not show you the members of this group")
    return listed, {u.id: u for u in full.users}


async def _get_membership(client, chat, user):
    """The user's participant object in `chat`, or None when they are not in it."""
    from telethon.errors import UserNotParticipantError
    from telethon.tl.functions.channels import GetParticipantRequest

    if _is_basic_group(chat):
        listed, _ = await _basic_group_members(client, chat)
        return next((p for p in listed if p.user_id == user.id), None)
    try:
        return (await client(GetParticipantRequest(chat, user))).participant
    except UserNotParticipantError:
        return None


async def _resolve_chat_and_user(client, args, strict_chat):
    """Resolve <chat> <user>. The user is always strict: rights questions and
    changes about a look-alike are worse than an error."""
    chat = await resolve_chat_with_cache(client, args.chat, strict=strict_chat, history=False)
    _is_basic_group(chat)
    user = await resolve_chat_with_cache(client, args.user, strict=True, touch=False)
    if type(user).__name__ != "User":
        raise ValueError(f"{args.user!r} is a {type(user).__name__}, not a user or bot")
    return chat, user


async def _change_admin(client, request, before):
    """Run an admin change; add the likely reason when Telegram refuses the permission
    for an administrator it marks as not editable. Other errors pass unchanged."""
    from telethon.errors import ChatAdminRequiredError, UserAdminInvalidError

    try:
        await client(request)
    except (ChatAdminRequiredError, UserAdminInvalidError) as exc:
        if before.get("can_be_edited") is False:
            raise PermissionError(
                f"{exc} Telegram marks this administrator as not editable by you "
                f"(promoted by {before['promoted_by']}); probably only the owner or whoever "
                "promoted them can change their rights."
            ) from exc
        raise


# Seconds to wait before each read-back; Telegram shows the old state for a moment.
_READ_BACK_DELAYS = (0, 0.5, 1, 1.5, 2, 3)


async def _read_back(client, chat, user, settled):
    """
    Membership after a change, read again until `settled(state)`. A state that
    never settles comes back marked `unconfirmed`. The change already happened,
    so a failure to read it must not look like a failure to make it.
    """
    state = {}
    for delay in _READ_BACK_DELAYS:
        await asyncio.sleep(delay)
        try:
            state = _describe_membership(await _get_membership(client, chat, user))
        except Exception as exc:
            state = {"error": f"the change was made, but reading it back failed: {type(exc).__name__}: {exc}"}
            continue
        if settled(state):
            return state
    if "error" not in state:
        state["unconfirmed"] = "Telegram does not show the requested state yet; check again with `rights`"
    return state


async def cmd_create(args):
    """
    Create a channel, supergroup or basic group owned by the account.
    Output: {ok, type, chat: {id, name}}.
    """
    from telethon.tl.functions.channels import CreateChannelRequest
    from telethon.tl.functions.messages import CreateChatRequest

    if args.about and args.type == "group":
        raise ValueError("basic groups are created without a description; use --type supergroup")
    async with open_client() as client:
        if args.type == "group":
            updates = (await client(CreateChatRequest(users=[], title=args.title))).updates
        else:
            updates = await client(CreateChannelRequest(
                title=args.title, about=args.about or "",
                broadcast=args.type == "channel" or None, megagroup=args.type == "supergroup" or None))
        chat = updates.chats[0]
        _CACHE.upsert_from_operation(_entity_to_cache_dict(chat))
        _CACHE.save_atomic()
        _emit_json({"ok": True, "type": args.type, "chat": _describe_chat(chat)})


async def cmd_admins(args):
    """
    List the administrators of a group or channel with their rights.
    Output: {chat, admins: [{id, name, username, is_bot, is_self, role, rights, ...}]}.
    """
    from telethon.tl.types import ChannelParticipantsAdmins

    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, history=False)
        if _is_basic_group(chat):
            listed, users = await _basic_group_members(client, chat)
            pairs = [(users[p.user_id], p) for p in listed if p.user_id in users]
        else:
            pairs = [(u, u.participant) async for u in
                     client.iter_participants(chat, filter=ChannelParticipantsAdmins)]
        admins = [{**_describe_user(u), **_describe_membership(p)} for u, p in pairs]
        admins = [a for a in admins if a["role"] in ("owner", "admin")]
        admins.sort(key=lambda a: a["role"] != "owner")
        _emit_json({"chat": _describe_chat(chat), "admins": admins})


async def cmd_rights(args):
    """
    Show what one user or bot may do in a group or channel.
    For ordinary members `denied` joins the chat's default restrictions with
    their personal ones. Output: {chat, user, in_chat, role, rights | denied}.
    """
    async with open_client() as client:
        chat, user = await _resolve_chat_and_user(client, args, strict_chat=False)
        info = _describe_membership(await _get_membership(client, chat, user))
        if info["role"] in ("member", "restricted"):
            default = _flags_on(getattr(chat, "default_banned_rights", None))
            info["denied"] = sorted({*info.get("denied", []), *default})
        _emit_json({"chat": _describe_chat(chat), "user": _describe_user(user), **info})


async def cmd_promote(args):
    """
    Make a user or bot administrator with exactly the named rights; rights not
    named are taken away. Prints the rights before, and as Telegram reports them
    afterwards, because it adds and drops some by itself.
    """
    from telethon.tl.functions.channels import EditAdminRequest
    from telethon.tl.functions.messages import EditChatAdminRequest
    from telethon.tl.types import ChatAdminRights

    if bool(args.rights) == args.basic_admin:
        raise ValueError("give either --rights, or --basic-admin for a basic group")
    names = _parse_admin_rights(args.rights, args.allow_add_admins) if args.rights else None

    async with open_client() as client:
        chat, user = await _resolve_chat_and_user(client, args, strict_chat=True)
        basic = _is_basic_group(chat)
        if basic and names:
            raise ValueError("this is a basic group: it has no individual rights, administrators "
                             "get a fixed set. Use --basic-admin to give that set")
        if not basic and not names:
            raise ValueError("--basic-admin is only for basic groups; name the rights with --rights")
        if args.title is not None and (basic or getattr(chat, "broadcast", False)):
            raise ValueError("only supergroups have administrator titles")
        before = _describe_membership(await _get_membership(client, chat, user))
        if before["role"] == "owner":
            raise ValueError("this account owns the chat; its rights cannot be edited")
        title = args.title if args.title is not None else before.get("title") or ""
        if basic:
            if not before["in_chat"]:
                raise ValueError("this account is not in the group; `add` it first")
            await _change_admin(client, EditChatAdminRequest(chat.id, user, True), before)
        else:
            # The request replaces the title too, so the current one is sent along.
            await _change_admin(client, EditAdminRequest(
                chat, user, ChatAdminRights(**{n: True for n in names}), title), before)

        # Rights that must be gone. Telegram gives these two by itself, so they prove nothing.
        dropped = set(before.get("rights") or []) - set(names or []) - {"ban_users", "other"}

        def settled(state):
            if state["role"] != "admin" or basic:
                return state["role"] == "admin"
            rights = set(state["rights"])
            return rights.issuperset(names) and not rights & dropped and (state["title"] or "") == title

        after = await _read_back(client, chat, user, settled)
        result = {"ok": "error" not in after and "unconfirmed" not in after, "chat": _describe_chat(chat),
                  "user": _describe_user(user), "before": before, "after": after}
        if names and after.get("rights") is not None:
            result["not_granted"] = sorted(set(names) - set(after["rights"]))
            result["added_by_telegram"] = sorted(set(after["rights"]) - set(names))
        _emit_json(result)


async def cmd_demote(args):
    """
    Take all administrator rights away. The account stays in the chat, except for
    bots in channels: they can only be there as administrators, so they leave.
    Output: {ok, changed, chat, user, before, after}.
    """
    from telethon.tl.functions.channels import EditAdminRequest
    from telethon.tl.functions.messages import EditChatAdminRequest
    from telethon.tl.types import ChatAdminRights

    async with open_client() as client:
        chat, user = await _resolve_chat_and_user(client, args, strict_chat=True)
        before = _describe_membership(await _get_membership(client, chat, user))
        if before["role"] == "owner":
            raise ValueError("this account owns the chat; its rights cannot be edited")
        if before["role"] != "admin":
            # "Nothing to do" must not rest on an answer from before a recent `promote`.
            await asyncio.sleep(_READ_BACK_DELAYS[-1])
            before = _describe_membership(await _get_membership(client, chat, user))
        result = {"ok": True, "changed": False, "chat": _describe_chat(chat),
                  "user": _describe_user(user), "before": before, "after": before}
        if before["role"] == "admin":
            request = (EditChatAdminRequest(chat.id, user, False) if _is_basic_group(chat)
                       else EditAdminRequest(chat, user, ChatAdminRights(), ""))
            await _change_admin(client, request, before)
            after = await _read_back(client, chat, user, lambda state: state["role"] != "admin")
            result.update(after=after, changed=True,
                          ok="error" not in after and "unconfirmed" not in after)
        _emit_json(result)


async def cmd_add(args):
    """
    Add a user or bot to a group or channel.
    Telegram reports people it did not add (privacy settings) inside a successful
    answer, so `ok` comes from that list and not from the call returning.
    """
    from telethon.errors import UserBotError
    from telethon.tl.functions.channels import InviteToChannelRequest
    from telethon.tl.functions.messages import AddChatUserRequest

    async with open_client() as client:
        chat, user = await _resolve_chat_and_user(client, args, strict_chat=True)
        basic = _is_basic_group(chat)
        if args.history and not basic:
            raise ValueError("--history is only for basic groups; elsewhere the group's own setting decides")
        before = _describe_membership(await _get_membership(client, chat, user))
        result = {"ok": True, "changed": False, "chat": _describe_chat(chat),
                  "user": _describe_user(user), "after": before}
        if not before["in_chat"]:
            try:
                # fwd_limit: how many earlier messages the new member can read.
                invited = await client(AddChatUserRequest(chat.id, user, args.history) if basic
                                       else InviteToChannelRequest(chat, [user]))
            except UserBotError as exc:
                raise ValueError("bots can only be in a channel as administrators; "
                                 "use `promote` with the rights it needs") from exc
            if invited.missing_invitees:
                result.update(ok=False, reason="Telegram did not add them, usually because of their "
                                               "privacy settings; send them an invite link instead")
            else:
                after = await _read_back(client, chat, user, lambda state: state["in_chat"])
                result.update(changed=True, after=after, ok=bool(after.get("in_chat")))
        _emit_json(result)


def _folder_title(folder):
    return getattr(folder.title, "text", folder.title)


async def _get_folders(client):
    """The account's folders, without the built-in "All chats"."""
    from telethon.tl.functions.messages import GetDialogFiltersRequest

    result = await client(GetDialogFiltersRequest())
    return [f for f in result.filters if hasattr(f, "id")]


def _describe_folder(folder):
    """Folder as JSON. Chat names come from the local cache, so they can be missing."""
    from telethon.tl.types import InputPeerSelf
    from telethon.utils import get_peer_id

    def chats(peers):
        out = []
        for peer in peers:
            if isinstance(peer, InputPeerSelf):
                out.append({"id": None, "name": "Saved Messages"})
            else:
                pid = get_peer_id(peer)
                out.append({"id": pid, "name": _CACHE.entries.get(str(pid), {}).get("name")})
        return out

    return {
        "id": folder.id,
        "title": _folder_title(folder),
        "shared": type(folder).__name__ == "DialogFilterChatlist",
        "chats": chats([*folder.pinned_peers, *folder.include_peers]),
        "excluded": chats(getattr(folder, "exclude_peers", [])),
        "rules": [r for r in ("contacts", "non_contacts", "groups", "broadcasts", "bots",
                              "exclude_muted", "exclude_read", "exclude_archived")
                  if getattr(folder, r, False)],
    }


def _folder_rule(entity):
    """Name of the folder rule that covers this kind of chat."""
    from telethon.tl.types import User

    if isinstance(entity, User):
        return "bots" if entity.bot else "contacts" if entity.contact else "non_contacts"
    return "broadcasts" if getattr(entity, "broadcast", False) else "groups"


def _find_folder(folders, wanted):
    """One folder by numeric ID or exact title (case-insensitive), or None."""
    hits = [f for f in folders if str(f.id) == wanted] or \
           [f for f in folders if _folder_title(f).casefold() == wanted.casefold()]
    if len(hits) > 1:
        raise ValueError(f"several folders are called {wanted!r}; use the ID: {[f.id for f in hits]}")
    if hits and type(hits[0]).__name__ == "DialogFilterChatlist":
        raise ValueError(f"{wanted!r} is a shared folder; change it in the Telegram app")
    return hits[0] if hits else None


async def cmd_folders(args):
    """List chat folders with their chats and rules. Output: JSON array."""
    async with open_client() as client:
        _emit_json([_describe_folder(f) for f in await _get_folders(client)])


async def cmd_folder_add(args):
    """
    Put chats into a folder; --create makes the folder when it does not exist.
    Everything else in the folder stays as it is.
    """
    from telethon.tl.functions.messages import UpdateDialogFilterRequest
    from telethon.tl.types import DialogFilter, InputPeerSelf, TextWithEntities
    from telethon.utils import get_input_peer, get_peer_id

    async with open_client() as client:
        # Resolve every chat first: one bad name must not leave half the work done.
        peers = [get_input_peer(await resolve_chat_with_cache(client, c, strict=True, touch=False),
                                allow_self=False) for c in args.chats]
        folders = await _get_folders(client)
        folder = _find_folder(folders, args.folder)
        if folder is None:
            if not args.create:
                raise LookupError(f"no folder {args.folder!r}. Existing: "
                                  f"{[_folder_title(f) for f in folders]}. Add --create to make it")
            # 0 and 1 are reserved by Telegram.
            free_id = next(i for i in range(2, 256) if i not in {f.id for f in folders})
            folder = DialogFilter(id=free_id, title=TextWithEntities(args.folder, []),
                                  pinned_peers=[], include_peers=[], exclude_peers=[])

        def ids(peers_):
            return {get_peer_id(p) for p in peers_ if not isinstance(p, InputPeerSelf)}

        present = ids([*folder.pinned_peers, *folder.include_peers])
        added = []
        for peer in peers:
            pid = get_peer_id(peer)
            if pid not in present:
                present.add(pid)
                added.append(pid)
                folder.include_peers.append(peer)
        folder.exclude_peers = [p for p in folder.exclude_peers
                                if isinstance(p, InputPeerSelf) or get_peer_id(p) not in added]
        if added:
            await client(UpdateDialogFilterRequest(folder.id, folder))
        _emit_json({"ok": True, "added": added, "folder": _describe_folder(folder)})


async def cmd_folder_remove(args):
    """
    Take chats out of a folder. The chats themselves are not touched. A chat that
    a folder rule would bring back is excluded, as Telegram's own apps do.
    """
    from telethon.tl.functions.messages import UpdateDialogFilterRequest
    from telethon.tl.types import InputPeerSelf
    from telethon.utils import get_input_peer, get_peer_id

    async with open_client() as client:
        wanted = {}
        for c in args.chats:
            entity = await resolve_chat_with_cache(client, c, strict=True, touch=False)
            peer = get_input_peer(entity, allow_self=False)
            wanted[get_peer_id(peer)] = (peer, _folder_rule(entity))
        folders = await _get_folders(client)
        folder = _find_folder(folders, args.folder)
        if folder is None:
            raise LookupError(f"no folder {args.folder!r}. Existing: {[_folder_title(f) for f in folders]}")
        removed = set()
        for field in ("pinned_peers", "include_peers"):
            kept = []
            for peer in getattr(folder, field):
                pid = None if isinstance(peer, InputPeerSelf) else get_peer_id(peer)
                if pid in wanted:
                    removed.add(pid)
                else:
                    kept.append(peer)
            setattr(folder, field, kept)
        excluded = {get_peer_id(p) for p in folder.exclude_peers if not isinstance(p, InputPeerSelf)}
        for pid, (peer, rule) in wanted.items():
            if getattr(folder, rule) and pid not in excluded:
                folder.exclude_peers.append(peer)
                removed.add(pid)
        if removed:
            await client(UpdateDialogFilterRequest(folder.id, folder))
        _emit_json({"ok": True, "removed": sorted(removed), "not_listed": sorted(wanted.keys() - removed),
                    "folder": _describe_folder(folder)})


# ------------------------------------------------------------
# Joining, leaving and moderation
# ------------------------------------------------------------

def _until(hours):
    """End of a ban, restriction or link, or None for "no end"."""
    from datetime import datetime, timedelta, timezone

    if hours is None:
        return None
    # Telegram turns anything outside 30 seconds .. 366 days into "forever".
    if not 0.02 <= hours <= 366 * 24:
        raise ValueError("--hours must be between 0.02 and 8784; leave it out for no end")
    return datetime.now(timezone.utc) + timedelta(hours=hours)


def _remember_chat(chat):
    """Cache a chat a request returned and make it `last`."""
    _CACHE.upsert_from_operation(_entity_to_cache_dict(chat))
    _CACHE.save_atomic()


async def cmd_join(args):
    """
    Join a public group or channel, or one behind an invite link.
    Output: {ok, joined, chat}; {ok, joined: false, pending: true} when an
    administrator has to approve the request first; {ok: false, verify_with, ...}
    when the chat lets people in only after a check by its bot.
    """
    from telethon.errors import InviteRequestSentError, UserAlreadyParticipantError
    from telethon.tl.functions.channels import JoinChannelRequest
    from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
    from telethon.tl.types.messages import ChatInviteJoinResultWebView
    from telethon.utils import parse_username

    link_hash, is_invite = parse_username(args.chat)
    async with open_client() as client:
        chat = result = None
        try:
            if is_invite:
                result = await client(ImportChatInviteRequest(link_hash))
            else:
                chat = await resolve_chat_with_cache(client, args.chat, strict=True)
                if _is_basic_group(chat):
                    raise ValueError("a basic group can only be joined through an invite link")
                result = await client(JoinChannelRequest(chat))
        except InviteRequestSentError:
            _emit_json({"ok": True, "joined": False, "pending": True})
            return
        except UserAlreadyParticipantError:
            if not is_invite:
                raise
            chat = (await client(CheckChatInviteRequest(link_hash))).chat
        if isinstance(result, ChatInviteJoinResultWebView):
            bot = next((_describe_user(u) for u in result.users if u.id == result.bot_id), {"id": result.bot_id})
            _emit_json({"ok": False, "joined": False, "verify_with": bot,
                        "reason": "this chat only lets people in after a check by its bot; "
                                  "join in the Telegram app"})
            return
        chat = chat or result.updates.chats[0]
        _remember_chat(chat)
        _emit_json({"ok": True, "joined": True, "chat": _describe_chat(chat)})


async def cmd_leave(args):
    """
    Leave a group or channel. Refused for the owner: the chat would go on
    without anyone in charge. Output: {ok, chat}.
    """
    from telethon.tl.functions.channels import LeaveChannelRequest
    from telethon.tl.functions.messages import DeleteChatUserRequest
    from telethon.tl.types import InputUserSelf

    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, strict=True, history=False)
        basic = _is_basic_group(chat)
        if getattr(chat, "creator", False):
            raise ValueError("you own this chat; hand it over or delete it in the Telegram app")
        await client(DeleteChatUserRequest(chat.id, InputUserSelf()) if basic else LeaveChannelRequest(chat))
        _emit_json({"ok": True, "chat": _describe_chat(chat)})


async def _moderate(client, args, refuse_admin=True):
    """Resolve and read the target of kick/ban/unban/restrict: (chat, user, before)."""
    chat, user = await _resolve_chat_and_user(client, args, strict_chat=True)
    if getattr(user, "is_self", False):
        raise ValueError("that is your own account; use `leave`")
    before = _describe_membership(await _get_membership(client, chat, user))
    if refuse_admin and before["role"] in ("owner", "admin"):
        raise ValueError(f"this account is {before['role']} there; `demote` it first")
    return chat, user, before


def _emit_moderation(chat, user, before, after, changed=True):
    _emit_json({"ok": "error" not in after and "unconfirmed" not in after, "changed": changed,
                "chat": _describe_chat(chat), "user": _describe_user(user), "before": before, "after": after})


async def cmd_kick(args):
    """
    Remove a member, who can come back. In supergroups and channels Telegram only
    has "ban", so this bans and lifts the ban again; personal restrictions end too.
    """
    from telethon.tl.functions.channels import EditBannedRequest
    from telethon.tl.functions.messages import DeleteChatUserRequest
    from telethon.tl.types import ChatBannedRights

    async with open_client() as client:
        chat, user, before = await _moderate(client, args)
        if not before["in_chat"]:
            _emit_moderation(chat, user, before, before, changed=False)
            return
        if _is_basic_group(chat):
            await client(DeleteChatUserRequest(chat.id, user))
        else:
            await client(EditBannedRequest(chat, user, ChatBannedRights(None, view_messages=True)))
            await asyncio.sleep(_READ_BACK_DELAYS[1])  # lifting it at once can be lost
            try:
                await client(EditBannedRequest(chat, user, ChatBannedRights(None)))
            except Exception as exc:
                raise RuntimeError("they were removed but are still banned, because lifting the ban failed "
                                   f"({type(exc).__name__}: {exc}); run `unban`") from exc
        _emit_moderation(chat, user, before, await _read_back(
            client, chat, user, lambda state: not state["in_chat"] and state["role"] != "banned"))


async def cmd_ban(args):
    """Remove a user and keep them out, for --hours or for good."""
    from telethon.tl.functions.channels import EditBannedRequest
    from telethon.tl.types import ChatBannedRights

    until = _until(args.hours)
    async with open_client() as client:
        chat, user, before = await _moderate(client, args)
        if _is_basic_group(chat):
            raise ValueError("basic groups have no bans; `kick` them, or use `to-supergroup` first")
        await client(EditBannedRequest(chat, user, ChatBannedRights(until, view_messages=True)))
        _emit_moderation(chat, user, before, await _read_back(
            client, chat, user, lambda state: state["role"] == "banned"))


async def cmd_unban(args):
    """Lift a ban or a member's personal restrictions. It does not add them back."""
    from telethon.tl.functions.channels import EditBannedRequest
    from telethon.tl.types import ChatBannedRights

    async with open_client() as client:
        chat, user, before = await _moderate(client, args)
        if _is_basic_group(chat):
            raise ValueError("basic groups have no bans or restrictions")
        if before["role"] not in ("banned", "restricted"):
            _emit_moderation(chat, user, before, before, changed=False)
            return
        await client(EditBannedRequest(chat, user, ChatBannedRights(None)))
        _emit_moderation(chat, user, before, await _read_back(
            client, chat, user, lambda state: state["role"] not in ("banned", "restricted")))


async def cmd_restrict(args):
    """
    Take permissions from one member of a supergroup, for --hours or for good.
    Replaces their earlier personal restrictions; `unban` lifts all of them.
    """
    from telethon.tl.functions.channels import EditBannedRequest
    from telethon.tl.types import ChatBannedRights

    until = _until(args.hours)
    names = _parse_flags(args.deny, ChatBannedRights, _RESTRICTION_ALIASES)
    if not names:
        raise ValueError("--deny is empty; use `unban` to lift restrictions")
    if "view_messages" in names:
        raise ValueError("denying view_messages is a ban; use `ban`")
    async with open_client() as client:
        chat, user, before = await _moderate(client, args)
        if _is_basic_group(chat) or getattr(chat, "broadcast", False):
            raise ValueError("only supergroups can restrict single members")
        await client(EditBannedRequest(chat, user, ChatBannedRights(until, **{n: True for n in names})))
        _emit_moderation(chat, user, before, await _read_back(
            client, chat, user,
            lambda state: state["role"] == "restricted" and set(state["denied"]).issuperset(names)))


# ------------------------------------------------------------
# Chat settings
# ------------------------------------------------------------

async def _apply_in_order(steps):
    """
    Run (name, function) pairs and return the names that changed something.
    Telegram has one request per setting, so a failure can come halfway; the
    error then says what had already been changed.
    """
    from telethon.errors import ChatAboutNotModifiedError, ChatNotModifiedError, UsernameNotModifiedError

    changed = []
    for name, step in steps:
        try:
            await step()
        except (ChatAboutNotModifiedError, ChatNotModifiedError, UsernameNotModifiedError):
            continue
        except Exception as exc:
            if not changed:
                raise
            raise RuntimeError(f"{', '.join(changed)} changed, then {name} failed: "
                               f"{type(exc).__name__}: {exc}") from exc
        changed.append(name)
    return changed


def _picture(path):
    """A local picture that may be uploaded; checked like every other upload."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    _refuse_secret_upload(path)
    return str(path)


async def cmd_chat_edit(args):
    """
    Change title, description, photo or public username of a group or channel.
    Output: {ok, changed: [...], chat}.
    """
    from telethon.tl.functions.channels import EditPhotoRequest, EditTitleRequest, UpdateUsernameRequest
    from telethon.tl.functions.messages import (
        EditChatAboutRequest, EditChatPhotoRequest, EditChatTitleRequest)
    from telethon.tl.types import InputChatUploadedPhoto

    photo = _picture(args.photo) if args.photo else None
    username = "" if args.private else args.username and args.username.removeprefix("@")
    if args.title is None and args.about is None and photo is None and username is None:
        raise ValueError("nothing to change; give --title, --about, --photo, --username or --private")
    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, strict=True, history=False)
        basic = _is_basic_group(chat)
        if basic and username is not None:
            raise ValueError("a basic group cannot have a public username; use `to-supergroup` first")

        async def set_photo():
            uploaded = InputChatUploadedPhoto(file=await client.upload_file(photo))
            await client(EditChatPhotoRequest(chat.id, uploaded) if basic else EditPhotoRequest(chat, uploaded))

        steps = []
        if args.title is not None:
            steps.append(("title", lambda: client(
                EditChatTitleRequest(chat.id, args.title) if basic else EditTitleRequest(chat, args.title))))
        if args.about is not None:
            steps.append(("about", lambda: client(EditChatAboutRequest(chat, args.about))))
        if photo is not None:
            steps.append(("photo", set_photo))
        if username is not None:
            steps.append(("username", lambda: client(UpdateUsernameRequest(chat, username))))
        changed = await _apply_in_order(steps)
        if "title" in changed:
            chat.title = args.title
            _remember_chat(chat)
        _emit_json({"ok": True, "changed": changed, "chat": _describe_chat(chat)})


async def cmd_to_supergroup(args):
    """
    Convert a basic group into a supergroup. This cannot be undone, and the group
    gets a new ID, so it needs --confirm. Output: {ok, old_id, chat}.
    """
    from telethon.tl.functions.messages import MigrateChatRequest

    if not args.confirm:
        raise ValueError("converting a group cannot be undone; add --confirm if that is really wanted")
    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, strict=True, history=False)
        if not _is_basic_group(chat):
            raise ValueError("this is not a basic group; nothing to convert")
        updates = await client(MigrateChatRequest(chat.id))
        new = next((c for c in updates.chats if type(c).__name__ == "Channel"), None)
        if new is None:
            raise RuntimeError("the group was converted, but Telegram's answer does not name the "
                               "supergroup; run `dialogs` to find it")
        _CACHE.merge_migrated(str(-chat.id), _entity_to_cache_dict(new))
        _remember_chat(new)
        _emit_json({"ok": True, "old_id": -chat.id, "chat": _describe_chat(new)})


def _describe_link(invite):
    return {
        "link": invite.link,
        "title": invite.title,
        "expires": invite.expire_date.isoformat() if invite.expire_date else None,
        "max_uses": invite.usage_limit,
        "uses": invite.usage or 0,
        "needs_approval": bool(invite.request_needed),
    }


async def cmd_invite_link(args):
    """
    Show the chat's main invite link; --new makes an additional one, optionally
    limited by --hours, --max-uses or --approval. Output: {ok, new, link, ...}.
    """
    from telethon.tl.functions.channels import GetFullChannelRequest
    from telethon.tl.functions.messages import ExportChatInviteRequest, GetFullChatRequest

    until = _until(args.hours)
    if not args.new and (until or args.max_uses or args.approval or args.title):
        raise ValueError("these options describe a new link; add --new")
    if args.max_uses and args.approval:
        raise ValueError("Telegram does not combine --max-uses with --approval")
    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, strict=True, history=False)
        if args.new:
            invite = await client(ExportChatInviteRequest(
                chat, expire_date=until, usage_limit=args.max_uses, title=args.title,
                request_needed=args.approval or None))
        else:
            full = await client(GetFullChatRequest(chat.id) if _is_basic_group(chat)
                                else GetFullChannelRequest(chat))
            invite = full.full_chat.exported_invite
            if not hasattr(invite, "link"):
                raise LookupError("no invite link is visible to you; administrators can make one with --new")
        _emit_json({"ok": True, "new": args.new, **_describe_link(invite)})


async def cmd_invite_revoke(args):
    """
    Stop an invite link from working. Revoking the main link makes Telegram
    replace it at once. Output: {ok, revoked, replaced_by}.
    """
    from telethon.tl.functions.messages import EditExportedChatInviteRequest

    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, strict=True, history=False)
        result = await client(EditExportedChatInviteRequest(chat, args.link, revoked=True))
        new = getattr(result, "new_invite", None)
        _emit_json({"ok": bool(result.invite.revoked), "revoked": result.invite.link,
                    "replaced_by": new.link if new else None})


# ------------------------------------------------------------
# Your own view of a chat: read state, pins, mute, archive
# ------------------------------------------------------------

async def cmd_mark_read(args):
    """
    Mark a chat as read, up to --max-id or completely. In private chats the
    other side sees this. Output: {ok, chat, unread_count}.
    """
    from telethon.tl.functions.messages import GetPeerDialogsRequest
    from telethon.tl.types import InputDialogPeer
    from telethon.utils import get_input_peer

    if args.max_id is not None and args.max_id < 1:
        raise ValueError("--max-id must be positive")
    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, strict=True,
                                             message_ids=args.max_id is not None)
        await client.send_read_acknowledge(chat, max_id=args.max_id)
        state = await client(GetPeerDialogsRequest([InputDialogPeer(get_input_peer(chat))]))
        _emit_json({"ok": True, "chat": _describe_chat(chat), "unread_count": state.dialogs[0].unread_count})


async def _pin(args, unpin):
    from telethon.tl.functions.messages import UnpinAllMessagesRequest, UpdatePinnedMessageRequest

    # Telethon's pin_message() reads ID 0 as "unpin everything", hence the raw request.
    if args.message_id is not None and args.message_id < 1:
        raise ValueError("--message-id must be positive")
    if unpin and (args.message_id is None) != args.all:
        raise ValueError("give either --message-id or --all")
    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, strict=True,
                                             message_ids=args.message_id is not None)
        if args.message_id is None:
            await client(UnpinAllMessagesRequest(chat))
        elif unpin:
            await client(UpdatePinnedMessageRequest(chat, args.message_id, unpin=True))
        else:
            await client(UpdatePinnedMessageRequest(chat, args.message_id, silent=not args.notify,
                                                    pm_oneside=args.only_me))
        _emit_json({"ok": True, "chat": _describe_chat(chat), "message_id": args.message_id,
                    "pinned": not unpin})


async def cmd_pin(args):
    """Pin a message, silently unless --notify. In private chats it is pinned for
    both sides unless --only-me."""
    await _pin(args, unpin=False)


async def cmd_unpin(args):
    """Unpin one message, or --all."""
    await _pin(args, unpin=True)


async def _set_mute(args, mute_until):
    from datetime import datetime, timezone
    from telethon.tl.functions.account import GetNotifySettingsRequest, UpdateNotifySettingsRequest
    from telethon.tl.types import InputNotifyPeer, InputPeerNotifySettings
    from telethon.utils import get_input_peer

    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, strict=True)
        peer = InputNotifyPeer(get_input_peer(chat))
        # Only mute_until is set, so previews and sound stay as they are.
        await client(UpdateNotifySettingsRequest(peer, InputPeerNotifySettings(mute_until=mute_until)))
        until = (await client(GetNotifySettingsRequest(peer))).mute_until
        muted = bool(until and until > datetime.now(timezone.utc))
        _emit_json({"ok": muted == bool(mute_until), "chat": _describe_chat(chat), "muted": muted,
                    "until": until.isoformat() if muted else None})


async def cmd_mute(args):
    """Mute a chat's notifications for --hours, or until `unmute`."""
    await _set_mute(args, _until(args.hours) or 2**31 - 1)  # Telegram's "forever"


async def cmd_unmute(args):
    """Turn a chat's notifications back on."""
    await _set_mute(args, 0)


async def _set_archived(args, archived):
    from telethon.tl.functions.folders import EditPeerFoldersRequest
    from telethon.tl.types import InputFolderPeer
    from telethon.utils import get_input_peer

    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, strict=True)
        await client(EditPeerFoldersRequest([InputFolderPeer(get_input_peer(chat), int(archived))]))
        _emit_json({"ok": True, "chat": _describe_chat(chat), "archived": archived})


async def cmd_archive(args):
    """Move a chat to the archive. An unmuted chat comes back on a new message."""
    await _set_archived(args, True)


async def cmd_unarchive(args):
    """Move a chat back to the main list."""
    await _set_archived(args, False)


# ------------------------------------------------------------
# Scheduled messages and special content
# ------------------------------------------------------------

async def cmd_scheduled(args):
    """List messages waiting to be sent in a chat."""
    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat)
        _emit_json([_serialize_scheduled(m) for m in await client.get_messages(chat, limit=100, scheduled=True)])


async def cmd_scheduled_delete(args):
    """Cancel scheduled messages by the IDs `scheduled` shows."""
    from telethon.tl.functions.messages import DeleteScheduledMessagesRequest

    ids = [int(x) for x in args.message_ids.split(",")]
    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, strict=True, message_ids=True)
        waiting = {m.id for m in await client.get_messages(chat, limit=100, scheduled=True)}
        # Already sent or never there: an ordinary message ID must not look cancelled.
        missing = sorted(set(ids) - waiting)
        cancel = [i for i in ids if i in waiting]
        if cancel:
            await client(DeleteScheduledMessagesRequest(chat, cancel))
        _emit_json({"ok": not missing, "cancelled": cancel, "not_scheduled": missing})


async def _send_media(args, media):
    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, strict=True)
        _emit_json(serialize_message(await client.send_file(chat, media)))


async def cmd_send_location(args):
    """Send a point on the map."""
    from telethon.tl.types import InputGeoPoint, InputMediaGeoPoint

    if not (-90 <= args.lat <= 90 and -180 <= args.lon <= 180):
        raise ValueError("--lat must be within ±90 and --lon within ±180")
    await _send_media(args, InputMediaGeoPoint(InputGeoPoint(args.lat, args.lon)))


async def cmd_send_contact(args):
    """Send a contact card. This shares the phone number with everyone in the chat."""
    from telethon.tl.types import InputMediaContact

    await _send_media(args, InputMediaContact(args.phone, args.first_name, args.last_name, ""))


async def cmd_poll(args):
    """Send a poll, anonymous unless --public; --quiz N marks option N as correct."""
    from telethon.tl.types import InputMediaPoll, InputPollAnswer, Poll, TextWithEntities

    options = args.option
    if len(options) < 2 or len(set(options)) != len(options):
        raise ValueError("a poll needs at least two different --option values")
    if args.quiz is not None and (args.multiple or not 1 <= args.quiz <= len(options)):
        raise ValueError(f"--quiz takes the number of the correct option (1-{len(options)}), without --multiple")
    # Not PollAnswer, as in received polls: Telegram refuses every correct answer with it.
    answers = [InputPollAnswer(TextWithEntities(text, [])) for text in options]
    await _send_media(args, InputMediaPoll(
        Poll(id=0, hash=0, question=TextWithEntities(args.question, []), answers=answers,
             public_voters=args.public or None, multiple_choice=args.multiple or None,
             quiz=args.quiz is not None or None),
        correct_answers=[args.quiz - 1] if args.quiz is not None else None))


async def cmd_start_bot(args):
    """
    Press "Start" on a bot, with --param as in t.me/<bot>?start=<param>. With
    --chat the bot is added to that group and started there.
    """
    from telethon.tl.functions.messages import StartBotRequest

    if args.chat and not args.param:
        raise ValueError("--chat needs --param; use `add` to just add the bot")
    async with open_client() as client:
        bot = await resolve_chat_with_cache(client, args.bot, strict=True, touch=not args.chat)
        if not getattr(bot, "bot", False):
            raise ValueError(f"{args.bot!r} is not a bot")
        chat = await resolve_chat_with_cache(client, args.chat, strict=True, history=False) if args.chat else bot
        if args.param:
            await client(StartBotRequest(bot, chat, args.param))
        else:
            await client.send_message(bot, "/start", parse_mode=None)
        _emit_json({"ok": True, "bot": _describe_user(bot), "chat": _describe_chat(chat)})


# ------------------------------------------------------------
# People and your own profile
# ------------------------------------------------------------

async def _resolve_person(client, query):
    user = await resolve_chat_with_cache(client, query, strict=True, touch=False)
    if type(user).__name__ != "User":
        raise ValueError(f"{query!r} is a {type(user).__name__}, not a user or bot")
    return user


async def cmd_block(args):
    """Block a user or bot: they can no longer write to you."""
    from telethon.tl.functions.contacts import BlockRequest

    async with open_client() as client:
        user = await _resolve_person(client, args.user)
        _emit_json({"ok": bool(await client(BlockRequest(user))), "user": _describe_user(user), "blocked": True})


async def cmd_unblock(args):
    """Unblock a user or bot."""
    from telethon.tl.functions.contacts import UnblockRequest

    async with open_client() as client:
        user = await _resolve_person(client, args.user)
        _emit_json({"ok": bool(await client(UnblockRequest(user))), "user": _describe_user(user), "blocked": False})


def _describe_contact(user):
    return {**_describe_user(user), "phone": getattr(user, "phone", None),
            "mutual": bool(getattr(user, "mutual_contact", False))}


async def cmd_contacts(args):
    """List your Telegram contacts; --search filters by name, username or phone."""
    from telethon.tl.functions.contacts import GetContactsRequest

    async with open_client() as client:
        users = (await client(GetContactsRequest(0))).users
        # You chose these names, unlike other display names, so they are good to cache.
        for user in users:
            _CACHE.upsert_from_listing(_entity_to_cache_dict(user))
        _CACHE.save_atomic()
        contacts = [_describe_contact(u) for u in users]
        if args.search:
            needle = args.search.casefold()
            contacts = [c for c in contacts if needle in
                        " ".join(str(c[k] or "") for k in ("name", "username", "phone")).casefold()]
        _emit_json(sorted(contacts, key=lambda c: (c["name"] or "").casefold()))


async def cmd_contact_add(args):
    """
    Add a contact, or rename an existing one. <user> can be a +phone that is not
    on your list yet; Telegram then looks up its account.
    """
    from telethon.tl.functions.contacts import AddContactRequest, ImportContactsRequest
    from telethon.tl.types import InputPhoneContact

    if args.user.startswith("+") and args.share_phone:
        raise ValueError("--share-phone needs a user, not a phone number")
    async with open_client() as client:
        if args.user.startswith("+"):
            result = await client(ImportContactsRequest([InputPhoneContact(
                0, args.user, args.first_name, args.last_name)]))
            if not result.users:
                _emit_json({"ok": False, "reason": "Telegram shows no account for this number"})
                return
            user = result.users[0]
        else:
            user = await _resolve_person(client, args.user)
            result = await client(AddContactRequest(
                user, args.first_name, args.last_name, phone="",
                add_phone_privacy_exception=args.share_phone or None))
            user = next((u for u in result.users if u.id == user.id), user)
        if not getattr(user, "contact", False):
            _emit_json({"ok": False, "reason": "Telegram did not save this contact; bots cannot be contacts"})
            return
        _CACHE.upsert_from_listing(_entity_to_cache_dict(user))
        _CACHE.save_atomic()
        _emit_json({"ok": True, "contact": _describe_contact(user)})


async def cmd_contact_remove(args):
    """Remove someone from your contacts. The chat with them stays."""
    from telethon.tl.functions.contacts import DeleteContactsRequest

    async with open_client() as client:
        user = await _resolve_person(client, args.user)
        if not getattr(user, "contact", False):
            _emit_json({"ok": True, "changed": False, "user": _describe_user(user)})
            return
        await client(DeleteContactsRequest([user]))
        _emit_json({"ok": True, "changed": True, "user": _describe_user(user)})


async def cmd_profile(args):
    """
    Show your own profile, or change name, bio and photo. Username, phone number
    and 2FA are left out on purpose: they are how the account is found and kept.
    """
    from telethon.tl.functions.account import UpdateProfileRequest
    from telethon.tl.functions.photos import UploadProfilePhotoRequest
    from telethon.tl.functions.users import GetFullUserRequest

    photo = _picture(args.photo) if args.photo else None
    texts = {k: v for k, v in (("first_name", args.first_name), ("last_name", args.last_name),
                               ("about", args.about)) if v is not None}
    if args.first_name is not None and not args.first_name.strip():
        raise ValueError("--first-name cannot be empty")
    async with open_client() as client:
        async def set_photo():
            await client(UploadProfilePhotoRequest(file=await client.upload_file(photo)))

        # Telegram accepts unchanged values without saying so; `changed` must not list them.
        full = await client(GetFullUserRequest("me"))
        now = {"first_name": full.users[0].first_name, "last_name": full.users[0].last_name,
               "about": full.full_user.about}
        texts = {k: v for k, v in texts.items() if v != (now[k] or "")}
        steps = [(", ".join(texts), lambda: client(UpdateProfileRequest(**texts)))] if texts else []
        if photo:
            steps.append(("photo", set_photo))
        changed = await _apply_in_order(steps)
        if changed:
            full = await client(GetFullUserRequest("me"))
        me = full.users[0]
        _emit_json({"ok": True, "changed": ", ".join(changed).split(", ") if changed else [], "first_name": me.first_name, "last_name": me.last_name,
                    "about": full.full_user.about, "username": me.username, "has_photo": bool(me.photo)})


async def cmd_security(args):
    """
    Everything that can get into your account: logged-in devices, websites, bots connected to it,
    passkeys, and whether two-step verification is on. Read-only. IP addresses, session hashes, email
    patterns and the password hint stay out: output lands in agent transcripts.
    Output: {ok, devices, websites, connected_bots, passkeys, two_step}; a part that could not be
    read is {error} and makes `ok` false.
    """
    from telethon.errors import RPCError
    from telethon.tl.functions import account

    def when(date):
        return date.isoformat() if date else None

    def bot(users, bot_id):
        return next((_describe_user(u) for u in users if u.id == bot_id), {"id": bot_id})

    def devices(r):
        return [{"current": bool(a.current), "device": a.device_model, "system": f"{a.platform} {a.system_version}".strip(),
                 "app": f"{a.app_name} {a.app_version}".strip(), "official_app": bool(a.official_app),
                 "country": a.country, "logged_in": when(a.date_created), "last_active": when(a.date_active),
                 "unconfirmed": bool(a.unconfirmed), "waiting_for_password": bool(a.password_pending)}
                for a in r.authorizations]

    def websites(r):
        return [{"domain": a.domain, "bot": bot(r.users, a.bot_id), "browser": a.browser, "system": a.platform,
                 "logged_in": when(a.date_created), "last_active": when(a.date_active)} for a in r.authorizations]

    def connected_bots(r):
        return [{"bot": bot(r.users, b.bot_id), "rights": _flags_on(b.rights), "connected": when(b.date)}
                for b in r.connected_bots]

    def passkeys(r):
        return [{"name": k.name, "created": when(k.date), "last_used": when(k.last_usage_date)} for k in r.passkeys]

    def two_step(r):
        return {"password_set": bool(r.has_password), "recovery_email_set": bool(r.has_recovery),
                "recovery_email_unconfirmed": bool(r.email_unconfirmed_pattern),
                "login_email_set": bool(r.login_email_pattern), "reset_requested_for": when(r.pending_reset_date)}

    async with open_client() as client:
        data = {"ok": True}
        for request, describe in ((account.GetAuthorizationsRequest, devices),
                                  (account.GetWebAuthorizationsRequest, websites),
                                  (account.GetConnectedBotsRequest, connected_bots),
                                  (account.GetPasskeysRequest, passkeys), (account.GetPasswordRequest, two_step)):
            try:
                data[describe.__name__] = describe(await client(request()))
            except RPCError as exc:
                data["ok"] = False
                data[describe.__name__] = {"error": f"{type(exc).__name__}: {exc}"}
        _emit_json(data)


# Seconds to wait before each look at a transcription that Telegram is still working on.
_TRANSCRIBE_DELAYS = (0, 1, 2, 3, 5, 8, 10)


async def cmd_transcribe(args):
    """
    Turn a voice or video message into text. Telegram does the work and may pass the audio to
    Google, so this resolves the chat as strictly as sending does.
    Output: {ok, message_id, text}; `ok` is false with `pending` when Telegram needs longer.
    """
    from telethon.tl.functions.messages import TranscribeAudioRequest

    async with open_client() as client:
        chat = await resolve_chat_with_cache(client, args.chat, strict=True, message_ids=True)
        for delay in _TRANSCRIBE_DELAYS:
            await asyncio.sleep(delay)
            result = await client(TranscribeAudioRequest(chat, args.message_id))
            if not result.pending:
                break
        data = {"ok": not result.pending, "message_id": args.message_id, "text": result.text}
        if result.pending:
            data["pending"] = "Telegram is still transcribing, so the text is incomplete; run this again"
        if result.trial_remains_num is not None:
            data["free_transcriptions_left"] = result.trial_remains_num
        _emit_json(data)


async def cmd_download_photo(args):
    """Download the profile photo of a user, group or channel."""
    async with open_client() as client:
        entity = await resolve_chat_with_cache(client, args.chat)
        out_dir = Path(args.out) if args.out else DOWNLOAD_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        # Named by ID: Telethon would take the name, extension included, from the chat's title.
        path = await client.download_profile_photo(
            entity, file=str(out_dir / f"{_entity_to_cache_dict(entity)['id']}.jpg"))
        if path is None:
            raise LookupError("this chat has no photo that you can see")
        _emit_json({"ok": True, "path": str(path)})


async def cmd_cache_list(args):
    """
    List all cached chat entries, sorted:
      - Operationally-used first (descending by last_used_at)
      - Then listing-only entries (descending by first_seen_at)
    Output: JSON array.
    No Telegram connection needed — this is pure cache inspection.
    """
    # No Telegram connection needed — this is pure cache inspection.
    _emit_json(_CACHE.list_all())


async def cmd_cache_remove(args):
    """
    Remove one entry from the cache. <chat> is resolved via cache-only
    (no API fallback), so passing a name/alias for something not in the
    cache is an error, not a network call.
    Output: JSON object confirming the removed entry's id and name.
    """
    try:
        entry = resolve_cached_only(args.chat)
    except LookupError:
        print(json.dumps({"error": f"{args.chat!r} not found in cache"}), file=sys.stderr)
        sys.exit(1)
    if entry.get("_synthetic"):
        # Direct IDs bypass the cache — nothing to remove.
        print(json.dumps({"error": f"{args.chat!r} is a direct ID, not a cached entry"}), file=sys.stderr)
        sys.exit(1)
    chat_id = entry["id"]
    chat_name = entry["name"]
    _CACHE.drop(chat_id)
    _CACHE.save_atomic()
    _emit_json({"ok": True, "removed": {"id": chat_id, "name": chat_name}})


async def cmd_cache_clear(args):
    """
    Remove all entries from the cache. Requires --confirm to avoid accidents.
    Output: JSON object with count of removed entries.
    """
    if not args.confirm:
        print(json.dumps({"error": "refusing to clear cache without --confirm"}), file=sys.stderr)
        sys.exit(1)
    count = len(_CACHE.entries)
    _CACHE.clear()
    _CACHE.save_atomic()
    _emit_json({"ok": True, "removed_count": count})


async def cmd_alias_add(args):
    """
    Attach one or more aliases to a chat. A chat the cache has never seen
    works by @username, ID or link: it is resolved and cached first, then
    aliased. An unknown bare name is refused, like in every outbound command.

    Output: JSON object with the chat id, name, and updated alias list.
    """
    async with open_client() as client:
        # resolve_chat_with_cache always upserts on success, so the entry is
        # guaranteed present in _CACHE.entries by the time we attach aliases.
        # We re-derive the cache key (wire-form id) via _entity_to_cache_dict
        # rather than using entity.id directly (which is the raw positive form).
        entity = await resolve_chat_with_cache(client, args.chat, strict=True)
        cache_key = _entity_to_cache_dict(entity)["id"]
        _CACHE.add_aliases(cache_key, args.aliases)
        _CACHE.save_atomic()
        _emit_json({
            "ok": True,
            "id": cache_key,
            "name": _CACHE.entries[cache_key]["name"],
            "aliases": _CACHE.entries[cache_key]["aliases"],
        })


async def cmd_alias_remove(args):
    """
    Remove one alias from a chat. <chat> is cache-only; <alias> must be
    currently attached.
    Output: JSON object with the updated alias list.
    """
    try:
        entry = resolve_cached_only(args.chat)
    except LookupError:
        print(json.dumps({"error": f"{args.chat!r} not found in cache"}), file=sys.stderr)
        sys.exit(1)
    if entry.get("_synthetic"):
        print(json.dumps({"error": f"{args.chat!r} is a direct ID, not a cached entry"}), file=sys.stderr)
        sys.exit(1)
    try:
        _CACHE.remove_alias(entry["id"], args.alias)
    except ValueError as e:
        print(json.dumps({"error": str(e)}), file=sys.stderr)
        sys.exit(1)
    _CACHE.save_atomic()
    _emit_json({
        "ok": True,
        "id": entry["id"],
        "name": entry["name"],
        "aliases": _CACHE.entries[entry["id"]]["aliases"],
    })


async def cmd_alias_list(args):
    """
    List aliases. If <chat> is given, show aliases attached to that one
    entry (cache-only lookup). If omitted, show a flat map of every alias
    across every entry: {"alias": "chat name", ...}.
    """
    if args.chat:
        try:
            entry = resolve_cached_only(args.chat)
        except LookupError:
            print(json.dumps({"error": f"{args.chat!r} not found in cache"}), file=sys.stderr)
            sys.exit(1)
        if entry.get("_synthetic"):
            print(json.dumps({"error": f"{args.chat!r} is a direct ID"}), file=sys.stderr)
            sys.exit(1)
        _emit_json({
            "id": entry["id"],
            "name": entry["name"],
            "aliases": _CACHE.entries[entry["id"]]["aliases"],
        })
    else:
        # Flat map across all entries: {alias: chat_name, ...}.
        result = {}
        for entry in _CACHE.entries.values():
            for alias in entry.get("aliases", []):
                result[alias] = entry.get("name", "")
        _emit_json(result)


# ============================================================
# CLI argument parser — maps subcommands to handler functions
# ============================================================

def build_parser():
    """
    Build the argparse parser with all subcommands and their arguments.
    Each subcommand maps to an async handler function via set_defaults(func=...).
    """
    parser = argparse.ArgumentParser(description="Telegram CLI client for AI coding agents")
    sub = parser.add_subparsers(dest="command", required=True)

    # --- login: one-time interactive authentication (run by the user) ---
    p = sub.add_parser("login", help="Interactive one-time login (run in a terminal, not by an agent)")
    p.set_defaults(func=cmd_login)

    # --- dialogs: list recent chats ---
    p = sub.add_parser("dialogs", help="List recent dialogs")
    p.add_argument("--limit", type=int, default=20, help="Max dialogs to fetch")
    p.set_defaults(func=cmd_dialogs)

    # --- topics: list forum topics in a chat ---
    p = sub.add_parser("topics", help="List forum topics in a chat")
    p.add_argument("chat", help="Chat identifier (must be a forum-enabled group/channel)")
    p.add_argument("--limit", type=int, default=1000, help="Max messages to scan for topic discovery (default 1000)")
    p.set_defaults(func=cmd_topics)

    # --- messages: fetch messages from a chat ---
    p = sub.add_parser("messages", help="Get messages from a chat")
    p.add_argument("chat", help="Chat identifier (username, phone, ID, or invite link)")
    p.add_argument("--limit", type=int, default=20, help="Max messages to fetch")
    p.add_argument("--search", help="Filter messages by text content")
    p.add_argument("--min-id", type=int, help="Only messages with ID greater than this")
    p.add_argument("--max-id", type=int, help="Only messages with ID less than this")
    p.add_argument("--topic", type=int, help="Forum topic ID to filter messages by")
    p.set_defaults(func=cmd_messages)

    # --- send: send a text message ---
    p = sub.add_parser("send", help="Send a message")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--text", required=True, help="Message text to send")
    p.add_argument("--topic", type=int, help="Forum topic ID to send into")
    p.set_defaults(func=cmd_send)

    # --- reply: reply to a specific message ---
    p = sub.add_parser("reply", help="Reply to a message")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--message-id", type=int, required=True, help="ID of message to reply to")
    p.add_argument("--text", required=True, help="Reply text")
    p.set_defaults(func=cmd_reply)

    # --- forward: forward a message between chats ---
    p = sub.add_parser("forward", help="Forward a message")
    p.add_argument("from_chat", help="Source chat identifier")
    p.add_argument("to_chat", help="Destination chat identifier")
    p.add_argument("--message-id", type=int, required=True, help="ID of message to forward")
    p.set_defaults(func=cmd_forward)

    # --- edit: edit an existing message ---
    p = sub.add_parser("edit", help="Edit a message")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--message-id", type=int, required=True, help="ID of message to edit")
    p.add_argument("--text", required=True, help="New message text")
    p.set_defaults(func=cmd_edit)

    # --- delete: delete messages by ID ---
    p = sub.add_parser("delete", help="Delete messages")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--message-ids", required=True, help="Comma-separated message IDs to delete")
    p.set_defaults(func=cmd_delete)

    # --- react: send a reaction to a message ---
    p = sub.add_parser("react", help="React to a message")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--message-id", type=int, required=True, help="ID of message to react to")
    p.add_argument("--emoji", required=True, help="Reaction emoji (e.g. 👍)")
    p.set_defaults(func=cmd_react)

    # --- info: get entity details ---
    p = sub.add_parser("info", help="Get entity info")
    p.add_argument("entity", help="Entity identifier (username, phone, ID)")
    p.set_defaults(func=cmd_info)

    # --- participants: list group/channel members ---
    p = sub.add_parser("participants", help="List participants")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--limit", type=int, default=50, help="Max participants to fetch")
    p.add_argument("--search", help="Filter participants by name/username")
    p.set_defaults(func=cmd_participants)

    # --- download: download media from a message ---
    p = sub.add_parser("download", help="Download media from a message")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--message-id", type=int, required=True, help="ID of message with media")
    p.add_argument("--out", default=None, help=f"Output directory (default: {DOWNLOAD_DIR})")
    p.set_defaults(func=cmd_download)

    # --- upload: send a file to a chat ---
    p = sub.add_parser("upload", help="Upload a file to a chat")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--file", required=True, help="Path to file to upload")
    p.add_argument("--caption", help="Caption for the uploaded file")
    p.add_argument("--voice-note", action="store_true", help="Send as a voice message")
    p.set_defaults(func=cmd_upload)

    # --- pinned: get pinned messages ---
    p = sub.add_parser("pinned", help="Get pinned messages")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--limit", type=int, default=10, help="Max pinned messages to fetch")
    p.set_defaults(func=cmd_pinned)

    # --- search-global: search messages across all chats ---
    p = sub.add_parser("search-global", help="Search messages globally")
    p.add_argument("--query", required=True, help="Search query")
    p.add_argument("--limit", type=int, default=20, help="Max results")
    p.set_defaults(func=cmd_search_global)

    # --- buttons: inspect inline buttons on a message ---
    p = sub.add_parser("buttons", help="Show inline buttons on a message")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--message-id", type=int, required=True, help="ID of message to inspect")
    p.set_defaults(func=cmd_buttons)

    # --- click: click an inline button on a bot message ---
    p = sub.add_parser("click", help="Click an inline button on a message")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--message-id", type=int, required=True, help="ID of message with buttons")
    p.add_argument("--row", type=int, default=0, help="Button row index, 0-based (default: 0)")
    p.add_argument("--col", type=int, default=0, help="Button column index, 0-based (default: 0)")
    p.set_defaults(func=cmd_click)

    # --- cache-list: show all cached entries ---
    p = sub.add_parser("cache-list", help="List all cached chat entries")
    p.set_defaults(func=cmd_cache_list)

    # --- cache-remove: drop one entry ---
    p = sub.add_parser("cache-remove", help="Remove one cached entry")
    p.add_argument("chat", help="Chat identifier (name, alias, or ID) — cache-only, no API fallback")
    p.set_defaults(func=cmd_cache_remove)

    # --- cache-clear: wipe everything ---
    p = sub.add_parser("cache-clear", help="Remove all cached entries (requires --confirm)")
    p.add_argument("--confirm", action="store_true", help="Required safety flag")
    p.set_defaults(func=cmd_cache_clear)

    # --- alias-add: attach one or more aliases to a chat ---
    p = sub.add_parser("alias-add", help="Add aliases to a chat (use @username or ID if it is not cached)")
    p.add_argument("chat", help="Chat identifier (name, alias, or ID)")
    p.add_argument("aliases", nargs="+", help="One or more aliases to attach")
    p.set_defaults(func=cmd_alias_add)

    # --- alias-remove: remove one alias from a chat ---
    p = sub.add_parser("alias-remove", help="Remove one alias from a cached chat")
    p.add_argument("chat", help="Chat identifier (cache-only)")
    p.add_argument("alias", help="Alias to remove")
    p.set_defaults(func=cmd_alias_remove)

    # --- alias-list: show aliases for one chat or all ---
    p = sub.add_parser("alias-list", help="List aliases (for one chat, or all)")
    p.add_argument("chat", nargs="?", default=None, help="Optional chat identifier (cache-only)")
    p.set_defaults(func=cmd_alias_list)

    # --- admins / rights: who may do what in a chat ---
    p = sub.add_parser("admins", help="List a chat's administrators and their rights")
    p.add_argument("chat", help="Group or channel")
    p.set_defaults(func=cmd_admins)

    p = sub.add_parser("rights", help="Show what one user or bot may do in a chat")
    p.add_argument("chat", help="Group or channel")
    p.add_argument("user", help="User or bot")
    p.set_defaults(func=cmd_rights)

    # --- create: new channel or group ---
    p = sub.add_parser("create", help="Create a channel or group")
    p.add_argument("title", help="Title of the new chat")
    p.add_argument("--type", choices=("channel", "supergroup", "group"), required=True,
                   help="group is a basic group, which has no individual administrator rights")
    p.add_argument("--about", help="Description (channel and supergroup)")
    p.set_defaults(func=cmd_create)

    # --- promote / demote / add: change who may do what ---
    p = sub.add_parser("promote", help="Give a user or bot exactly these administrator rights")
    p.add_argument("chat", help="Group or channel")
    p.add_argument("user", help="User or bot")
    p.add_argument("--rights", help="Comma-separated, e.g. post,edit,delete; anything not named is removed")
    p.add_argument("--title", help="Administrator title (default: keep the current one)")
    p.add_argument("--allow-add-admins", action="store_true",
                   help="Required besides naming add_admins, which lets them appoint more administrators")
    p.add_argument("--basic-admin", action="store_true",
                   help="Basic groups only: give the fixed administrator set")
    p.set_defaults(func=cmd_promote)

    p = sub.add_parser("demote", help="Take all administrator rights away")
    p.add_argument("chat", help="Group or channel")
    p.add_argument("user", help="User or bot")
    p.set_defaults(func=cmd_demote)

    p = sub.add_parser("add", help="Add a user or bot to a group or channel")
    p.add_argument("chat", help="Group or channel")
    p.add_argument("user", help="User or bot")
    p.add_argument("--history", type=int, default=0,
                   help="Basic groups only: how many earlier messages they can read (default 0)")
    p.set_defaults(func=cmd_add)

    # --- folders ---
    p = sub.add_parser("folders", help="List chat folders")
    p.set_defaults(func=cmd_folders)

    p = sub.add_parser("folder-add", help="Put chats into a folder")
    p.add_argument("folder", help="Folder title or ID")
    p.add_argument("chats", nargs="+", help="One or more chats")
    p.add_argument("--create", action="store_true", help="Create the folder if it does not exist")
    p.set_defaults(func=cmd_folder_add)

    p = sub.add_parser("folder-remove", help="Take chats out of a folder")
    p.add_argument("folder", help="Folder title or ID")
    p.add_argument("chats", nargs="+", help="One or more chats")
    p.set_defaults(func=cmd_folder_remove)

    # --- joining, leaving and moderation ---
    p = sub.add_parser("join", help="Join a public chat or one behind an invite link")
    p.add_argument("chat", help="Chat identifier")
    p.set_defaults(func=cmd_join)

    p = sub.add_parser("leave", help="Leave a group or channel")
    p.add_argument("chat", help="Chat identifier")
    p.set_defaults(func=cmd_leave)

    p = sub.add_parser("kick", help="Remove a member; they can come back")
    p.add_argument("chat", help="Group or channel")
    p.add_argument("user", help="User or bot")
    p.set_defaults(func=cmd_kick)

    p = sub.add_parser("ban", help="Remove a user and keep them out")
    p.add_argument("chat", help="Group or channel")
    p.add_argument("user", help="User or bot")
    p.add_argument("--hours", type=float, help="How long (default: for good)")
    p.set_defaults(func=cmd_ban)

    p = sub.add_parser("unban", help="Lift a ban or personal restrictions")
    p.add_argument("chat", help="Group or channel")
    p.add_argument("user", help="User or bot")
    p.set_defaults(func=cmd_unban)

    p = sub.add_parser("restrict", help="Take permissions from one supergroup member")
    p.add_argument("chat", help="Group or channel")
    p.add_argument("user", help="User or bot")
    p.add_argument("--deny", required=True, help="Comma-separated, e.g. messages,media,links")
    p.add_argument("--hours", type=float, help="How long (default: for good)")
    p.set_defaults(func=cmd_restrict)

    # --- chat settings ---
    p = sub.add_parser("chat-edit", help="Change title, description, photo or public username")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--title", help="New title")
    p.add_argument("--about", help="New description (empty text removes it)")
    p.add_argument("--photo", help="Picture file")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--username", help="Public username; anyone can then find and read the chat")
    g.add_argument("--private", action="store_true", help="Remove the public username")
    p.set_defaults(func=cmd_chat_edit)

    p = sub.add_parser("to-supergroup", help="Convert a basic group for good; its ID changes")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--confirm", action="store_true", help="Required: this cannot be undone")
    p.set_defaults(func=cmd_to_supergroup)

    p = sub.add_parser("invite-link", help="Show the invite link, or make another with --new")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--new", action="store_true", help="Make an additional link")
    p.add_argument("--title", help="Name of the new link, seen by administrators")
    p.add_argument("--hours", type=float, help="Lifetime of the new link")
    p.add_argument("--max-uses", type=int, help="How many people can use the new link")
    p.add_argument("--approval", action="store_true", help="People who use the new link need approval")
    p.set_defaults(func=cmd_invite_link)

    p = sub.add_parser("invite-revoke", help="Stop an invite link from working")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("link", help="The invite link")
    p.set_defaults(func=cmd_invite_revoke)

    # --- your own view of a chat ---
    p = sub.add_parser("mark-read", help="Mark a chat as read")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--max-id", type=int, help="Only up to this message ID")
    p.set_defaults(func=cmd_mark_read)

    p = sub.add_parser("pin", help="Pin a message")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--message-id", type=int, required=True, help="Message to pin")
    p.add_argument("--notify", action="store_true", help="Notify the members")
    p.add_argument("--only-me", action="store_true", help="Private chats: pin only on your side")
    p.set_defaults(func=cmd_pin)

    p = sub.add_parser("unpin", help="Unpin a message")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--message-id", type=int, help="Message to unpin")
    p.add_argument("--all", action="store_true", help="Unpin everything")
    p.set_defaults(func=cmd_unpin)

    p = sub.add_parser("mute", help="Mute notifications")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--hours", type=float, help="How long (default: until unmute)")
    p.set_defaults(func=cmd_mute)

    p = sub.add_parser("unmute", help="Turn notifications back on")
    p.add_argument("chat", help="Chat identifier")
    p.set_defaults(func=cmd_unmute)

    p = sub.add_parser("archive", help="Move a chat to the archive")
    p.add_argument("chat", help="Chat identifier")
    p.set_defaults(func=cmd_archive)

    p = sub.add_parser("unarchive", help="Move a chat back to the main list")
    p.add_argument("chat", help="Chat identifier")
    p.set_defaults(func=cmd_unarchive)

    # --- scheduled messages and special content ---
    p = sub.add_parser("scheduled", help="List messages waiting to be sent")
    p.add_argument("chat", help="Chat identifier")
    p.set_defaults(func=cmd_scheduled)

    p = sub.add_parser("scheduled-delete", help="Cancel scheduled messages")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--message-ids", required=True, help="Comma-separated IDs from scheduled")
    p.set_defaults(func=cmd_scheduled_delete)

    p = sub.add_parser("send-location", help="Send a point on the map")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--lat", type=float, required=True, help="Latitude")
    p.add_argument("--lon", type=float, required=True, help="Longitude")
    p.set_defaults(func=cmd_send_location)

    p = sub.add_parser("send-contact", help="Send a contact card")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--phone", required=True, help="Phone number")
    p.add_argument("--first-name", required=True, help="First name")
    p.add_argument("--last-name", default="", help="Last name")
    p.set_defaults(func=cmd_send_contact)

    p = sub.add_parser("poll", help="Send a poll")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--question", required=True, help="The question")
    p.add_argument("--option", action="append", required=True, help="One answer; repeat for each")
    p.add_argument("--multiple", action="store_true", help="Allow several answers")
    p.add_argument("--public", action="store_true", help="Show who voted for what")
    p.add_argument("--quiz", type=int, metavar="N", help="Quiz mode; option N is correct")
    p.set_defaults(func=cmd_poll)

    p = sub.add_parser("start-bot", help="Start a bot, optionally with a parameter")
    p.add_argument("bot", help="The bot")
    p.add_argument("--param", help="Text after ?start= in the bot's link")
    p.add_argument("--chat", help="Add the bot to this group and start it there")
    p.set_defaults(func=cmd_start_bot)

    # --- people and your own profile ---
    p = sub.add_parser("block", help="Block a user or bot")
    p.add_argument("user", help="User or bot")
    p.set_defaults(func=cmd_block)

    p = sub.add_parser("unblock", help="Unblock a user or bot")
    p.add_argument("user", help="User or bot")
    p.set_defaults(func=cmd_unblock)

    p = sub.add_parser("contacts", help="List your contacts")
    p.add_argument("--search", help="Filter by name, username or phone")
    p.set_defaults(func=cmd_contacts)

    p = sub.add_parser("contact-add", help="Add or rename a contact")
    p.add_argument("user", help="User or bot")
    p.add_argument("--first-name", required=True, help="First name")
    p.add_argument("--last-name", default="", help="Last name")
    p.add_argument("--share-phone", action="store_true", help="Let them see your phone number")
    p.set_defaults(func=cmd_contact_add)

    p = sub.add_parser("contact-remove", help="Remove a contact")
    p.add_argument("user", help="User or bot")
    p.set_defaults(func=cmd_contact_remove)

    p = sub.add_parser("profile", help="Show or change your own profile")
    p.add_argument("--first-name", help="New first name")
    p.add_argument("--last-name", help="New last name (empty text removes it)")
    p.add_argument("--about", help="New bio (empty text removes it)")
    p.add_argument("--photo", help="Picture file for a new profile photo")
    p.set_defaults(func=cmd_profile)

    p = sub.add_parser("download-photo", help="Download a profile photo")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--out", help="Output directory (default: the downloads folder)")
    p.set_defaults(func=cmd_download_photo)

    p = sub.add_parser("security", help="Show what can get into your account (devices, websites, bots, passkeys, 2FA)")
    p.set_defaults(func=cmd_security)

    p = sub.add_parser("transcribe", help="Turn a voice or video message into text (Telegram may use Google for it)")
    p.add_argument("chat", help="Chat identifier")
    p.add_argument("--message-id", type=int, required=True, help="ID of the voice or video message")
    p.set_defaults(func=cmd_transcribe)

    for name in ("send", "reply", "forward", "upload"):
        sub.choices[name].add_argument("--at", help="Send later, e.g. 2026-12-31T09:00 (local time)")
    # Not for upload: Telethon's send_file does not pass it on.
    for name in ("send", "reply", "forward"):
        sub.choices[name].add_argument("--repeat", choices=_REPEAT, help="With --at: send again after every such "
                                       "period (monthly is 30 days) until cancelled; needs Telegram Premium")

    for p in sub.choices.values():
        p.add_argument("--show-tokens", action="store_true", help="Print bot tokens instead of hiding them")

    return parser


def main():
    """
    Entry point. Parses CLI args, dispatches to the appropriate async handler,
    and ensures errors are reported as JSON to stderr.

    Error envelopes:
      - AmbiguousMatchError → {"error": msg, "type": ..., "query": ..., "candidates": [...]}
      - Other exceptions    → {"error": msg, "type": ...}

    Any cache warnings collected during load (corrupt-file recovery) are
    included in either envelope so they don't get silently dropped when a
    command fails.
    """
    # Owner-only permissions for everything this process creates: the
    # session file and its SQLite journal, credentials, cache, downloads.
    os.umask(0o077)
    parser = build_parser()
    args = parser.parse_args()
    global _SHOW_TOKENS
    _SHOW_TOKENS = args.show_tokens
    try:
        asyncio.run(args.func(args))
    except Exception as e:
        # Base error envelope.
        error_data = {"error": str(e), "type": type(e).__name__}

        # Structured ambiguity: surface candidates as first-class JSON
        # so agents / scripts can parse them without regex on the message.
        if isinstance(e, AmbiguousMatchError):
            error_data["query"] = e.query
            error_data["candidates"] = e.candidates

        # Preserve cache warnings (corrupt-file recovery etc.) even when
        # the command errored — users shouldn't lose that signal.
        if _CACHE.warnings:
            error_data["warnings"] = list(_CACHE.warnings)

        if not _SHOW_TOKENS:
            error_data = _hide_bot_tokens(error_data)
        print(json.dumps(error_data), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
