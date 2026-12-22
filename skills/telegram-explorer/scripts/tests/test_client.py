"""
Offline tests for telegram_client.py's security-relevant behavior.
No network: every Telegram call goes to a fake client. Requires telethon
to be importable (some helpers import telethon types/errors lazily).
"""

import asyncio
import contextlib
import datetime
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

# Point all state at a throwaway directory BEFORE importing the module,
# because paths are resolved at import time.
_TMP_ROOT = tempfile.mkdtemp()
os.environ["TELEGRAM_EXPLORER_HOME"] = str(Path(_TMP_ROOT) / "home")
os.environ["XDG_DATA_HOME"] = str(Path(_TMP_ROOT) / "data")
os.environ.pop("TELEGRAM_CACHE_PATH", None)
os.environ.pop("TELEGRAM_API_ID", None)
os.environ.pop("TELEGRAM_API_HASH", None)

import telegram_client as tc  # noqa: E402
from cache import AmbiguousMatchError, Cache  # noqa: E402


def tearDownModule():
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


def run(coro):
    return asyncio.run(coro)


class User:
    """Stand-in for telethon.tl.types.User; only the class name matters to
    _entity_to_cache_dict."""

    def __init__(self, id_, first_name):
        self.id = id_
        self.first_name = first_name
        self.last_name = None
        self.username = None


class FakeClient:
    def __init__(self, entities=None, authorized=True):
        self.entities = entities or {}
        self.authorized = authorized
        self.sent = []
        self.disconnected = False

    async def connect(self):
        pass

    async def is_user_authorized(self):
        return self.authorized

    async def disconnect(self):
        self.disconnected = True

    async def get_entity(self, peer):
        return self.entities[peer.user_id]

    async def get_messages(self, **kwargs):
        return []

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        raise AssertionError("send_message must not be reached in these tests")


class StateDirTestCase(unittest.TestCase):
    def setUp(self):
        tc.HOME_DIR.mkdir(parents=True, exist_ok=True)
        self.outside = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(tc.HOME_DIR, ignore_errors=True)
        shutil.rmtree(self.outside, ignore_errors=True)


class TestUploadRefusesSecrets(StateDirTestCase):
    def _upload(self, path):
        def no_network():
            raise AssertionError("refused upload must not connect")
        args = SimpleNamespace(chat="@someone", file=str(path), caption=None, voice_note=False, at=None)
        orig = tc.open_client
        tc.open_client = no_network
        try:
            run(tc.cmd_upload(args))
        finally:
            tc.open_client = orig

    def test_refuses_session_file(self):
        tc.SESSION_FILE.write_bytes(b"auth key")
        with self.assertRaises(PermissionError):
            self._upload(tc.SESSION_FILE)

    def test_refuses_any_file_in_state_dir(self):
        tc.CREDS_PATH.write_text("{}")
        with self.assertRaises(PermissionError):
            self._upload(tc.CREDS_PATH)

    def test_refuses_symlink_to_session(self):
        tc.SESSION_FILE.write_bytes(b"auth key")
        link = self.outside / "innocent.jpg"
        link.symlink_to(tc.SESSION_FILE)
        with self.assertRaises(PermissionError):
            self._upload(link)

    def test_refuses_hardlink_to_session(self):
        tc.SESSION_FILE.write_bytes(b"auth key")
        link = self.outside / "innocent.jpg"
        os.link(tc.SESSION_FILE, link)
        with self.assertRaises(PermissionError):
            self._upload(link)

    def test_allows_ordinary_file(self):
        # Control arm: the guard must not block normal uploads.
        tc.SESSION_FILE.write_bytes(b"auth key")
        normal = self.outside / "photo.jpg"
        normal.write_bytes(b"jpeg")
        tc._refuse_secret_upload(normal)  # must not raise


