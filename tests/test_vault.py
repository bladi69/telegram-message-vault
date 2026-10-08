import asyncio
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from telegram_vault.bot import Bot, BotError, FileTooLarge
from telegram_vault.cli import pairing_owner, setup, update_token
from telegram_vault.messages import notification_parts, record_of
from telegram_vault.runner import MonitorError, Runner
from telegram_vault.store import Store
from telegram_vault.vault import Vault, VaultError, data_lock


PASSWORD = "test-long-passphrase-business"
TOKEN = "123456789:FAKE_TEST_TOKEN_0123456789abcdef"
OWNER = 11111
PERSON = 22222


def connection(connection_id="own", *, owner=OWNER, enabled=True):
    return {"id": connection_id, "user": {"id": owner, "is_bot": False},
            "user_chat_id": owner, "is_enabled": enabled, "rights": {}, "date": 100}


def message(message_id=10, *, chat=PERSON, sender=PERSON, media=False, **extra):
    result = {"message_id": message_id, "chat": {"id": chat, "type": "private", "first_name": "Person"},
              "from": {"id": sender, "first_name": "Sender"}, "date": int(time.time()),
              "text": "PRIVATE_MESSAGE_BODY", "business_connection_id": "own"}
    if media:
        result["photo"] = [{"file_id": "PRIVATE_FILE_HANDLE", "width": 100, "height": 100, "file_size": 6}]
    result.update(extra)
    return result