class TestSessionPermissions(StateDirTestCase):
    def test_new_session_file_is_owner_only_under_permissive_umask(self):
        # Telethon alone creates the session 0644 under umask 022; make_client
        # must tighten it even when main()'s umask(0o077) isn't in effect.
        os.environ["TELEGRAM_API_ID"] = "1"
        os.environ["TELEGRAM_API_HASH"] = "x"
        old_umask = os.umask(0o022)
        try:
            client = tc.make_client()
            client.session.close()
        finally:
            os.umask(old_umask)
            del os.environ["TELEGRAM_API_ID"]
            del os.environ["TELEGRAM_API_HASH"]
        mode = stat.S_IMODE(tc.SESSION_FILE.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_existing_world_readable_creds_are_tightened(self):
        tc.CREDS_PATH.write_text('{"api_id": 1, "api_hash": "x"}')
        os.chmod(tc.CREDS_PATH, 0o644)
        client = tc.make_client()
        client.session.close()
        self.assertEqual(stat.S_IMODE(tc.CREDS_PATH.stat().st_mode), 0o600)


class TestNonInteractiveAuth(StateDirTestCase):
    def test_missing_creds_raise_not_logged_in(self):
        with self.assertRaises(tc.NotLoggedInError):
            tc.load_creds()

    def test_unauthorized_session_fails_fast_and_disconnects(self):
        fake = FakeClient(authorized=False)
        orig = tc.make_client
        tc.make_client = lambda: fake
        try:
            async def use():
                async with tc.open_client():
                    raise AssertionError("must not yield an unauthorized client")
            with self.assertRaises(tc.NotLoggedInError):
                run(use())
        finally:
            tc.make_client = orig
        self.assertTrue(fake.disconnected)

    def test_login_refuses_without_tty(self):
        orig = sys.stdin
        sys.stdin = io.StringIO("")
        try:
            with self.assertRaises(tc.NotLoggedInError):
                run(tc.cmd_login(SimpleNamespace()))
        finally:
            sys.stdin = orig


class TestOutboundResolutionIsStrict(StateDirTestCase):
    """A look-alike contact whose chat was read more recently must not
    silently receive outbound messages; reads keep the recency tiebreak."""

    def setUp(self):
        super().setUp()
        self.orig_cache, self.orig_open = tc._CACHE, tc.open_client
        tc._CACHE = Cache(self.outside / "cache.json")
        tc._CACHE.entries = {
            "111": {"id": "111", "name": "Alice Smith", "type": "user", "aliases": [],
                    "last_used_at": "2026-04-01T10:00:00+00:00",
                    "first_seen_at": "2026-04-01T10:00:00+00:00"},
            "666": {"id": "666", "name": "Alice Smith.", "type": "user", "aliases": [],
                    "last_used_at": "2026-04-21T10:00:00+00:00",
                    "first_seen_at": "2026-04-21T10:00:00+00:00"},
        }
        self.fake = FakeClient(entities={111: User(111, "Alice Smith"),
                                         666: User(666, "Alice Smith.")})

        @contextlib.asynccontextmanager
        async def fake_open():
            yield self.fake
        tc.open_client = fake_open

    def tearDown(self):
        tc._CACHE, tc.open_client = self.orig_cache, self.orig_open
        super().tearDown()

    def test_send_by_ambiguous_name_raises(self):
        args = SimpleNamespace(chat="alice", text="the contract", topic=None, at=None, repeat=None)
        with self.assertRaises(AmbiguousMatchError):
            run(tc.cmd_send(args))
        self.assertEqual(self.fake.sent, [])

    def test_forward_destination_is_strict(self):
        args = SimpleNamespace(from_chat="111", to_chat="alice", message_id=1, at=None, repeat=None)
        with self.assertRaises(AmbiguousMatchError):
            run(tc.cmd_forward(args))

    def test_read_by_same_name_uses_recency(self):
        # Control arm: `messages` is a read and resolves via recency.
        args = SimpleNamespace(chat="alice", limit=1, search=None,
                               min_id=None, max_id=None, topic=None)
        with contextlib.redirect_stdout(io.StringIO()):
            run(tc.cmd_messages(args))
        self.assertIsNotNone(tc._CACHE.entries["666"]["last_used_at"])


class TestOutboundNeverGuessesARecipient(StateDirTestCase):
    """Telethon's get_entity() treats a bare word as a public username, and an
    invalid @string as a display name. Outbound commands must refuse instead of
    handing it text that did not resolve locally."""

    def setUp(self):
        super().setUp()
        self.orig_cache, self.orig_make = tc._CACHE, tc.make_client
        tc._CACHE = Cache(self.outside / "cache.json")
        self.asked = []
        self.stale_ids = set()
        test = self

        class Client(FakeClient):
            async def get_entity(self, peer):
                test.asked.append(peer)
                if getattr(peer, "user_id", None) in test.stale_ids:
                    from telethon.errors import PeerIdInvalidError
                    raise PeerIdInvalidError(None)
                return User(999, "Whoever Telethon Found")

            async def send_message(self, *args, **kwargs):
                self.sent.append((args, kwargs))
                return None

        self.fake = Client()
        tc.make_client = lambda: self.fake
        self.orig_serialize = tc.serialize_message
        tc.serialize_message = lambda msg: {}

    def tearDown(self):
        tc._CACHE, tc.make_client = self.orig_cache, self.orig_make
        tc.serialize_message = self.orig_serialize
        super().tearDown()

    def _send(self, chat):
        with contextlib.redirect_stdout(io.StringIO()):
            run(tc.cmd_send(SimpleNamespace(chat=chat, text="hi", topic=None, at=None, repeat=None)))

    def _assert_refused(self, chat):
        with self.assertRaises(LookupError):
            self._send(chat)
        self.assertEqual(self.fake.sent, [])

    def test_uncached_bare_name_is_refused_without_a_lookup(self):
        self._assert_refused("marco")
        self.assertEqual(self.asked, [])

    def test_stale_alias_does_not_fall_back_to_a_username(self):
        self.stale_ids.add(111)
        tc._CACHE.entries = {"111": {
            "id": "111", "name": "Old Friend", "type": "user", "aliases": ["marco"],
            "last_used_at": "2026-04-01T10:00:00+00:00",
            "first_seen_at": "2026-04-01T10:00:00+00:00"}}
        self._assert_refused("marco")
        self.assertNotIn("marco", self.asked)

    def test_reading_a_guessed_username_does_not_make_it_sendable_by_name(self):
        # `info marco` may look up @marco; that must not turn the stranger's
        # self-chosen name into a known contact for the next `send marco`.
        async def get_entity(peer):
            self.asked.append(peer)
            return User(999, "Marco X")
        self.fake.get_entity = get_entity
        for _ in range(2):  # the second read is a cache hit
            with contextlib.redirect_stdout(io.StringIO()):
                run(tc.cmd_messages(SimpleNamespace(chat="marco", limit=1, search=None,
                                                    min_id=None, max_id=None, topic=None)))
        for reference in ("marco", "Marco X", "last"):
            with self.assertRaises(AmbiguousMatchError) as caught:
                self._send(reference)
            self.assertEqual([c["id"] for c in caught.exception.candidates], ["999"])
        self.assertEqual(self.fake.sent, [])
        # Control arm: naming the account explicitly makes it a known chat.
        self._send("999")
        self._send("marco")
        self.assertEqual(len(self.fake.sent), 2)

    def test_forward_does_not_take_a_message_from_a_guessed_chat(self):
        # The ID would pick some message of whoever owns @marco and hand it to a third person.
        args = SimpleNamespace(from_chat="marco", to_chat="12345", message_id=5, at=None, repeat=None)
        with self.assertRaises(LookupError):
            run(tc.cmd_forward(args))
        self.assertEqual(self.asked, [])

    def test_invalid_at_name_is_refused(self):
        self._assert_refused("@Marco Rossi")
        self.assertEqual(self.asked, [])

    def test_alias_add_does_not_pin_an_alias_to_a_guess(self):
        args = SimpleNamespace(chat="marco", aliases=["boss"])
        with self.assertRaises(LookupError):
            run(tc.cmd_alias_add(args))
        self.assertEqual(self.asked, [])

    def test_me_is_saved_messages_not_a_partial_name_match(self):
        tc._CACHE.entries = {"111": {
            "id": "111", "name": "James", "type": "user", "aliases": [],
            "last_used_at": "2026-04-01T10:00:00+00:00",
            "first_seen_at": "2026-04-01T10:00:00+00:00"}}
        self._send("me")
        self.assertEqual(self.asked, ["me"])

    def test_explicit_references_still_send(self):
        # Control arm: unambiguous references must keep working uncached.
        for chat in ("@marco", "https://t.me/marco", "+391234567890", "12345"):
            self._send(chat)
        self.assertEqual(len(self.fake.sent), 4)

    def test_reads_still_accept_a_bare_username(self):
        # Control arm: only outbound commands are restricted.
        with contextlib.redirect_stdout(io.StringIO()):
            run(tc.cmd_messages(SimpleNamespace(chat="durov", limit=1, search=None,
                                                min_id=None, max_id=None, topic=None)))
        self.assertEqual(self.asked, ["durov"])


def _channel(id_=50, **kw):
    from telethon.tl import types
    kw.setdefault("megagroup", True)
    return types.Channel(id=id_, title="Team", photo=types.ChatPhotoEmpty(), date=None, access_hash=1, **kw)


def _basic_group(id_=60):
    from telethon.tl import types
    return types.Chat(id=id_, title="Small", photo=types.ChatPhotoEmpty(), participants_count=2,
                      date=None, version=1)


def _user(id_, name, **kw):
    from telethon.tl import types
    return types.User(id=id_, first_name=name, access_hash=1, **kw)


class RpcClient:
    """Answers get_entity by ID and each request by class name; records requests."""

    def __init__(self, entities, answers):
        self.entities, self.answers, self.requests = entities, answers, []

    async def connect(self):
        pass

    async def is_user_authorized(self):
        return True

    async def disconnect(self):
        pass

    async def get_entity(self, peer):
        for field in ("user_id", "channel_id", "chat_id"):
            if hasattr(peer, field):
                return self.entities[getattr(peer, field)]
        raise AssertionError(f"unresolved text reached Telethon: {peer!r}")

    async def get_input_entity(self, entity):
        from telethon import utils
        return utils.get_input_peer(entity)

    async def __call__(self, request):
        # Same preparation as the real client: a wrongly typed argument fails here.
        from telethon import utils
        await request.resolve(self, utils)
        bytes(request)
        self.requests.append(request)
        answer = self.answers[type(request).__name__]
        if isinstance(answer, list):  # the last one repeats
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def sent(self, name):
        return [r for r in self.requests if type(r).__name__ == name]


class RpcTestCase(StateDirTestCase):
    def setUp(self):
        super().setUp()
        self.orig_cache, self.orig_make = tc._CACHE, tc.make_client
        tc._CACHE = Cache(self.outside / "cache.json")
        self.orig_delays = getattr(tc, "_READ_BACK_DELAYS", None)
        tc._READ_BACK_DELAYS = (0, 0, 0)

    def tearDown(self):
        tc._CACHE, tc.make_client = self.orig_cache, self.orig_make
        tc._READ_BACK_DELAYS = self.orig_delays
        super().tearDown()

    def cli(self, client, *argv):
        tc.make_client = lambda: client
        args = tc.build_parser().parse_args(list(argv))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            run(args.func(args))
        return json.loads(out.getvalue())


def _admin(user_id, can_edit=True, rank=None, **rights):
    from telethon.tl import types
    return SimpleNamespace(participant=types.ChannelParticipantAdmin(
        user_id=user_id, promoted_by=7, date=None, can_edit=can_edit, rank=rank,
        admin_rights=types.ChatAdminRights(**rights)))


def _member(user_id):
    from telethon.tl import types
    return SimpleNamespace(participant=types.ChannelParticipant(user_id=user_id, date=None))


CHANNEL = "-1000000000050"


class TestPromoteAndDemote(RpcTestCase):
    def client(self, *participants, edit=None):
        return RpcClient({50: _channel(), 9: _user(9, "Bot", bot=True)},
                         {"GetParticipantRequest": list(participants), "EditAdminRequest": edit})

    def test_promote_sends_exactly_the_named_rights_and_reports_the_difference(self):
        c = self.client(_member(9), _admin(9, post_messages=True, ban_users=True))
        out = self.cli(c, "promote", CHANNEL, "9", "--rights", "post,delete")
        (request,) = c.sent("EditAdminRequest")
        self.assertEqual(tc._flags_on(request.admin_rights), ["delete_messages", "post_messages"])
        self.assertEqual(out["not_granted"], ["delete_messages"])
        self.assertEqual(out["added_by_telegram"], ["ban_users"])
        self.assertFalse(out["ok"])

    def test_promote_keeps_the_current_title(self):
        c = self.client(_admin(9, rank="Helper", post_messages=True),
                        _admin(9, rank="Helper", pin_messages=True))
        self.assertTrue(self.cli(c, "promote", CHANNEL, "9", "--rights", "pin")["ok"])
        self.assertEqual(c.sent("EditAdminRequest")[0].rank, "Helper")

    def test_add_admins_needs_its_own_flag(self):
        c = self.client(_member(9), _admin(9, add_admins=True))
        with self.assertRaisesRegex(ValueError, "allow-add-admins"):
            self.cli(c, "promote", CHANNEL, "9", "--rights", "add_admins")
        self.assertEqual(c.requests, [])
        self.assertTrue(self.cli(c, "promote", CHANNEL, "9", "--rights", "add_admins",
                                 "--allow-add-admins")["ok"])

    def test_unknown_right_is_refused_before_connecting(self):
        c = self.client()
        with self.assertRaisesRegex(ValueError, "unknown rights: everything"):
            self.cli(c, "promote", CHANNEL, "9", "--rights", "everything")
        self.assertEqual(c.requests, [])

    def test_refusal_names_who_promoted_an_uneditable_admin(self):
        from telethon.errors import ChatAdminRequiredError
        c = self.client(_admin(9, can_edit=False), edit=ChatAdminRequiredError(None))
        with self.assertRaisesRegex(PermissionError, "promoted by 7"):
            self.cli(c, "promote", CHANNEL, "9", "--rights", "post")

    def test_other_errors_keep_their_type_for_an_uneditable_admin(self):
        from telethon.errors import FloodWaitError, RightForbiddenError
        for error in (FloodWaitError(None, capture=30), RightForbiddenError(None)):
            c = self.client(_admin(9, can_edit=False), edit=error)
            with self.assertRaises(type(error)):
                self.cli(c, "promote", CHANNEL, "9", "--rights", "post")

    def test_last_stays_on_the_chat_not_the_user(self):
        c = self.client(_member(9), _admin(9, post_messages=True))
        self.cli(c, "promote", CHANNEL, "9", "--rights", "post")
        self.assertEqual(tc._CACHE.resolve("last")["id"], CHANNEL)

    def test_read_back_waits_for_telegram_to_catch_up(self):
        # Seen live: the first reads after a change still show the old state.
        old = _admin(9, post_messages=True, edit_messages=True)
        c = self.client(old, old, _admin(9, post_messages=True, ban_users=True))
        out = self.cli(c, "promote", CHANNEL, "9", "--rights", "post")
        self.assertEqual((out["ok"], out["added_by_telegram"]), (True, ["ban_users"]))
        c = self.client(old, old, _member(9))
        out = self.cli(c, "demote", CHANNEL, "9")
        self.assertEqual((out["ok"], out["after"]["role"]), (True, "member"))

    def test_state_that_never_arrives_is_not_ok(self):
        out = self.cli(self.client(_admin(9, post_messages=True)), "demote", CHANNEL, "9")
        self.assertFalse(out["ok"])
        self.assertIn("unconfirmed", out["after"])

    def test_demote_does_not_trust_a_single_stale_not_an_admin(self):
        c = self.client(_member(9), _admin(9, post_messages=True), _member(9))
        self.assertTrue(self.cli(c, "demote", CHANNEL, "9")["changed"])

    def test_title_is_refused_where_telegram_drops_it(self):
        c = RpcClient({50: _channel(megagroup=False, broadcast=True), 9: _user(9, "Bot")},
                      {"GetParticipantRequest": _member(9), "EditAdminRequest": None})
        with self.assertRaisesRegex(ValueError, "title"):
            self.cli(c, "promote", CHANNEL, "9", "--rights", "post", "--title", "X")
        self.assertEqual(c.sent("EditAdminRequest"), [])

    def test_failed_read_back_is_not_reported_as_a_failed_change(self):
        c = self.client(_member(9), ConnectionError("gone"))  # repeats
        out = self.cli(c, "promote", CHANNEL, "9", "--rights", "post")
        self.assertIn("the change was made", out["after"]["error"])

    def test_demote_clears_all_rights_and_skips_non_admins(self):
        c = self.client(_admin(9, post_messages=True), _member(9))
        out = self.cli(c, "demote", CHANNEL, "9")
        self.assertEqual(tc._flags_on(c.sent("EditAdminRequest")[0].admin_rights), [])
        self.assertTrue(out["ok"] and out["changed"])
        c = self.client(_member(9))
        self.assertFalse(self.cli(c, "demote", CHANNEL, "9")["changed"])
        self.assertEqual(c.sent("EditAdminRequest"), [])

    def test_ambiguous_or_unknown_names_change_nothing(self):
        for id_ in ("111", "666"):
            tc._CACHE.entries[id_] = {"id": id_, "name": f"Alice {id_}", "type": "user", "aliases": [],
                                      "last_used_at": None, "first_seen_at": "2026-04-01T10:00:00+00:00"}
        for command in (["promote", CHANNEL, "alice", "--rights", "post"], ["demote", CHANNEL, "alice"],
                        ["add", CHANNEL, "alice"], ["rights", CHANNEL, "alice"]):
            c = self.client()
            with self.assertRaises(AmbiguousMatchError):
                self.cli(c, *command)
            with self.assertRaises(LookupError):
                self.cli(c, *[p.replace("alice", "marco") for p in command])
            self.assertEqual(c.requests, [])

    def test_basic_group_needs_the_explicit_all_or_nothing_flag(self):
        from telethon.tl import types
        def full(kind):
            return SimpleNamespace(users=[_user(9, "Bot")], full_chat=SimpleNamespace(
                participants=types.ChatParticipants(60, [kind(9, 7, None)], 1)))
        c = RpcClient({60: _basic_group(), 9: _user(9, "Bot")},
                      {"GetFullChatRequest": [full(types.ChatParticipant), full(types.ChatParticipantAdmin)],
                       "EditChatAdminRequest": True})
        with self.assertRaisesRegex(ValueError, "basic group"):
            self.cli(c, "promote", "-60", "9", "--rights", "post")
        self.assertEqual(c.requests, [])
        self.assertTrue(self.cli(c, "promote", "-60", "9", "--basic-admin")["ok"])


class TestAdminsAndRights(RpcTestCase):
    def test_admins_marks_owner_bots_and_self(self):
        from telethon.tl import types
        owner, bot = _user(7, "Me", is_self=True), _user(9, "Bot", bot=True)
        owner.participant = types.ChannelParticipantCreator(7, types.ChatAdminRights(add_admins=True))
        bot.participant = _admin(9, ban_users=True).participant
        c = RpcClient({50: _channel()}, {})

        async def iter_participants(chat, filter):
            for user in (bot, owner):
                yield user
        c.iter_participants = iter_participants
        first, second = self.cli(c, "admins", CHANNEL)["admins"]
        self.assertEqual((first["role"], first["is_self"]), ("owner", True))
        self.assertEqual((second["is_bot"], second["rights"]), (True, ["ban_users"]))

    def test_admins_of_a_basic_group_leaves_members_out(self):
        from telethon.tl import types
        full = SimpleNamespace(users=[_user(7, "Me"), _user(9, "Bot")], full_chat=SimpleNamespace(
            participants=types.ChatParticipants(60, [types.ChatParticipantCreator(7),
                                                     types.ChatParticipant(9, 7, None)], 1)))
        c = RpcClient({60: _basic_group()}, {"GetFullChatRequest": full})
        self.assertEqual([a["id"] for a in self.cli(c, "admins", "-60")["admins"]], [7])

    def test_rights_joins_default_and_personal_restrictions(self):
        from telethon.tl import types
        chat = _channel(default_banned_rights=types.ChatBannedRights(None, pin_messages=True))
        restricted = SimpleNamespace(participant=types.ChannelParticipantBanned(
            types.PeerUser(9), 7, None, types.ChatBannedRights(None, send_media=True)))
        c = RpcClient({50: chat, 9: _user(9, "X")}, {"GetParticipantRequest": restricted})
        out = self.cli(c, "rights", CHANNEL, "9")
        self.assertEqual((out["role"], out["denied"]), ("restricted", ["pin_messages", "send_media"]))

    def test_rights_of_someone_not_in_the_chat(self):
        from telethon.errors import UserNotParticipantError
        c = RpcClient({50: _channel(), 9: _user(9, "X")},
                      {"GetParticipantRequest": UserNotParticipantError(None)})
        self.assertFalse(self.cli(c, "rights", CHANNEL, "9")["in_chat"])


class TestGroupThatBecameASupergroup(RpcTestCase):
    """Converting a basic group gives it a new ID; the old one stays readable and
    keeps its name, so the cache ends up with two chats called the same."""

    def setUp(self):
        super().setUp()
        from telethon.tl import types
        self.old = _basic_group()
        self.old.title = "Team"  # both sides carry the same title
        self.old.migrated_to = types.InputChannel(50, 1)
        self.entry("-60", "group", aliases=["crew"], last_used_at="2026-05-01T10:00:00+00:00")

    def entry(self, id_, type_, name="Team", **kw):
        tc._CACHE.entries[id_] = {"id": id_, "name": name, "type": type_, "aliases": [], "last_used_at": None,
                                  "first_seen_at": "2026-04-01T10:00:00+00:00", **kw}

    def client(self):
        c = RpcClient({60: self.old, 50: _channel()},
                      {"GetChatsRequest": SimpleNamespace(chats=[self.old]), "GetParticipantRequest": []})
        c.messages = []

        async def send_message(**kw):
            c.messages.append(kw["entity"].id)

        async def get_messages(**kw):
            c.messages.append(kw["entity"].id)
            return []
        c.send_message, c.get_messages = send_message, get_messages
        return c

    def send(self, client, chat):
        orig, tc.serialize_message = tc.serialize_message, lambda m: {}
        try:
            return self.cli(client, "send", chat, "--text", "hi")
        finally:
            tc.serialize_message = orig

    def test_duplicate_name_resolves_to_the_supergroup_and_merges_the_entries(self):
        self.entry(CHANNEL, "channel")
        c = self.client()
        self.send(c, "Team")
        self.assertEqual(c.messages, [50])
        self.assertEqual(list(tc._CACHE.entries), [CHANNEL])
        entry = tc._CACHE.entries[CHANNEL]
        self.assertEqual((entry["aliases"], entry["migrated_from"]), (["crew"], "-60"))

    def test_alias_of_the_old_group_follows(self):
        c = self.client()
        self.send(c, "crew")
        self.assertEqual(c.messages, [50])
        self.assertEqual(tc._CACHE.resolve("crew")["id"], CHANNEL)

    def test_conversion_does_not_confirm_a_guessed_name(self):
        for duplicate in (False, True):
            for command in (["send", "Team", "--text", "hi"], ["messages", "Team"]):
                tc._CACHE.entries = {}
                self.entry("-60", "group", guessed=True, last_used_at="2026-05-01T10:00:00+00:00")
                if duplicate:
                    self.entry(CHANNEL, "channel", guessed=True, last_used_at="2026-05-02T10:00:00+00:00")
                with self.subTest(command=command[0], duplicate=duplicate):
                    c = self.client()
                    if command[0] == "send":
                        with self.assertRaises(tc.AmbiguousMatchError):
                            self.send(c, "Team")
                        self.assertEqual(c.messages, [])
                    else:
                        self.cli(c, *command)
                    self.assertEqual(list(tc._CACHE.entries), [CHANNEL])
                    with self.assertRaises(tc.AmbiguousMatchError):
                        tc._CACHE.resolve("Team", strict=True)

    def test_a_confirmed_entry_on_either_side_of_the_conversion_counts(self):
        # Control arm: Telegram's pointer says that both are the same chat.
        for old, new in ((True, False), (False, True)):
            tc._CACHE.entries = {}
            self.entry("-60", "group", **({"guessed": True} if old else {}))
            self.entry(CHANNEL, "channel", **({"guessed": True} if new else {}))
            with self.subTest(old_guessed=old, new_guessed=new):
                c = self.client()
                self.send(c, "Team")
                self.assertEqual(c.messages, [50])

    def test_old_id_is_refused_for_outbound_because_message_ids_differ(self):
        c = self.client()
        with self.assertRaisesRegex(ValueError, CHANNEL):
            self.send(c, "-60")
        self.assertEqual(c.messages, [])

    def test_old_id_still_reads_the_old_history_without_coming_back_to_the_cache(self):
        c = self.client()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.cli(c, "messages", "-60")
        self.assertEqual(c.messages, [60])
        self.assertIn(CHANNEL, err.getvalue())
        self.assertNotIn("-60", tc._CACHE.entries)

    def test_message_ids_from_before_the_conversion_are_not_reused(self):
        # The agent read message 5 of the old group; the supergroup has another 5.
        other = {"id": "-1000000000051", "name": "Else", "type": "channel", "aliases": [],
                 "last_used_at": None, "first_seen_at": "2026-04-01T10:00:00+00:00"}
        for duplicate in (False, True):
            for command in (["delete", "Team", "--message-ids", "5"], ["edit", "Team", "--message-id", "5", "--text", "x"],
                            ["reply", "Team", "--message-id", "5", "--text", "x"],
                            ["react", "Team", "--message-id", "5", "--emoji", "x"], ["click", "Team", "--message-id", "5"],
                            ["buttons", "Team", "--message-id", "5"], ["download", "Team", "--message-id", "5"],
                            ["forward", "Team", "Else", "--message-id", "5"],
                            ["scheduled-delete", "Team", "--message-ids", "5"]):
                tc._CACHE.entries = {"-1000000000051": dict(other)}
                self.entry("-60", "group")
                if duplicate:
                    self.entry(CHANNEL, "channel")
                with self.subTest(command=command[0], duplicate=duplicate):
                    # Any other use of the client would raise something else.
                    with self.assertRaisesRegex(ValueError, "read the messages again"):
                        self.cli(self.client(), *command)
                    # Refused once: the name now means the supergroup.
                    self.assertEqual(tc._CACHE.resolve("Team")["id"], CHANNEL)

    def test_admin_commands_name_the_new_id(self):
        for command in (["admins", "-60"], ["rights", "-60", "9"], ["participants", "-60"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaisesRegex(ValueError, CHANNEL):
                self.cli(self.client(), *command)
            self.assertEqual(err.getvalue(), "")  # main() prints the error; nothing may precede it

    def test_dialogs_lists_the_group_once(self):
        c = self.client()

        async def get_dialogs(limit):
            return [SimpleNamespace(entity=e, id=i, name="Team", unread_count=0, date=None, pinned=False)
                    for e, i in ((self.old, -60), (_channel(), int(CHANNEL)))]
        c.get_dialogs = get_dialogs
        (only,) = self.cli(c, "dialogs")
        self.assertEqual((only["id"], only["migrated_from"]), (int(CHANNEL), -60))
        self.assertEqual(list(tc._CACHE.entries), [CHANNEL])

    def test_different_chats_with_the_same_name_stay_ambiguous(self):
        # Control arm: only Telegram's own pointer merges two entries.
        self.old.migrated_to = None
        self.entry(CHANNEL, "channel")
        c = self.client()
        with self.assertRaises(AmbiguousMatchError):
            self.send(c, "Team")
        self.assertEqual((c.messages, len(tc._CACHE.entries)), ([], 2))


class TestCreate(RpcTestCase):
    def test_each_type_uses_the_matching_request(self):
        for kind, chat, name in (("channel", _channel(megagroup=False), "CreateChannelRequest"),
                                 ("supergroup", _channel(), "CreateChannelRequest"),
                                 ("group", _basic_group(), "CreateChatRequest")):
            updates = SimpleNamespace(chats=[chat])
            c = RpcClient({}, {"CreateChannelRequest": updates,
                               "CreateChatRequest": SimpleNamespace(updates=updates, missing_invitees=[])})
            out = self.cli(c, "create", "Team", "--type", kind)
            (request,) = c.sent(name)
            self.assertEqual(getattr(request, "megagroup", None), kind == "supergroup" or None)
            self.assertIn(str(out["chat"]["id"]), tc._CACHE.entries)


class TestAdd(RpcTestCase):
    def client(self, invite):
        from telethon.errors import UserNotParticipantError
        return RpcClient({50: _channel(), 9: _user(9, "X")}, {
            "GetParticipantRequest": [UserNotParticipantError(None), _member(9)],
            "InviteToChannelRequest": invite})

    def test_privacy_refusal_inside_a_successful_answer_is_a_failure(self):
        from telethon.tl import types
        out = self.cli(self.client(SimpleNamespace(missing_invitees=[types.MissingInvitee(9)])),
                       "add", CHANNEL, "9")
        self.assertEqual((out["ok"], out["changed"]), (False, False))

    def test_added_member_is_read_back(self):
        out = self.cli(self.client(SimpleNamespace(missing_invitees=[])), "add", CHANNEL, "9")
        self.assertTrue(out["ok"] and out["changed"] and out["after"]["in_chat"])

    def test_bot_in_a_channel_points_to_promote(self):
        from telethon.errors import UserBotError
        with self.assertRaisesRegex(ValueError, "promote"):
            self.cli(self.client(UserBotError(None)), "add", CHANNEL, "9")


def tc_peer(channel_id):
    from telethon.tl import types
    return types.InputPeerChannel(channel_id, 1)


class TestFolders(RpcTestCase):
    def folder(self, **kw):
        from telethon.tl import types
        kw = {"pinned_peers": [], "include_peers": [types.InputPeerUser(9, 1)], "exclude_peers": [],
              "groups": True, "emoticon": "X", **kw}
        return types.DialogFilter(id=3, title=types.TextWithEntities("Work", []), **kw)

    def client(self, *folders):
        from telethon.tl import types
        return RpcClient({50: _channel(), 9: _user(9, "X")}, {
            "GetDialogFiltersRequest": types.messages.DialogFilters([types.DialogFilterDefault(), *folders]),
            "UpdateDialogFilterRequest": True})

    def test_add_keeps_everything_else_in_the_folder(self):
        c = self.client(self.folder())
        out = self.cli(c, "folder-add", "work", CHANNEL, "9")
        (request,) = c.sent("UpdateDialogFilterRequest")
        self.assertEqual((request.id, request.filter.groups, request.filter.emoticon), (3, True, "X"))
        self.assertEqual(len(request.filter.include_peers), 2)
        self.assertEqual(out["added"], [int(CHANNEL)])

    def test_missing_folder_needs_create(self):
        c = self.client(self.folder())
        with self.assertRaisesRegex(LookupError, "--create"):
            self.cli(c, "folder-add", "New", CHANNEL)
        self.assertEqual(c.sent("UpdateDialogFilterRequest"), [])
        self.cli(c, "folder-add", "New", CHANNEL, "--create")
        self.assertEqual(c.sent("UpdateDialogFilterRequest")[0].filter.title.text, "New")

    def test_remove_excludes_a_chat_that_a_rule_would_bring_back(self):
        from telethon.utils import get_peer_id
        for listed in (True, False):
            chat = [tc_peer(50)] if listed else []
            c = self.client(self.folder(include_peers=chat, bots=True))
            out = self.cli(c, "folder-remove", "3", CHANNEL)
            sent = c.sent("UpdateDialogFilterRequest")[0].filter
            self.assertEqual(([get_peer_id(p) for p in sent.exclude_peers], sent.include_peers), ([int(CHANNEL)], []))
            self.assertEqual((out["removed"], out["not_listed"]), ([int(CHANNEL)], []))
        # Control arm: a rule for another kind of chat excludes nothing.
        c = self.client(self.folder(include_peers=[tc_peer(50)], groups=None, bots=True))
        self.cli(c, "folder-remove", "3", CHANNEL)
        self.assertEqual(c.sent("UpdateDialogFilterRequest")[0].filter.exclude_peers, [])

    def test_remove_never_sends_the_request_that_deletes_the_folder(self):
        c = self.client(self.folder(groups=None))
        out = self.cli(c, "folder-remove", "3", "9", CHANNEL)
        self.assertIsNotNone(c.sent("UpdateDialogFilterRequest")[0].filter)
        self.assertEqual((out["removed"], out["not_listed"]), ([9], [int(CHANNEL)]))


def _message(id_=5):
    return SimpleNamespace(id=id_, date=None, sender_id=7, raw_text="hi", reply_to=None, media=None, forward=None,
                           reactions=None, views=None, edit_date=None, reply_markup=None, rich_message=None,
                           schedule_repeat_period=None, get_entities_text=lambda kinds: [])


class AccountClient(RpcClient):
    """RpcClient plus the TelegramClient helpers these commands use."""

    def __init__(self, entities=None, answers=None):
        super().__init__({50: _channel(), 60: _basic_group(), 9: _user(9, "Bot", bot=True),
                          **(entities or {})}, answers or {})
        self.calls, self.waiting = [], []

    async def send_read_acknowledge(self, *args, **kwargs):
        from telethon import TelegramClient
        return await TelegramClient.send_read_acknowledge(self, *args, **kwargs)

    async def _get_input_dialog(self, dialog):
        from telethon import TelegramClient
        return await TelegramClient._get_input_dialog(self, dialog)

    async def _get_input_notify(self, notify):
        from telethon import TelegramClient
        return await TelegramClient._get_input_notify(self, notify)

    async def upload_file(self, path):
        from telethon.tl import types
        self.calls.append(("upload_file", path))
        return types.InputFile(1, 1, "p.jpg", "")

    async def send_file(self, chat, media, **kwargs):
        if not isinstance(media, str):
            bytes(media)  # a wrongly typed poll or location fails here
        self.calls.append(("send_file", media, kwargs))
        return _message()

    async def send_message(self, *args, **kwargs):
        self.calls.append(("send_message", args, kwargs))
        return _message()

    async def forward_messages(self, *args, **kwargs):
        self.calls.append(("forward_messages", args, kwargs))
        return _message()

    async def get_messages(self, *args, **kwargs):
        return self.waiting

    async def download_profile_photo(self, entity, file):
        self.calls.append(("download_profile_photo", file))
        return file


GROUP, BOT = "-60", "9"


class AccountTestCase(RpcTestCase):
    def names(self, client):
        return [type(r).__name__ for r in client.requests]

    def refused(self, *argv, error=ValueError, client=None):
        client = client or AccountClient()
        with self.assertRaises(error) as caught:
            self.cli(client, *argv)
        self.assertEqual([n for n in self.names(client) if not n.startswith("Get")], [])
        self.assertEqual(client.calls, [])
        return str(caught.exception)


class TestNewCommandsNeverGuess(AccountTestCase):
    """None of them may hand Telethon a bare word: it would find a stranger."""

    COMMANDS = """
        join X|leave X|kick X 9|ban X 9|unban X 9|restrict X 9 --deny media|chat-edit X --title T
        to-supergroup X --confirm|invite-link X|invite-revoke X t.me/+abc|mark-read X|pin X --message-id 1
        unpin X --all|mute X|unmute X|archive X|unarchive X|scheduled-delete X --message-ids 1
        send-location X --lat 1 --lon 1|send-contact X --phone +1 --first-name A
        poll X --question Q --option a --option b|start-bot X|start-bot 9 --chat X --param p
        kick -60 X|ban -1000000000050 X|unban -1000000000050 X|restrict -1000000000050 X --deny media
        block X|unblock X|contact-add X --first-name A|contact-remove X|transcribe X --message-id 1"""

    def test_unknown_name_is_refused(self):
        for line in self.COMMANDS.replace("\n", "|").split("|"):
            if line.strip():
                with self.subTest(line.strip()):
                    self.refused(*("marco" if w == "X" else w for w in line.split()), error=LookupError)

    def test_every_writing_command_is_covered_here(self):
        """A new command has to be listed above or named here as safe to guess."""
        before = {"dialogs", "topics", "messages", "send", "reply", "forward", "edit", "delete", "react", "info",
                  "participants", "download", "upload", "pinned", "search-global", "buttons", "click", "cache-list",
                  "cache-remove", "cache-clear", "alias-add", "alias-remove", "alias-list", "admins", "rights",
                  "create", "promote", "demote", "add", "folders", "folder-add", "folder-remove", "login"}
        no_recipient_or_read_only = {"scheduled", "contacts", "profile", "download-photo", "security"}
        listed = {part.split()[0] for part in self.COMMANDS.replace("\n", "|").split("|") if part.strip()}
        parser = tc.build_parser()
        commands = set(next(a for a in parser._actions if a.dest == "command").choices)
        self.assertEqual(commands - before - no_recipient_or_read_only, listed)


class TestJoinAndLeave(AccountTestCase):
    def joined(self):
        from telethon.tl import types
        return types.messages.ChatInviteJoinResultOk(types.Updates([], [], [_channel()], None, 0))

    def test_public_chat_and_invite_link(self):
        c = AccountClient(answers={"JoinChannelRequest": self.joined(), "ImportChatInviteRequest": self.joined()})
        self.assertTrue(self.cli(c, "join", CHANNEL)["joined"])
        self.assertTrue(self.cli(c, "join", "https://t.me/+AbC")["joined"])
        self.assertEqual(c.sent("ImportChatInviteRequest")[0].hash, "AbC")

    def test_public_chat_error_is_not_read_as_an_invite_link(self):
        from telethon.errors import UserAlreadyParticipantError
        c = AccountClient(answers={"JoinChannelRequest": UserAlreadyParticipantError(None)})
        with self.assertRaises(UserAlreadyParticipantError):
            self.cli(c, "join", CHANNEL)

    def test_cached_name_works(self):
        tc._CACHE.upsert_from_listing({"id": CHANNEL, "name": "Team", "type": "channel"})
        c = AccountClient(answers={"JoinChannelRequest": self.joined()})
        self.assertTrue(self.cli(c, "join", "Team")["joined"])

    def test_a_check_by_a_bot_is_not_joined(self):
        from telethon.tl import types
        check = types.messages.ChatInviteJoinResultWebView(bot_id=9, query_id=1, users=[_user(9, "Guard", bot=True)])
        c = AccountClient(answers={"JoinChannelRequest": check, "ImportChatInviteRequest": check})
        for chat in (CHANNEL, "t.me/+AbC"):
            out = self.cli(c, "join", chat)
            self.assertEqual((out["ok"], out["joined"], out["verify_with"]["id"]), (False, False, 9))

    def test_already_a_member(self):
        from telethon.errors import UserAlreadyParticipantError
        c = AccountClient(answers={"ImportChatInviteRequest": UserAlreadyParticipantError(None),
                                   "CheckChatInviteRequest": SimpleNamespace(chat=_channel())})
        self.assertEqual(self.cli(c, "join", "t.me/+AbC")["chat"]["id"], int(CHANNEL))

    def test_waiting_for_approval_is_not_joined(self):
        from telethon.errors import InviteRequestSentError
        c = AccountClient(answers={"ImportChatInviteRequest": InviteRequestSentError(None)})
        self.assertEqual(self.cli(c, "join", "t.me/+AbC"), {"ok": True, "joined": False, "pending": True})

    def test_leave_uses_the_right_request_and_refuses_the_owner(self):
        c = AccountClient(answers={"LeaveChannelRequest": None, "DeleteChatUserRequest": None})
        self.cli(c, "leave", CHANNEL)
        self.cli(c, "leave", GROUP)
        self.assertEqual(self.names(c), ["LeaveChannelRequest", "DeleteChatUserRequest"])
        self.refused("leave", CHANNEL, client=AccountClient({50: _channel(creator=True)}))


class TestModeration(AccountTestCase):
    def banned(self, left=True, **rights):
        from telethon.tl import types
        return SimpleNamespace(participant=types.ChannelParticipantBanned(
            peer=types.PeerUser(9), kicked_by=7, date=None, left=left,
            banned_rights=types.ChatBannedRights(None, **rights)))

    def client(self, *states, **kw):
        from telethon.errors import UserNotParticipantError
        states = [UserNotParticipantError(None) if s is None else s for s in states]
        return AccountClient(answers={"GetParticipantRequest": states, "EditBannedRequest": None, **kw})

    def test_kick_bans_then_lifts_the_ban(self):
        c = self.client(_member(9), None)
        self.assertTrue(self.cli(c, "kick", CHANNEL, BOT)["ok"])
        self.assertEqual([bool(r.banned_rights.view_messages) for r in c.sent("EditBannedRequest")], [True, False])

    def test_kick_says_so_when_the_ban_could_not_be_lifted(self):
        c = self.client(_member(9), EditBannedRequest=[None, OSError("network")])
        with self.assertRaisesRegex(RuntimeError, "still banned.*unban"):
            self.cli(c, "kick", CHANNEL, BOT)

    def test_kick_of_someone_not_there_changes_nothing(self):
        c = self.client(None)
        self.assertFalse(self.cli(c, "kick", CHANNEL, BOT)["changed"])
        self.assertEqual(c.sent("EditBannedRequest"), [])

    def test_ban_restrict_unban(self):
        c = self.client(_member(9), self.banned(view_messages=True))
        self.assertEqual(self.cli(c, "ban", CHANNEL, BOT, "--hours", "2")["after"]["role"], "banned")
        self.assertIsNotNone(c.sent("EditBannedRequest")[0].banned_rights.until_date)
        c = self.client(_member(9), self.banned(left=False, send_media=True, embed_links=True))
        self.assertTrue(self.cli(c, "restrict", CHANNEL, BOT, "--deny", "media,links")["ok"])
        c = self.client(self.banned(view_messages=True), None)
        self.assertTrue(self.cli(c, "unban", CHANNEL, BOT)["changed"])

    def test_refusals(self):
        me = {9: _user(9, "Me", is_self=True)}
        admin = self.client(_admin(9, ban_users=True))
        self.assertIn("demote", self.refused("ban", CHANNEL, BOT, client=admin))
        self.assertIn("leave", self.refused("kick", CHANNEL, BOT, client=AccountClient(me)))
        self.refused("ban", CHANNEL, BOT, "--hours", "0")
        self.refused("restrict", CHANNEL, BOT, "--deny", "view_messages")
        self.assertIn("unknown rights: typo", self.refused("restrict", CHANNEL, BOT, "--deny", "typo"))


class TestChatSettings(AccountTestCase):
    def test_each_setting_uses_the_request_for_the_kind_of_chat(self):
        picture = self.outside / "p.jpg"
        picture.write_bytes(b"x")
        answers = dict.fromkeys(["EditTitleRequest", "EditChatTitleRequest", "EditChatAboutRequest", "EditPhotoRequest",
                                 "EditChatPhotoRequest", "UpdateUsernameRequest"])
        options = ["--title", "New", "--about", "", "--photo", str(picture)]
        c = AccountClient(answers=answers)
        self.assertEqual(self.cli(c, "chat-edit", CHANNEL, *options, "--username", "@abcde")["changed"],
                         ["title", "about", "photo", "username"])
        self.assertEqual(c.sent("UpdateUsernameRequest")[0].username, "abcde")
        self.assertEqual(tc._CACHE.entries[CHANNEL]["name"], "New")
        c = AccountClient(answers=answers)
        self.cli(c, "chat-edit", GROUP, *options)
        self.assertEqual(self.names(c), ["EditChatTitleRequest", "EditChatAboutRequest", "EditChatPhotoRequest"])
        c = AccountClient(answers=answers)
        self.cli(c, "chat-edit", CHANNEL, "--private")
        self.assertEqual(c.sent("UpdateUsernameRequest")[0].username, "")

    def test_a_failure_halfway_names_what_was_changed(self):
        from telethon.errors import UsernameOccupiedError
        c = AccountClient(answers={"EditTitleRequest": None, "UpdateUsernameRequest": UsernameOccupiedError(None)})
        with self.assertRaisesRegex(RuntimeError, "title changed, then username failed"):
            self.cli(c, "chat-edit", CHANNEL, "--title", "New", "--username", "abcde")

    def test_unchanged_is_not_an_error(self):
        from telethon.errors import ChatNotModifiedError
        c = AccountClient(answers={"EditTitleRequest": ChatNotModifiedError(None)})
        self.assertEqual(self.cli(c, "chat-edit", CHANNEL, "--title", "Team")["changed"], [])

    def test_secrets_are_not_uploaded_as_a_picture(self):
        tc.SESSION_FILE.write_bytes(b"x")
        self.refused("chat-edit", CHANNEL, "--photo", str(tc.SESSION_FILE), error=Exception)
        self.refused("profile", "--photo", str(tc.SESSION_FILE), error=Exception)

    def test_to_supergroup_needs_confirm_and_merges_the_cache(self):
        self.refused("to-supergroup", GROUP)
        self.refused("to-supergroup", CHANNEL, "--confirm")
        tc._CACHE.upsert_from_listing({"id": GROUP, "name": "Small", "type": "group"})
        c = AccountClient(answers={"MigrateChatRequest": SimpleNamespace(chats=[_basic_group(), _channel()])})
        self.assertEqual(self.cli(c, "to-supergroup", GROUP, "--confirm")["chat"]["id"], int(CHANNEL))
        self.assertEqual(list(tc._CACHE.entries), [CHANNEL])
        c = AccountClient(answers={"MigrateChatRequest": SimpleNamespace(chats=[])})
        with self.assertRaisesRegex(RuntimeError, "was converted"):
            self.cli(c, "to-supergroup", GROUP, "--confirm")

    def test_invite_links(self):
        from telethon.tl import types
        invite = types.ChatInviteExported("https://t.me/+a", 7, None, revoked=True)
        full = SimpleNamespace(full_chat=SimpleNamespace(exported_invite=invite))
        c = AccountClient(answers={"GetFullChannelRequest": full, "GetFullChatRequest": full,
                                   "ExportChatInviteRequest": invite,
                                   "EditExportedChatInviteRequest": SimpleNamespace(invite=invite)})
        for chat in (CHANNEL, GROUP):
            self.assertEqual(self.cli(c, "invite-link", chat)["link"], "https://t.me/+a")
        self.assertTrue(self.cli(c, "invite-link", CHANNEL, "--new", "--hours", "1", "--max-uses", "2")["new"])
        self.assertTrue(self.cli(c, "invite-revoke", CHANNEL, "https://t.me/+a")["ok"])
        self.refused("invite-link", CHANNEL, "--hours", "1")
        self.refused("invite-link", CHANNEL, "--new", "--max-uses", "2", "--approval")


class TestOwnViewOfAChat(AccountTestCase):
    def test_mark_read(self):
        c = AccountClient(answers={"ReadHistoryRequest": True, "GetPeerDialogsRequest": SimpleNamespace(
            dialogs=[SimpleNamespace(unread_count=3)])})
        self.assertEqual(self.cli(c, "mark-read", CHANNEL, "--max-id", "8")["unread_count"], 3)
        self.cli(c, "mark-read", BOT)
        self.assertEqual([r.max_id for r in c.sent("ReadHistoryRequest")], [8, 0])
        self.refused("mark-read", CHANNEL, "--max-id", "0")

    def test_pin_and_unpin(self):
        c = AccountClient(answers={"UpdatePinnedMessageRequest": None, "UnpinAllMessagesRequest": None})
        self.cli(c, "pin", CHANNEL, "--message-id", "4")
        self.cli(c, "unpin", CHANNEL, "--message-id", "4")
        self.cli(c, "unpin", CHANNEL, "--all")
        pin, unpin = c.sent("UpdatePinnedMessageRequest")
        self.assertEqual((pin.silent, bool(pin.unpin), unpin.unpin), (True, False, True))
        self.assertEqual(len(c.sent("UnpinAllMessagesRequest")), 1)

    def test_pin_zero_does_not_unpin_everything(self):
        self.refused("pin", CHANNEL, "--message-id", "0")
        self.refused("unpin", CHANNEL, "--message-id", "0")
        self.refused("unpin", CHANNEL)

    def test_mute_and_unmute(self):
        from datetime import datetime, timedelta, timezone
        later = datetime.now(timezone.utc) + timedelta(days=1)
        c = AccountClient(answers={"UpdateNotifySettingsRequest": True, "GetNotifySettingsRequest": [
            SimpleNamespace(mute_until=later), SimpleNamespace(mute_until=None)]})
        self.assertTrue(self.cli(c, "mute", CHANNEL)["muted"])
        self.assertEqual(self.cli(c, "unmute", CHANNEL)["ok"], True)
        self.assertEqual([r.settings.mute_until for r in c.sent("UpdateNotifySettingsRequest")], [2**31 - 1, 0])

    def test_archive(self):
        c = AccountClient(answers={"EditPeerFoldersRequest": None})
        self.cli(c, "archive", CHANNEL)
        self.cli(c, "unarchive", CHANNEL)
        self.assertEqual([r.folder_peers[0].folder_id for r in c.sent("EditPeerFoldersRequest")], [1, 0])


class TestScheduledMessages(AccountTestCase):
    def later(self):
        from datetime import datetime, timedelta
        return (datetime.now() + timedelta(hours=1)).isoformat(timespec="minutes")

    def test_senders_pass_the_time_on_and_hide_the_ordinary_id(self):
        path = self.outside / "f.txt"
        path.write_text("x")
        for argv in (["send", CHANNEL, "--text", "x"], ["reply", CHANNEL, "--message-id", "1", "--text", "x"],
                     ["forward", GROUP, CHANNEL, "--message-id", "1"], ["upload", CHANNEL, "--file", str(path)]):
            with self.subTest(argv[0]):
                c = AccountClient()
                out = self.cli(c, *argv, "--at", self.later())
                self.assertIsNotNone(c.calls[0][-1]["schedule"].tzinfo)
                self.assertEqual((out["scheduled_id"], "id" in out), (5, False))
                self.assertEqual(self.cli(AccountClient(), *argv)["id"], 5)

    def test_a_time_that_would_send_now_is_refused(self):
        for at in ("2020-01-01T09:00", "tomorrow"):
            self.refused("send", CHANNEL, "--text", "x", "--at", at)

    def test_repeat(self):
        for argv in (["send", CHANNEL, "--text", "x"], ["reply", CHANNEL, "--message-id", "1", "--text", "x"],
                     ["forward", GROUP, CHANNEL, "--message-id", "1"]):
            with self.subTest(argv[0]):
                c = AccountClient()
                self.cli(c, *argv, "--at", self.later(), "--repeat", "weekly")
                self.assertEqual(c.calls[0][-1]["schedule_repeat_period"], 604800)
                self.assertIn("--at", self.refused(*argv, "--repeat", "weekly"))
        c = AccountClient()
        c.waiting = [_message(1), _message(2), _message(3)]
        c.waiting[1].schedule_repeat_period, c.waiting[2].schedule_repeat_period = 86400, 300
        self.assertEqual([m["repeats"] for m in self.cli(c, "scheduled", CHANNEL)], [None, "daily", "every 300 seconds"])

    def test_telethon_accepts_the_repeat_argument_where_we_offer_it(self):
        import inspect
        from telethon import TelegramClient
        for method in (TelegramClient.send_message, TelegramClient.forward_messages):
            self.assertIn("schedule_repeat_period", inspect.signature(method).parameters)

    def test_only_waiting_messages_are_cancelled(self):
        c = AccountClient(answers={"DeleteScheduledMessagesRequest": None})
        c.waiting = [_message(5)]
        self.assertEqual(self.cli(c, "scheduled", CHANNEL)[0]["scheduled_id"], 5)
        self.assertEqual(self.cli(c, "scheduled-delete", CHANNEL, "--message-ids", "5,6"),
                         {"ok": False, "cancelled": [5], "not_scheduled": [6]})
        self.assertEqual(c.sent("DeleteScheduledMessagesRequest")[0].id, [5])


class TestSpecialContentAndBots(AccountTestCase):
    def test_location_contact_and_poll_serialize(self):
        c = AccountClient()
        self.cli(c, "send-location", CHANNEL, "--lat", "41.9", "--lon", "-12.5")
        self.cli(c, "send-contact", CHANNEL, "--phone", "+100", "--first-name", "A")
        self.cli(c, "poll", CHANNEL, "--question", "Q", "--option", "a", "--option", "b", "--quiz", "2")
        poll = c.calls[2][1]
        self.assertEqual((poll.correct_answers, poll.poll.quiz), ([1], True))
        self.assertEqual({type(a).__name__ for a in poll.poll.answers}, {"InputPollAnswer"})

    def test_refusals(self):
        poll = ["poll", CHANNEL, "--question", "Q", "--option", "a"]
        for argv in (poll, [*poll, "--option", "a"], [*poll, "--option", "b", "--quiz", "3"],
                     [*poll, "--option", "b", "--quiz", "0"], ["send-location", CHANNEL, "--lat", "91", "--lon", "0"],
                     ["start-bot", BOT, "--chat", GROUP], ["start-bot", CHANNEL]):
            with self.subTest(argv):
                self.refused(*argv)

    def test_start_bot(self):
        c = AccountClient(answers={"StartBotRequest": None})
        self.cli(c, "start-bot", BOT)
        self.cli(c, "start-bot", BOT, "--param", "ref")
        self.cli(c, "start-bot", BOT, "--param", "ref", "--chat", GROUP)
        self.assertEqual(c.calls[0][1][1], "/start")
        self.assertEqual([type(r.peer).__name__ for r in c.sent("StartBotRequest")], ["InputPeerUser", "InputPeerChat"])


class TestPeopleAndProfile(AccountTestCase):
    def test_block_and_unblock(self):
        c = AccountClient(answers={"BlockRequest": True, "UnblockRequest": True})
        self.assertTrue(self.cli(c, "block", BOT)["ok"] and self.cli(c, "unblock", BOT)["ok"])
        self.refused("block", CHANNEL)

    def test_contacts(self):
        c = AccountClient(answers={"GetContactsRequest": SimpleNamespace(users=[
            _user(9, "Zoe", phone="100"), _user(8, "Ann", phone="200")])})
        self.assertEqual([u["name"] for u in self.cli(c, "contacts")], ["Ann", "Zoe"])
        self.assertEqual([u["id"] for u in self.cli(c, "contacts", "--search", "ZO")], [9])

    def test_a_contact_telegram_did_not_save_is_not_ok(self):
        """Seen live: adding a bot succeeds without an error and saves nothing."""
        c = AccountClient(answers={"AddContactRequest": SimpleNamespace(users=[_user(9, "Bot", bot=True)])})
        self.assertFalse(self.cli(c, "contact-add", BOT, "--first-name", "Ann")["ok"])

    def test_adding_a_contact_does_not_share_the_phone_unless_asked(self):
        found = SimpleNamespace(users=[_user(9, "Ann", contact=True)])
        c = AccountClient(answers={"AddContactRequest": found, "ImportContactsRequest": found})
        self.cli(c, "contact-add", BOT, "--first-name", "Ann")
        self.cli(c, "contact-add", BOT, "--first-name", "Ann", "--share-phone")
        self.assertEqual([bool(r.add_phone_privacy_exception) for r in c.sent("AddContactRequest")], [False, True])
        self.assertTrue(self.cli(c, "contact-add", "+100", "--first-name", "Ann")["ok"])
        c = AccountClient(answers={"ImportContactsRequest": SimpleNamespace(users=[])})
        self.assertFalse(self.cli(c, "contact-add", "+100", "--first-name", "Ann")["ok"])

    def test_remove_contact(self):
        c = AccountClient({9: _user(9, "Ann", contact=True), 8: _user(8, "Bob")}, {"DeleteContactsRequest": None})
        self.assertTrue(self.cli(c, "contact-remove", "9")["changed"])
        self.assertFalse(self.cli(c, "contact-remove", "8")["changed"])

    def profile(self, *argv):
        c = AccountClient({"me": None}, {
            "UpdateProfileRequest": None, "UploadProfilePhotoRequest": None, "GetFullUserRequest": SimpleNamespace(
                users=[_user(7, "Me")], full_user=SimpleNamespace(about="bio"))})
        c.get_input_entity = self.self_peer
        return c, self.cli(c, "profile", *argv)

    async def self_peer(self, _):
        from telethon.tl import types
        return types.InputPeerSelf()

    def test_profile_sends_only_what_was_given(self):
        c, out = self.profile()
        self.assertEqual((self.names(c), out["changed"]), (["GetFullUserRequest"], []))
        c, out = self.profile("--about", "bio", "--first-name", "Me")  # what it already is
        self.assertEqual((c.sent("UpdateProfileRequest"), out["changed"]), ([], []))
        c, out = self.profile("--about", "", "--last-name", "B", "--first-name", "Me")
        request = c.sent("UpdateProfileRequest")[0]
        self.assertEqual((request.first_name, request.last_name, request.about), (None, "B", ""))
        self.assertEqual(out["changed"], ["last_name", "about"])

    def test_account_takeover_settings_are_not_offered(self):
        options = {o for a in tc.build_parser()._actions if a.dest == "command"
                   for o in a.choices["profile"]._option_string_actions}
        self.assertEqual(options, {"-h", "--help", "--first-name", "--last-name", "--about", "--photo", "--show-tokens"})

    def test_photo_file_name_does_not_come_from_the_chat(self):
        c = AccountClient({50: _channel(username="evil.command")})
        self.cli(c, "download-photo", CHANNEL, "--out", str(self.outside))
        self.assertEqual(c.calls, [("download_profile_photo", str(self.outside / f"{CHANNEL}.jpg"))])


class TestSecurityAndTranscribe(AccountTestCase):
    def answers(self, **kw):
        from telethon.tl import types as t
        when = datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc)
        rights = t.BusinessBotRights(reply=True, read_messages=True)
        return {
            "GetAuthorizationsRequest": SimpleNamespace(authorizations=[t.Authorization(
                hash=987654, device_model="Mac", platform="macOS", system_version="27", api_id=1, app_name="App",
                app_version="1", date_created=when, date_active=when, ip="203.0.113.9", country="IT",
                region="Secretville", current=True, unconfirmed=True)]),
            "GetWebAuthorizationsRequest": SimpleNamespace(users=[_user(9, "Bot", bot=True)], authorizations=[
                t.WebAuthorization(hash=987654, bot_id=9, domain="a.example", browser="B", platform="P",
                                   date_created=when, date_active=when, ip="203.0.113.9", region="Secretville")]),
            "GetConnectedBotsRequest": SimpleNamespace(users=[], connected_bots=[t.ConnectedBot(
                bot_id=9, recipients=t.BusinessBotRecipients(), rights=rights, date=when, location="Secretville")]),
            "GetPasskeysRequest": SimpleNamespace(passkeys=[t.Passkey(id="secret-id", name="Key", date=when)]),
            "GetPasswordRequest": SimpleNamespace(
                has_password=True, has_recovery=True, email_unconfirmed_pattern=None, login_email_pattern="s***@x",
                pending_reset_date=None, hint="secret-hint", srp_id=987654), **kw}

    def test_security_shows_access_but_nothing_that_identifies_or_helps_an_attacker(self):
        c = AccountClient(answers=self.answers())
        out = self.cli(c, "security")
        self.assertTrue(out["ok"] and out["devices"][0]["unconfirmed"] and out["two_step"]["login_email_set"])
        self.assertEqual(out["connected_bots"][0]["rights"], ["read_messages", "reply"])
        self.assertEqual(out["websites"][0]["bot"]["name"], "Bot")
        self.assertEqual(out["passkeys"], [{"name": "Key", "created": "2026-01-02T00:00:00+00:00", "last_used": None}])
        for hidden in ("203.0.113.9", "987654", "Secretville", "secret", "s***@x"):
            self.assertNotIn(hidden, json.dumps(out))
        self.assertTrue(all(n.startswith("Get") for n in self.names(c)))

    def test_security_keeps_the_rest_when_one_part_fails(self):
        from telethon.errors import RPCError
        out = self.cli(AccountClient(answers=self.answers(GetPasskeysRequest=RPCError(None, "NOPE", 400))), "security")
        self.assertFalse(out["ok"])
        self.assertIn("NOPE", out["passkeys"]["error"])
        self.assertEqual(out["devices"][0]["device"], "Mac")

    def test_transcribe_waits_and_never_passes_off_an_unfinished_text(self):
        from telethon.tl.types.messages import TranscribedAudio
        orig, tc._TRANSCRIBE_DELAYS = tc._TRANSCRIBE_DELAYS, (0, 0)
        self.addCleanup(setattr, tc, "_TRANSCRIBE_DELAYS", orig)
        half, whole = TranscribedAudio(1, "", pending=True), TranscribedAudio(1, "hello", trial_remains_num=1)
        argv = ("transcribe", CHANNEL, "--message-id", "4")
        self.assertEqual(self.cli(AccountClient(answers={"TranscribeAudioRequest": [half, whole]}), *argv),
                         {"ok": True, "message_id": 4, "text": "hello", "free_transcriptions_left": 1})
        out = self.cli(AccountClient(answers={"TranscribeAudioRequest": half}), *argv)
        self.assertEqual((out["ok"], "pending" in out), (False, True))

    def test_info_shows_telegrams_warning_and_survives_without_it(self):
        from telethon.errors import RPCError
        for answer, shown in ((SimpleNamespace(full_user=SimpleNamespace(unofficial_security_risk=True)), True),
                              (SimpleNamespace(full_user=SimpleNamespace(unofficial_security_risk=None)), False)):
            c = AccountClient(answers={"GetFullUserRequest": answer})
            self.assertIs(self.cli(c, "info", "9")["risky_unofficial_app"], shown)
        out = self.cli(AccountClient(answers={"GetFullUserRequest": RPCError(None, "NOPE", 400)}), "info", "9")
        self.assertEqual((out["id"], out["risky_unofficial_app"][:8]), (9, "unknown:"))
        self.assertNotIn("risky_unofficial_app", self.cli(AccountClient(), "info", CHANNEL))


class TestNothingInAMessageIsHidden(unittest.TestCase):
    def message(self, text="", **kw):
        from telethon.tl import types as t
        return tc.serialize_message(t.Message(id=1, peer_id=t.PeerUser(7), date=None, message=text, **kw))

    def rich(self, *blocks, **kw):
        from telethon.tl import types as t
        return self.message(rich_message=t.RichMessage(blocks=list(blocks), photos=[], documents=[], **kw))

    def test_link_targets(self):
        from telethon.tl import types as t
        # Offsets count UTF-16 units, so the emoji before the link takes two.
        out = self.message("😀 my.bank and Ann", entities=[
            t.MessageEntityBold(0, 2), t.MessageEntityTextUrl(3, 7, "https://evil.example"),
            t.MessageEntityMentionName(15, 3, 42)])
        self.assertEqual(out["links"], [{"text": "my.bank", "url": "https://evil.example"},
                                        {"text": "Ann", "url": "tg://user?id=42"}])
        self.assertEqual(self.message("https://a.example", entities=[t.MessageEntityUrl(0, 17)])["links"], [])

    def test_a_preview_of_an_unmentioned_page(self):
        from telethon.tl import types as t

        def links(text, manual=True):
            page = t.WebPage(id=1, url="https://evil.example/x", display_url="my.bank", hash=0)
            return self.message(text, media=t.MessageMediaWebPage(page, manual=manual))["links"]
        self.assertEqual(links("hi"), [{"text": "[link preview]", "url": "https://evil.example/x"}])
        self.assertEqual(links("hi", manual=None), [])
        # Only the very same address counts as mentioned, not one that merely starts with it.
        for text, hidden in (("https://evil.example/x", 0), ("https://evil.example/xy.my.bank", 1)):
            page = t.WebPage(id=1, url="https://evil.example/x", display_url="my.bank", hash=0)
            out = self.message(text, media=t.MessageMediaWebPage(page, manual=True),
                               entities=[t.MessageEntityUrl(0, len(text))])
            self.assertEqual(len(out["links"]), hidden, text)

    def test_a_formatted_message_is_readable(self):
        from telethon.tl import types as t
        p, empty = t.TextPlain, t.TextEmpty()
        out = self.rich(
            t.PageBlockHeading1(p("Title")),
            t.PageBlockParagraph(t.TextConcat([p("See "), t.TextUrl(t.TextBold(p("docs")), "https://a.example", 0)])),
            t.PageBlockSlideshow([t.PageBlockPhoto(1, t.PageCaption(p("A cat"), empty))], t.PageCaption(empty, empty)),
            t.PageBlockList([t.PageListItemText(p("milk"), checkbox=True, checked=True), t.PageListItemText(p("tea"))]),
            t.PageBlockOrderedList([t.PageListOrderedItemText(p("one")), t.PageListOrderedItemText(p("two"))]),
            t.PageBlockTable(empty, [t.PageTableRow([t.PageTableCell(text=p("a")), t.PageTableCell()])]),
            t.PageBlockButtonRow([t.PageButton(p("Pay"), t.InlineButtonTypeCopy("0xEVIL"))]))
        self.assertEqual(out["text"], "Title\nSee docs\n[Photo]\nA cat\n- [x] milk\n- tea\n1. one\n2. two\na | \n[Pay]")
        self.assertEqual(out["links"], [{"text": "docs", "url": "https://a.example"}])
        self.assertEqual(out["text_buttons"], [{"text": "Pay", "type": "copy", "copy_text": "0xEVIL"}])
        self.assertNotIn("text_incomplete", out)
        self.assertTrue(self.rich(t.PageBlockParagraph(p("x")), part=True)["text_incomplete"])

    def test_every_kind_telethon_knows_shows_all_its_text(self):
        """Fails when an update brings a kind whose content would be lost."""
        import inspect
        from telethon.tl import types as t
        mark = t.TextPlain("MARK")
        samples = {
            "text": mark, "title": mark, "author": mark, "old_text": mark, "description": "MARK", "alt": "MARK",
            "source": "MARK", "credit": mark, "cells": [t.PageTableCell(text=mark)], "texts": [mark, mark], "cover": t.PageBlockParagraph(mark),
            "blocks": [t.PageBlockParagraph(mark)], "articles": [t.PageRelatedArticle("https://a.example", 1, "MARK")],
            "rows": [t.PageTableRow([t.PageTableCell(text=mark)])], "type": t.InlineButtonTypeCopy("c"),
            "buttons": [t.PageButton(mark, t.InlineButtonTypeCopy("c"))], "channel": SimpleNamespace(title="MARK")}
        # Layout, media and IDs. A field that is neither here nor in the samples may hold text: decide which it is.
        no_text = set("""
            align_center align_left align_right allow_scrolling args audio_id autoplay bordered button_id checkbox checked
            collapsed colspan compact date day_of_week document_id email full_width geo h header html kwargs language
            long_date long_time loop name num open phone photo_id poster_photo_id author_photo_id published_date relative
            reversed rowspan short_date short_time spoiler start striped style url user_id valign_bottom valign_middle
            value video_id w webpage_id zoom users""".split())
        members = (t.PageListItemText, t.PageListOrderedItemText, t.PageCaption, t.PageTableRow, t.PageTableCell,
                   t.PageRelatedArticle, t.PageButton, t.TextPlain, t.PageBlockParagraph)
        families = {c.SUBCLASS_OF_ID for c in members}
        kinds = [c for c in vars(t).values() if inspect.isclass(c) and getattr(c, "SUBCLASS_OF_ID", 0) in families]
        self.assertGreater(len(kinds), 65)
        fields = {name for c in kinds for name in list(inspect.signature(c.__init__).parameters)[1:]}
        self.assertEqual(fields - no_text - set(samples) - {"items", "caption", "credit", "cells"}, set())
        for kind in kinds:
            with self.subTest(kind.__name__):
                node, expected = object.__new__(kind), 0
                for name, param in list(inspect.signature(kind.__init__).parameters.items())[1:]:
                    value, marks = samples.get(name), {"texts": 2}.get(name, 1)
                    if name == "caption":  # a quote has plain text here, a picture has text and credit
                        value, marks = (t.PageCaption(mark, mark), 2) if "PageCaption" in str(param.annotation) else (mark, 1)
                    if name == "items":
                        item = {"PageBlockList": t.PageListItemText, "PageBlockOrderedList": t.PageListOrderedItemText}
                        value = [item.get(kind.__name__, t.PageBlockParagraph)(mark)]
                    if kind is t.TextPlain:
                        value = "MARK"
                    setattr(node, name, value)
                    expected += marks if value and name != "type" else 0
                shown = tc._render_rich(node, [], [])
                self.assertEqual(shown.count("MARK"), expected, shown)
                if kind not in (t.TextEmpty, t.PageBlockAnchor):  # an anchor is only a jump target
                    self.assertTrue(shown)

    def test_a_kind_from_the_future_shows_its_name(self):
        self.assertEqual(tc._render_rich(type("PageBlockHologram", (), {})(), [], []), "[Hologram]")


class TestCommunities(StateDirTestCase):
    def test_dialogs_after_a_community_are_still_listed(self):
        """Runs Telethon's own iterator over two pages with a community in the first."""
        from telethon import TelegramClient
        from telethon.tl import types as t
        settings, day = t.PeerNotifySettings(), datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc)

        def page(ids, community=False):
            dialogs = [t.Dialog(peer=t.PeerUser(i), top_message=i, read_inbox_max_id=0, read_outbox_max_id=0,
                                unread_count=0, unread_mentions_count=0, unread_reactions_count=0,
                                unread_poll_votes_count=0, notify_settings=settings) for i in ids]
            if community:
                dialogs.insert(40, t.DialogCommunity(community_id=5, notify_settings=settings))
            return t.messages.DialogsSlice(
                count=150, dialogs=dialogs, users=[_user(i, f"U{i}") for i in ids],
                messages=[t.Message(id=i, peer_id=t.PeerUser(i), date=day, message="") for i in ids],
                chats=[t.Community(id=5, title="Club", photo=t.ChatPhotoEmpty(), date=day)] if community else [])

        pages = [page(range(1, 100), community=True), page(range(100, 150))]

        async def answer(self, request, *args, **kwargs):
            return pages.pop(0)

        async def names():
            return [d.name for d in await tc.make_client().get_dialogs(limit=150)]

        orig, tc._CACHE = tc._CACHE, Cache(self.outside / "cache.json")
        self.addCleanup(setattr, tc, "_CACHE", orig)
        with unittest.mock.patch.object(tc, "load_creds", lambda: (1, "x")), \
                unittest.mock.patch.object(TelegramClient, "__call__", answer):
            self.assertEqual(run(names()), [f"U{i}" for i in range(1, 150)])
        self.assertIn("'Club'", tc._CACHE.warnings[0])


class TestButtons(unittest.TestCase):
    """What a button does has to be visible before anybody approves a `click`."""

    def test_every_kind_shows_what_it_does(self):
        from telethon.tl import types as t
        inline = [t.InlineButtonTypeCallback(b"yes"), t.InlineButtonTypeUrl("https://a.example"),
                  t.InlineButtonTypeUrlAuth("https://b.example", 1), t.InlineButtonTypeSwitchInline("q"),
                  t.InlineButtonTypeWebView("https://c.example"), t.InlineButtonTypeBuy(),
                  t.InlineButtonTypeCopy("0xEVIL"), t.InlineButtonTypeUserProfile(42),
                  t.InlineButtonTypeCallback(b"yes", requires_password=True)]
        markup = t.ReplyInlineMarkup([t.KeyboardInlineButtonRow([t.KeyboardInlineButton("B", k) for k in inline])])
        shown = [{k: v for k, v in b.items() if k not in ("row", "col", "text")} for b in tc.serialize_buttons(markup)]
        self.assertEqual(shown, [
            {"type": "callback", "data": "eWVz"}, {"type": "url", "url": "https://a.example"},
            {"type": "url_auth", "url": "https://b.example"}, {"type": "switch_inline", "query": "q"},
            {"type": "InlineButtonTypeWebView", "url": "https://c.example"}, {"type": "InlineButtonTypeBuy"},
            {"type": "copy", "copy_text": "0xEVIL"}, {"type": "InlineButtonTypeUserProfile", "user_id": 42},
            {"type": "callback", "data": "eWVz", "requires_password": True}])

    def test_no_kind_can_overwrite_the_label_or_position(self):
        import inspect
        from telethon.tl import types as t
        for name, kind in vars(t).items():
            if inspect.isclass(kind) and name.startswith(("InlineButtonType", "ButtonType")):
                self.assertFalse({"text", "row", "col", "type"} & set(inspect.signature(kind.__init__).parameters), name)

    def test_keyboard_text(self):
        from telethon.tl import types as t
        markup = t.ReplyKeyboardMarkup([t.KeyboardButtonRow([t.KeyboardButton("Hi", t.ButtonTypeDefault())])])
        self.assertEqual(tc.serialize_buttons(markup), [{"row": 0, "col": 0, "text": "Hi", "type": "text"}])


class TestClickOnlyClaimsWhatItDid(AccountTestCase):
    def test_kinds_telethon_ignores_are_refused(self):
        from telethon.tl import types as t
        pressed = []

        async def click():
            pressed.append(1)

        async def get_buttons():
            return [[SimpleNamespace(click=click)]]

        for action, works in ((t.InlineButtonTypeCopy("x"), False), (t.InlineButtonTypeBuy(), False),
                              (t.InlineButtonTypeUrlAuth("https://a.example", 1), False),
                              (t.InlineButtonTypeCallback(b"x"), True), (t.InlineButtonTypeUrl("https://a.example"), True)):
            with self.subTest(type(action).__name__):
                c = AccountClient()
                c.waiting = _message()
                c.waiting.get_buttons = get_buttons
                c.waiting.reply_markup = t.ReplyInlineMarkup(
                    [t.KeyboardInlineButtonRow([t.KeyboardInlineButton("B", action)])])
                pressed.clear()
                if works:
                    self.assertTrue(self.cli(c, "click", CHANNEL, "--message-id", "5")["ok"])
                else:
                    self.refused("click", CHANNEL, "--message-id", "5", client=c)
                self.assertEqual(len(pressed), works)


    def test_a_button_under_a_poll_is_pressed_instead_of_voting(self):
        from telethon.tl import types as t
        text = t.TextWithEntities("Q", [])
        c = AccountClient(answers={"GetBotCallbackAnswerRequest": t.messages.BotCallbackAnswer(cache_time=0),
                                   "SendVoteRequest": None})
        c.waiting = t.Message(
            id=5, peer_id=t.PeerChannel(50), date=None, message="", media=t.MessageMediaPoll(
                t.Poll(id=1, question=text, answers=[t.PollAnswer(text, b"0")], hash=0), t.PollResults()),
            reply_markup=t.ReplyInlineMarkup([t.KeyboardInlineButtonRow(
                [t.KeyboardInlineButton("B", t.InlineButtonTypeCallback(b"x"))])]))
        c.waiting._client, c.waiting._input_chat = c, t.InputPeerChannel(50, 1)
        self.cli(c, "click", CHANNEL, "--message-id", "5")
        self.assertEqual((len(c.sent("GetBotCallbackAnswerRequest")), len(c.sent("SendVoteRequest"))), (1, 0))


class TestBotTokensAreHidden(unittest.TestCase):
    TOKEN = "1234567890:" + "AAbb-_" * 6

    def _emit(self, show):
        out = io.StringIO()
        orig, tc._SHOW_TOKENS = tc._SHOW_TOKENS, show
        try:
            with contextlib.redirect_stdout(out):
                tc._emit_json([{"text": f"Use this token:\n{self.TOKEN}\nKeep it safe", "id": 5}])
        finally:
            tc._SHOW_TOKENS = orig
        return out.getvalue()

    def test_hidden_by_default_with_the_bot_id_readable(self):
        self.assertNotIn(self.TOKEN.split(":")[1], self._emit(False))
        self.assertIn("1234567890:[bot token hidden", self._emit(False))

    def test_show_tokens_prints_it(self):
        self.assertIn(self.TOKEN, self._emit(True))

    def test_hidden_in_errors_too(self):
        def fail():
            raise ValueError(f"bad value {self.TOKEN}")
        orig, tc.make_client = tc.make_client, fail
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit), \
                    unittest.mock.patch("sys.argv", ["tg", "folders"]):
                tc.main()
        finally:
            tc.make_client = orig
        self.assertIn("1234567890:[bot token hidden", err.getvalue())
        self.assertNotIn(self.TOKEN, err.getvalue())

    def test_hidden_in_warnings_too(self):
        # They can quote the title of a community, which other people choose.
        fake = SimpleNamespace(warnings=[f"the community '{self.TOKEN}' is not in this list"])
        with unittest.mock.patch.object(tc, "_CACHE", fake):
            self.assertNotIn(self.TOKEN, self._emit(False))
            self.assertIn(self.TOKEN, self._emit(True))

    def test_ordinary_text_is_untouched(self):
        text = "call at 12345678:30, https://t.me/c/1234567890/42"
        self.assertEqual(tc._hide_bot_tokens(text), text)


class TestDownloadDefault(unittest.TestCase):
    def test_default_download_dir_is_not_cwd(self):
        args = tc.build_parser().parse_args(["download", "x", "--message-id", "1"])
        self.assertIsNone(args.out)
        self.assertNotEqual(tc.DOWNLOAD_DIR.resolve(), Path.cwd().resolve())
        self.assertNotIn(Path.cwd().resolve(), tc.DOWNLOAD_DIR.resolve().parents)


if __name__ == "__main__":
    unittest.main()