def expiring_message(message_id=10, **extra):
    return message(message_id, media=True, has_protected_content=True, **extra)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name) / "data"
        self.vault = Vault(self.root, PASSWORD, create=True)
        self.store = Store(self.vault)

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def test_private_content_token_and_file_handle_are_encrypted_on_disk(self):
        self.vault.write_json("config", {"token": TOKEN})
        key = ("own", PERSON, 10)
        self.store.put(key, record_of(message(media=True)), "pending")
        self.store.finish_media(key, 1, data=b"PRIVATE_MEDIA_CONTENT")
        self.assertEqual(self.store.media(self.store.get(key)), b"PRIVATE_MEDIA_CONTENT")
        for path in self.root.iterdir():
            content = path.read_bytes()
            for secret in (TOKEN.encode(), b"PRIVATE_MESSAGE_BODY", b"PRIVATE_FILE_HANDLE", b"PRIVATE_MEDIA_CONTENT"):
                self.assertNotIn(secret, content)
            self.assertEqual(path.stat().st_mode & 0o077, 0)

    def test_composite_keys_prevent_cross_chat_and_connection_collisions(self):
        keys = [("own", PERSON, 10), ("own", PERSON + 1, 10), ("other", PERSON, 10)]
        for index, key in enumerate(keys):
            self.store.put(key, record_of(message(text=f"text {index}")), "none")
        self.store.mark_deleted(keys[0])
        self.store.complete(keys[0], "deleted")
        self.assertEqual(self.store.count(), 2)
        for key in keys[1:]:
            self.assertFalse(self.store.get(key)["deleted"])

    def test_replayed_message_does_not_reset_finished_download(self):
        key, record = ("own", PERSON, 10), record_of(message(media=True))
        self.store.put(key, record, "pending")
        self.store.finish_media(key, 1, data=b"image")
        self.store.put(key, record, "pending")
        self.assertEqual(self.store.get(key)["media_state"], "ready")

    def test_stale_download_cannot_overwrite_new_edit(self):
        key = ("own", PERSON, 10)
        self.store.put(key, record_of(message(media=True)), "pending")
        self.store.put(key, record_of(message(media=True, text="new edit", edit_date=5)), "pending")
        self.store.finish_media(key, 1, data=b"old")
        self.assertIsNone(self.store.media(self.store.get(key)))
        self.store.finish_media(key, 2, data=b"new")
        self.assertEqual(self.store.media(self.store.get(key)), b"new")

    def test_reply_preserves_latest_edit_and_ready_media(self):
        key = ("own", PERSON, 10)
        latest = record_of(message(media=True, text="latest", edit_date=5))
        self.store.put(key, latest, "pending")
        self.store.finish_media(key, 1, data=b"latest-image")
        self.store.put(key, record_of(message(media=True, text="old")), "pending", from_reply=True)
        self.assertEqual(self.store.record(self.store.get(key))["text"], "latest")
        self.assertEqual(self.store.media(self.store.get(key)), b"latest-image")

    def test_restart_retains_download_and_notification_progress_and_offset(self):
        key = ("own", PERSON, 10)
        self.store.put(key, record_of(message(media=True)), "pending")
        self.store.queue(key, "reply")
        self.store.advance(key, "reply", 2)
        self.store.set_offset(123)
        self.store.close()
        self.store = Store(Vault(self.root, PASSWORD))
        self.assertIsNotNone(self.store.next_download())
        self.assertEqual(self.store.offset(), 123)
        self.store.finish_media(key, 1, data=b"file")
        self.assertEqual(self.store.next_notification()["step"], 2)

    def test_failed_reply_save_can_be_retried_but_success_is_deduplicated(self):
        key, record = ("own", PERSON, 10), record_of(message(media=True))
        self.store.put(key, record, "pending")
        self.store.finish_media(key, 1)
        self.store.queue(key, "reply")
        self.store.complete(key, "reply")
        self.assertFalse(self.store.was_sent(key, "reply"))
        self.store.put(key, record, "pending", from_reply=True)
        self.store.finish_media(key, 2, data=b"file")
        self.store.queue(key, "reply")
        self.store.complete(key, "reply")
        self.store.queue(key, "reply")
        self.assertIsNone(self.store.next_notification())

    def test_connection_revocation_cascades_downloads_and_outbox(self):
        key = ("own", PERSON, 10)
        self.store.put(key, record_of(message(media=True)), "pending")
        self.store.queue(key, "reply")
        self.store.save_connection(connection())
        self.store.purge_connection("own")
        self.store.finish_media(key, 1, data=b"late data")
        self.assertEqual(self.store.count(), 0)
        self.assertIsNone(self.store.next_notification())
        self.assertEqual(self.store.connections(), [])

    def test_count_quota_retention_and_delivered_replay(self):
        self.store.max_messages = 2
        for number in range(5):
            self.store.put(("own", PERSON, number), record_of(message()), "none")
        self.assertEqual(self.store.count(), 2)
        key = ("own", PERSON, 4)
        self.store.mark_deleted(key)
        self.store.complete(key, "deleted")
        self.store.put(key, record_of(message()), "none")
        self.assertIsNone(self.store.get(key))
        self.store.expire(now=time.time() + 8 * 86400)
        self.assertEqual(self.store.usage(), 0)

    def test_content_quota_prevents_huge_media_and_purges_outbox(self):
        self.store.max_bytes = 1000
        key = ("own", PERSON, 10)
        self.store.put(key, record_of(message(media=True)), "pending")
        self.store.finish_media(key, 1, data=b"x" * 1100)
        self.assertEqual(self.store.get(key)["media_state"], "quota")
        self.assertLessEqual(self.store.usage(), 1000)

    def test_reply_attachment_download_has_priority_over_ordinary_backlog(self):
        for number in (10, 11):
            self.store.put(("own", PERSON, number), record_of(message(media=True)), "pending")
        self.store.queue(("own", PERSON, 11), "reply")
        self.assertEqual(self.store.next_download()["message"], 11)

    def test_offset_after_week_of_inactivity_does_not_discard_randomized_update_ids(self):
        self.store.set_offset(999999)
        with self.store.db:
            self.store.db.execute("UPDATE state SET value=? WHERE name='last_update'", (int(time.time()) - 8 * 86400,))
        self.assertIsNone(self.store.offset())
        self.store.set_offset(42)
        self.assertEqual(self.store.offset(), 42)

    def test_wrong_password_and_ciphertext_swap_fail_closed(self):
        with self.assertRaises(VaultError):
            Vault(self.root, "wrong password")
        cipher = self.vault.encrypt(b"secret", self.store.purpose(("own", PERSON, 10), "message"))
        with self.assertRaises(VaultError):
            self.vault.decrypt(cipher, self.store.purpose(("own", PERSON + 1, 10), "message"))

    def test_symlink_and_second_process_rejected(self):
        target = Path(self.directory.name) / "outside"
        target.write_text("unchanged")
        (self.root / "config.enc").symlink_to(target)
        with self.assertRaises(VaultError):
            self.vault.write_json("config", {})
        self.assertEqual(target.read_text(), "unchanged")
        with data_lock(self.root):
            with self.assertRaises(VaultError):
                with data_lock(self.root):
                    pass


class FakeBot:
    def __init__(self):
        self.connections = {"own": connection(), "foreign": connection("foreign", owner=99999)}
        self.texts = []
        self.text_protection = []
        self.files = []
        self.downloads = []
        self.media_failure = False

    async def connection(self, connection_id):
        return self.connections[connection_id]

    async def download(self, file_id, *, max_bytes):
        self.downloads.append(file_id)
        return b"file"

    async def send_text(self, text, *, protect_content=True):
        self.texts.append(text)
        self.text_protection.append(protect_content)

    async def send_media(self, kind, data):
        if self.media_failure:
            raise BotError(retry_after=1)
        self.files.append((kind, data))


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        vault = Vault(Path(self.directory.name) / "data", PASSWORD, create=True)
        self.store = Store(vault)
        self.bot = FakeBot()
        self.runner = Runner(self.bot, self.store, {"owner_id": OWNER, "save_replies": True,
                                                   "max_media_bytes": 20 * 1024**2, "retention_days": 7})

    async def asyncTearDown(self):
        self.store.close()
        self.directory.cleanup()

    async def test_foreign_connection_never_archived_or_sent(self):
        await self.runner.process({"business_connection": connection("foreign", owner=99999)})
        await self.runner.process({"business_message": message(business_connection_id="foreign")})
        self.assertEqual(self.store.count(), 0)
        self.assertEqual(self.bot.texts, [])

    async def test_group_and_ordinary_bot_messages_ignored(self):
        await self.runner.process({"business_message": {**message(), "chat": {"id": -100, "type": "supergroup"}}})
        await self.runner.process({"message": message(media=True)})
        self.assertEqual(self.store.count(), 0)

    async def test_owner_reply_to_expiring_media_is_archived_and_delivered_once(self):
        reply = expiring_message()
        outer = message(11, sender=OWNER, reply_to_message=reply)
        await self.runner.process({"business_message": outer})
        await self.runner.download_once()
        with patch('telegram_vault.runner.asyncio.sleep', new=AsyncMock()):
            await self.runner.notify_once()
        self.assertEqual(self.bot.files, [("photo", b"file")])
        self.assertIn("на которое вы ответили", self.bot.texts[0])
        await self.runner.process({"business_message": outer})
        self.assertIsNone(self.store.next_notification())

    async def test_other_party_reply_and_cross_chat_nested_media_do_not_trigger_copy(self):
        await self.runner.process({"business_message": message(11, reply_to_message=expiring_message())})
        await self.runner.process({"business_message": message(12, sender=OWNER,
                              reply_to_message=expiring_message(9, chat=PERSON + 1))})
        self.assertIsNone(self.store.next_download())
        self.assertIsNone(self.store.next_notification())

    async def test_replies_to_ordinary_media_never_queue_a_copy_or_nested_download(self):
        for index, kind in enumerate(("photo", "video", "voice", "video_note", "audio", "document", "animation", "sticker")):
            with self.subTest(kind=kind):
                reply = message(100 + index)
                reply.pop("text")
                reply[kind] = ([{"file_id": "ordinary", "width": 1, "height": 1}]
                               if kind == "photo" else {"file_id": "ordinary"})
                await self.runner.process({"business_message": message(200 + index, sender=OWNER, reply_to_message=reply)})
                self.assertIsNone(self.store.get(("own", PERSON, 100 + index)))
        self.assertIsNone(self.store.next_download())
        self.assertIsNone(self.store.next_notification())
        self.assertEqual(self.bot.texts, [])
        self.assertEqual(self.bot.files, [])

    async def test_supported_protected_reply_media_are_delivered(self):
        for index, kind in enumerate(("photo", "video", "voice", "video_note")):
            with self.subTest(kind=kind):
                reply = message(100 + index, has_protected_content=True)
                reply[kind] = ([{"file_id": kind, "width": 1, "height": 1}]
                               if kind == "photo" else {"file_id": kind})
                await self.runner.process({"business_message": message(200 + index, sender=OWNER, reply_to_message=reply)})
                await self.runner.download_once()
                with patch('telegram_vault.runner.asyncio.sleep', new=AsyncMock()):
                    await self.runner.notify_once()
                self.assertEqual(self.bot.files[-1], (kind, b"file"))

    async def test_chat_protection_is_not_treated_as_media_self_destruction(self):
        await self.runner.process({"business_message": message(11, sender=OWNER, has_protected_content=True,
                                                                reply_to_message=expiring_message())})
        self.assertIsNone(self.store.get(("own", PERSON, 10)))
        self.assertIsNone(self.store.next_notification())

    async def test_spoiler_and_ordinary_auto_delete_do_not_trigger_reply_copy(self):
        for index, extra in enumerate(({"has_media_spoiler": True}, {"message_auto_delete_timer_changed": {"message_auto_delete_time": 86400}},
                                       {"has_protected_content": False}, {"has_protected_content": "true"})):
            await self.runner.process({"business_message": message(20 + index, sender=OWNER,
                                      reply_to_message=message(10 + index, media=True, **extra))})
        self.assertIsNone(self.store.next_notification())
        self.assertIsNone(self.store.next_download())

    async def test_known_ordinary_protected_original_is_rejected_after_restart(self):
        await self.runner.process({"business_message": expiring_message()})
        self.store.close()
        self.store = Store(Vault(Path(self.directory.name) / "data", PASSWORD))
        self.runner.store = self.store
        await self.runner.process({"business_message": message(11, sender=OWNER, reply_to_message=expiring_message())})
        await self.runner.download_once()
        self.assertIsNone(self.store.next_notification())
        self.assertTrue(self.store.record(self.store.get(("own", PERSON, 10)))["received_as_message"])

    async def test_protected_documents_and_forwarded_originals_are_ambiguous_and_ignored(self):
        for index, reply in enumerate((message(document={"file_id": "document"}, has_protected_content=True),
                                       expiring_message(forward_origin={"type": "user"}))):
            await self.runner.process({"business_message": message(20 + index, sender=OWNER, reply_to_message=reply)})
        self.assertIsNone(self.store.next_notification())
        self.assertIsNone(self.store.next_download())

    async def test_legacy_reply_queue_is_suppressed_but_deletion_notification_survives(self):
        key = ("own", PERSON, 10)
        self.store.put(key, record_of(expiring_message()), "pending", from_reply=True)
        self.store.finish_media(key, 1, data=b"legacy")
        self.store.queue(key, "reply")
        self.store.mark_deleted(key)
        # Both kinds exist, so exercise the reply safety guard explicitly.
        self.store.db.execute("UPDATE outbox SET next_attempt=? WHERE kind='deleted'", (time.time() + 60,))
        self.store.db.commit()
        await self.runner.notify_once()
        self.assertFalse(self.store.queued(key, "reply"))
        self.assertTrue(self.store.queued(key, "deleted"))
        self.assertEqual(self.bot.files, [])
        self.store.db.execute("UPDATE outbox SET next_attempt=0")
        self.store.db.commit()
        with patch('telegram_vault.runner.asyncio.sleep', new=AsyncMock()):
            await self.runner.notify_once()
        self.assertEqual(self.bot.files, [("photo", b"legacy")])
        self.assertIn("Удалено сообщение", self.bot.texts[0])

    async def test_late_standalone_update_cancels_pending_reply_copy(self):
        key = ("own", PERSON, 10)
        await self.runner.process({"business_message": message(11, sender=OWNER, reply_to_message=expiring_message())})
        self.assertTrue(self.store.queued(key, "reply"))
        await self.runner.process({"edited_business_message": expiring_message(edit_date=123)})
        self.assertFalse(self.store.queued(key, "reply"))
        self.assertTrue(self.store.record(self.store.get(key))["received_as_message"])

    async def test_diagnostics_are_owner_only_opt_in_and_do_not_expose_content(self):
        await self.runner.process({"message": message(chat=OWNER, sender=PERSON, text="/diagnostics")})
        self.assertEqual(self.runner.diagnostics_until, 0)
        await self.runner.process({"message": message(chat=OWNER, sender=OWNER, text="/diagnostics")})
        await self.runner.process({"business_message": message(11, sender=OWNER, reply_to_message=message(media=True))})
        await self.runner.process({"business_message": message(12, sender=OWNER, reply_to_message=expiring_message(13))})
        reports = self.bot.texts[1:]
        self.assertEqual(len(reports), 2)
        self.assertEqual(self.bot.text_protection, [False, False, False])
        self.assertIn("Копирование по фильтру: пропущено", reports[0])
        self.assertIn("Копирование по фильтру: разрешено", reports[1])
        self.assertIn("has_protected_content", reports[1])
        for report in reports:
            for secret in ("PRIVATE_MESSAGE_BODY", "PRIVATE_FILE_HANDLE", "Sender", "Person", str(OWNER), str(PERSON), TOKEN):
                self.assertNotIn(secret, report)
        self.assertEqual(self.bot.files, [])

    async def test_diagnostics_expire_stop_and_have_a_report_limit(self):
        command = {"message": message(chat=OWNER, sender=OWNER, text="/diagnostics")}
        await self.runner.process(command)
        for index in range(11):
            await self.runner.process({"business_message": message(100 + index, sender=OWNER, reply_to_message=message(media=True))})
        self.assertEqual(len(self.bot.texts), 11)  # Activation plus ten reports.
        await self.runner.process(command)
        self.runner.diagnostics_until = time.monotonic() - 1
        await self.runner.process({"business_message": message(200, sender=OWNER, reply_to_message=message(media=True))})
        self.assertEqual(len(self.bot.texts), 12)
        await self.runner.process(command)
        await self.runner.process({"message": message(chat=OWNER, sender=OWNER, text="/diagnostics off")})
        await self.runner.process({"business_message": message(201, sender=OWNER, reply_to_message=message(media=True))})
        self.assertEqual(len(self.bot.texts), 14)
        self.assertEqual(self.runner.diagnostics_until, 0)

    async def test_delete_matches_exact_chat_and_preserves_author_not_executor(self):
        await self.runner.process({"business_message": message()})
        deleted = {"business_connection_id": "own", "chat": {"type": "private", "id": PERSON + 1}, "message_ids": [10]}
        await self.runner.process({"deleted_business_messages": deleted})
        self.assertIsNone(self.store.next_notification())
        deleted["chat"]["id"] = PERSON
        await self.runner.process({"deleted_business_messages": deleted})
        with patch('telegram_vault.runner.asyncio.sleep', new=AsyncMock()):
            await self.runner.notify_once()
        self.assertIn("Кто удалил: Telegram не сообщает", self.bot.texts[0])
        self.assertEqual(self.bot.text_protection, [True])
        self.assertIn(f"ID {PERSON}", self.bot.texts[0])
        self.assertEqual(self.store.count(), 0)

    async def test_disconnect_purges_pending_copy_and_ignores_late_download(self):
        await self.runner.process({"business_message": message(11, sender=OWNER, reply_to_message=expiring_message())})
        await self.runner.process({"business_connection": connection(enabled=False)})
        self.assertEqual(self.store.count(), 0)
        self.assertFalse(await self.runner.download_once())

    async def test_revocation_before_delivery_does_not_send(self):
        await self.runner.process({"business_message": message(11, sender=OWNER, reply_to_message=expiring_message())})
        await self.runner.download_once()
        self.bot.connections["own"] = connection(enabled=False)
        await self.runner.notify_once()
        self.assertEqual(self.bot.texts, [])
        self.assertEqual(self.store.count(), 0)

    async def test_failed_media_delivery_retries_without_repeating_text(self):
        await self.runner.process({"business_message": message(11, sender=OWNER, reply_to_message=expiring_message())})
        await self.runner.download_once()
        self.bot.media_failure = True
        with patch('telegram_vault.runner.asyncio.sleep', new=AsyncMock()):
            await self.runner.notify_once()
            self.bot.media_failure = False
            self.store.db.execute("UPDATE outbox SET next_attempt=0")
            self.store.db.commit()
            await self.runner.notify_once()
        self.assertEqual(len(self.bot.texts), 1)
        self.assertEqual(len(self.bot.files), 1)

    async def test_new_connection_purges_prior_scoped_archive(self):
        await self.runner.process({"business_message": message()})
        await self.runner.process({"business_connection": connection("new")})
        self.assertEqual(self.store.count(), 0)
        self.assertEqual(self.store.connections(), ["new"])

    async def test_only_owner_private_commands_receive_status(self):
        for incoming in [message(text="/status"), message(chat=OWNER, sender=PERSON, text="/status")]:
            await self.runner.process({"message": incoming})
        self.assertEqual(self.bot.texts, [])
        await self.runner.process({"message": message(chat=OWNER, sender=OWNER, text="/status")})
        self.assertEqual(len(self.bot.texts), 1)

    async def test_download_failure_notifies_unavailable_and_explicit_reply_retries(self):
        self.bot.download = AsyncMock(side_effect=BotError(code=400))
        outer = message(11, sender=OWNER, reply_to_message=expiring_message())
        await self.runner.process({"business_message": outer})
        await self.runner.download_once()
        with patch('telegram_vault.runner.asyncio.sleep', new=AsyncMock()):
            await self.runner.notify_once()
        self.assertEqual(self.bot.files, [])
        self.assertIn("не предоставил файл", self.bot.texts[0])
        self.bot.download = AsyncMock(return_value=b"file")
        await self.runner.process({"business_message": message(12, sender=OWNER, reply_to_message=expiring_message())})
        await self.runner.download_once()
        with patch('telegram_vault.runner.asyncio.sleep', new=AsyncMock()):
            await self.runner.notify_once()
        self.assertEqual(self.bot.files, [("photo", b"file")])

    async def test_crash_before_offset_commit_replays_without_losing_or_resetting_content(self):
        update = {"update_id": 55, "business_message": message(media=True)}
        original = self.runner.process
        async def interrupted(item):
            await original(item)
            raise RuntimeError("simulated crash")
        self.bot.updates = AsyncMock(return_value=[update])
        self.runner.process = interrupted
        with self.assertRaises(RuntimeError):
            await self.runner.poll()
        self.assertIsNone(self.store.offset())
        await self.runner.download_once()
        self.runner.process = original
        self.bot.updates = AsyncMock(side_effect=[[update], asyncio.CancelledError()])
        with self.assertRaises(asyncio.CancelledError):
            await self.runner.poll()
        self.assertEqual(self.store.offset(), 56)
        self.assertEqual(self.store.count(), 1)
        self.assertEqual(self.store.get(("own", PERSON, 10))["media_state"], "ready")


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_owner_no_business_methods_and_plain_text_no_preview(self):
        requests = []
        def handler(request):
            data = json.loads(request.content)
            requests.append((request.url.path, data))
            result = {"id": OWNER, "type": "private"} if request.url.path.endswith("getChat") else {}
            return httpx.Response(200, json={"ok": True, "result": result})
        bot = Bot(TOKEN, OWNER, transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(bot.close)
        with self.assertRaises(BotError):
            await bot.send_text("not yet verified")
        await bot.verify_owner()
        await bot.send_text('<a href="https://evil.invalid">ordinary text</a>')
        self.assertEqual(requests[-1][1]["chat_id"], OWNER)
        self.assertNotIn("parse_mode", requests[-1][1])
        self.assertEqual(requests[-1][1]["link_preview_options"], {"is_disabled": True})
        self.assertIs(requests[-1][1]["protect_content"], True)
        await bot.send_text("Диагностика без содержимого", protect_content=False)
        self.assertIs(requests[-1][1]["protect_content"], False)
        self.assertEqual(requests[-1][1]["chat_id"], OWNER)
        with self.assertRaises(BotError):
            await bot.call("deleteBusinessMessages", data={})
        with self.assertRaises(BotError):
            await bot.call("sendMessage", data={"chat_id": PERSON})
        with self.assertRaises(BotError):
            await bot.call("sendMessage", data={"chat_id": OWNER, "business_connection_id": "own"})

    async def test_error_descriptions_and_http_urls_do_not_leak_token(self):
        for error in (False, True):
            def handler(request):
                if error:
                    raise httpx.ConnectError(str(request.url), request=request)
                return httpx.Response(401, json={"ok": False, "description": TOKEN, "error_code": 401})
            bot = Bot(TOKEN, OWNER, transport=httpx.MockTransport(handler))
            self.addAsyncCleanup(bot.close)
            with self.assertRaises(BotError) as caught:
                await bot.identity()
            self.assertNotIn(TOKEN, str(caught.exception))

    async def test_download_is_bounded_even_without_content_length(self):
        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"a" * 8
                yield b"b" * 8
        def handler(request):
            if request.method == "POST":
                return httpx.Response(200, json={"ok": True, "result": {"file_path": "photos/file.jpg"}})
            return httpx.Response(200, stream=Stream())
        bot = Bot(TOKEN, OWNER, transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(bot.close)
        with self.assertRaises(FileTooLarge):
            await bot.download("id", max_bytes=10)

    async def test_untrusted_file_path_cannot_redirect_download_or_expose_token(self):
        for path in ("https://evil.invalid/file", "../escape", "/absolute", "photos/%2e%2e/file", "photos/file?query=secret"):
            requests = []
            def handler(request):
                requests.append(request)
                return httpx.Response(200, json={"ok": True, "result": {"file_path": path}})
            bot = Bot(TOKEN, OWNER, transport=httpx.MockTransport(handler))
            self.addAsyncCleanup(bot.close)
            with self.assertRaises(BotError):
                await bot.download("id", max_bytes=10)
            self.assertEqual(len(requests), 1)

    async def test_existing_webhook_is_not_removed(self):
        requests = []
        def handler(request):
            requests.append(request.url.path)
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://existing.invalid/hook"}})
        bot = Bot(TOKEN, OWNER, transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(bot.close)
        with self.assertRaises(BotError):
            await bot.require_polling()
        self.assertEqual(len(requests), 1)

    async def test_rate_limit_delays_subsequent_api_requests(self):
        attempts = []
        def handler(request):
            attempts.append(time.monotonic())
            if len(attempts) == 1:
                return httpx.Response(429, json={"ok": False, "error_code": 429, "parameters": {"retry_after": 1}})
            return httpx.Response(200, json={"ok": True, "result": {"id": 123456789, "username": "test_bot", "is_bot": True}})
        bot = Bot(TOKEN, OWNER, transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(bot.close)
        with self.assertRaises(BotError):
            await bot.identity()
        await bot.identity()
        self.assertGreaterEqual(attempts[1] - attempts[0], 0.9)


class SetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_pairs_owner_and_persists_encrypted_config_and_cursor(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = Vault(Path(temporary) / "data", PASSWORD, create=True)
            def handler(request):
                method = request.url.path.rsplit('/', 1)[-1]
                results = {
                    "getMe": {"id": 123456789, "username": "test_bot", "is_bot": True, "can_connect_to_business": True},
                    "getWebhookInfo": {"url": ""},
                    "getUpdates": [{"update_id": 55, "message": message(chat=OWNER, sender=OWNER, text="/start test-challenge")}],
                    "getChat": {"id": OWNER, "type": "private"}, "sendMessage": {},
                }
                return httpx.Response(200, json={"ok": True, "result": results[method]})
            def bot_factory(token, owner_id=None):
                return Bot(token, owner_id, transport=httpx.MockTransport(handler))
            args = SimpleNamespace(retention_days=7, max_media_mb=20, max_archive_mb=1024)
            output = StringIO()
            with patch('telegram_vault.cli.Bot', side_effect=bot_factory), \
                    patch('telegram_vault.cli.secret', return_value=TOKEN), \
                    patch('telegram_vault.cli.secrets.token_urlsafe', return_value='test-challenge'), \
                    patch('builtins.input', return_value='ДА'), redirect_stdout(output):
                await setup(vault, args)
            config = vault.read_json("config")
            self.assertEqual(config["owner_id"], OWNER)
            self.assertEqual(config["bot_id"], 123456789)
            self.assertNotIn("api_id", config)
            self.assertNotIn(TOKEN, output.getvalue())
            self.assertNotIn(TOKEN.encode(), (vault.root / "config.enc").read_bytes())
            store = Store(vault)
            try:
                self.assertEqual(store.offset(), 56)
            finally:
                store.close()

    async def test_declined_owner_confirmation_does_not_save_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = Vault(Path(temporary) / "data", PASSWORD, create=True)
            bot = SimpleNamespace(close=AsyncMock())
            pair = ({"id": 123456789}, {"id": OWNER, "first_name": "Person"}, 56)
            with patch('telegram_vault.cli.Bot', return_value=bot), \
                    patch('telegram_vault.cli.secret', return_value=TOKEN), \
                    patch('telegram_vault.cli.pair_owner', new=AsyncMock(return_value=pair)), \
                    patch('builtins.input', return_value='НЕТ'), redirect_stdout(StringIO()):
                with self.assertRaises(MonitorError):
                    await setup(vault, SimpleNamespace())
            self.assertFalse((vault.root / 'config.enc').exists())

    async def test_token_rotation_requires_same_bot_and_preserves_owner(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = Vault(Path(temporary) / "data", PASSWORD, create=True)
            vault.write_json("config", {"bot_id": 123456789, "owner_id": OWNER, "bot_token": TOKEN})
            token = "123456789:NEW_TEST_TOKEN_0123456789abcdef"
            for bot_id in (999999999, 123456789):
                bot = SimpleNamespace(identity=AsyncMock(return_value={"id": bot_id}),
                                      verify_owner=AsyncMock(), close=AsyncMock())
                with patch('telegram_vault.cli.Bot', return_value=bot), \
                        patch('telegram_vault.cli.secret', return_value=token), redirect_stdout(StringIO()):
                    if bot_id != 123456789:
                        with self.assertRaises(MonitorError):
                            await update_token(vault)
                        self.assertEqual(vault.read_json('config')['bot_token'], TOKEN)
                    else:
                        await update_token(vault)
                        self.assertEqual(vault.read_json('config')['bot_token'], token)
                        self.assertEqual(vault.read_json('config')['owner_id'], OWNER)


class PairingTests(unittest.TestCase):
    def test_owner_must_send_fresh_unforwarded_private_challenge(self):
        now = time.time()
        valid = {"message": message(chat=OWNER, sender=OWNER, text="/start challenge")}
        self.assertEqual(pairing_owner(valid, "challenge", now)["id"], OWNER)
        for changed in [{"text": "/start wrong"}, {"date": 0}, {"forward_origin": {"type": "user"}},
                        {"chat": {"id": -100, "type": "group"}}, {"from": {"id": PERSON}},
                        {"via_bot": {"id": 3}}]:
            update = {"message": {**valid["message"], **changed}}
            self.assertIsNone(pairing_owner(update, "challenge", now))

    def test_long_unicode_notifications_stay_below_telegram_limits(self):
        record = record_of(message(text="😀" * 4096))
        parts = notification_parts(record, "none", "deleted", PERSON)
        self.assertTrue(all(len(part.encode("utf-16-le")) // 2 <= 4096 for part in parts))


if __name__ == "__main__":
    unittest.main()
