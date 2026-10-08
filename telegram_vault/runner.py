"""Owner-bound long polling, durable downloads and private notifications."""

import asyncio
import time

from .bot import BotError, FileTooLarge
from .messages import (REPLY_FILTER, expiring_reply_candidate, filtered_reply_record,
                       notification_parts, record_of, reply_diagnostic)


class MonitorError(Exception):
    pass


def owned_connection(connection: dict, owner_id: int) -> bool:
    return (isinstance(connection, dict) and connection.get("user", {}).get("id") == owner_id
            and connection.get("user_chat_id") == owner_id and connection.get("is_enabled") is True)


def fatal_bot_error(error: BotError):
    if error.code == 401:
        raise MonitorError("Telegram отклонил токен. Проверьте его в BotFather.") from None
    if error.code == 409:
        raise MonitorError("Этот бот уже запущен другим процессом или использует webhook. Оставьте один экземпляр.") from None


class Runner:
    def __init__(self, bot, store, config: dict):
        self.bot = bot
        self.store = store
        self.config = config
        self.owner_id = config["owner_id"]
        self.diagnostics_until = 0
        self.diagnostics_count = 0

    async def connection_allowed(self, connection_id: str, *, refresh=False) -> bool:
        if not isinstance(connection_id, str) or not connection_id or len(connection_id) > 512:
            return False
        connection = None if refresh else self.store.connection(connection_id)
        if connection is None:
            try:
                connection = await self.bot.connection(connection_id)
            except BotError as error:
                fatal_bot_error(error)
                if error.code in {400, 403}:
                    self.store.purge_connection(connection_id)
                    return False
                raise
            if connection.get("id") != connection_id or not owned_connection(connection, self.owner_id):
                self.store.purge_connection(connection_id)
                return False
            self.store.save_connection(connection)
        if not owned_connection(connection, self.owner_id):
            self.store.purge_connection(connection_id)
            return False
        return True

    def initial_media_state(self, record: dict) -> str:
        media = record["media"]
        if not media:
            return "none"
        size = media.get("size")
        if size is not None and int(size) > self.config["max_media_bytes"]:
            return "too_large"
        return "pending"

    async def process(self, update: dict):
        connection = update.get("business_connection")
        if isinstance(connection, dict):
            connection_id = connection.get("id")
            if not isinstance(connection_id, str) or not connection_id or len(connection_id) > 512:
                return
            if not owned_connection(connection, self.owner_id):
                self.store.purge_connection(connection_id)
                return
            # Telegram changes the connection ID when its settings change. Only
            # keep one current connection for the paired owner, purging old data.
            for old_id in self.store.connections():
                if old_id != connection_id:
                    self.store.purge_connection(old_id)
            old = self.store.connection(connection_id)
            if old and old != connection:
                self.store.purge_connection(connection_id)
            self.store.save_connection(connection)
            print("Автоматизация чатов подключена для владельца.", flush=True)
            return

        message = update.get("business_message") or update.get("edited_business_message")
        if isinstance(message, dict):
            connection_id = message.get("business_connection_id")
            chat = message.get("chat", {})
            if (chat.get("type") != "private" or not isinstance(chat.get("id"), int)
                    or chat["id"] <= 0 or chat["id"] == self.owner_id
                    or message.get("from", {}).get("is_bot")
                    or not isinstance(message.get("message_id"), int) or message["message_id"] <= 0):
                return
            if not await self.connection_allowed(connection_id):
                return
            key = self.store.key(connection_id, chat["id"], message["message_id"])
            record = record_of(message)
            record["received_as_message"] = True
            self.store.put(key, record, self.initial_media_state(record))
            # Self-destruct media is filtered out of standalone Bot API updates.
            # A normal update is evidence against our reply-only inference.
            self.store.cancel_reply(key)
            reply = message.get("reply_to_message")
            # Only an actual sent reply from the paired owner triggers a copy.
            # Replies by the other party, forwards and messages to this bot do not.
            if (self.config["save_replies"] and message.get("from", {}).get("id") == self.owner_id
                    and not message.get("forward_origin") and isinstance(reply, dict)
                    and reply.get("chat", {}).get("type") == "private"
                    and reply.get("chat", {}).get("id") == chat["id"]
                    and isinstance(reply.get("message_id"), int) and reply["message_id"] > 0
                    and not reply.get("from", {}).get("is_bot")):
                reply_key = self.store.key(connection_id, chat["id"], reply["message_id"])
                existing = self.store.get(reply_key)
                # Legacy records have no provenance. Fail closed for them too.
                saved = self.store.record(existing) if existing else None
                accepted = (expiring_reply_candidate(message, reply)
                            and (saved is None or filtered_reply_record(saved)))
                if accepted:
                    reply_record = record_of(reply)
                    reply_record["received_as_message"] = False
                    reply_record["reply_filter"] = REPLY_FILTER
                    self.store.put(reply_key, reply_record, self.initial_media_state(reply_record), from_reply=True)
                    self.store.queue(reply_key, "reply")
                if time.monotonic() < self.diagnostics_until and self.diagnostics_count < 10:
                    self.diagnostics_count += 1
                    previous = ("нет" if saved is None else "обычное событие" if saved.get("received_as_message") is True
                                else "ответ по фильтру" if filtered_reply_record(saved) else "старая запись без признаков")
                    await self.bot.send_text(reply_diagnostic(message, reply, number=self.diagnostics_count,
                                                              previous=previous, accepted=accepted),
                                             protect_content=False)
            return

        deleted = update.get("deleted_business_messages")
        if isinstance(deleted, dict):
            connection_id = deleted.get("business_connection_id")
            chat = deleted.get("chat", {})
            if chat.get("type") != "private" or not isinstance(chat.get("id"), int) or chat["id"] <= 0:
                return
            if not await self.connection_allowed(connection_id):
                return
            for message_id in deleted.get("message_ids", []):
                if isinstance(message_id, int) and message_id > 0:
                    self.store.mark_deleted(self.store.key(connection_id, chat["id"], message_id))
            return

        message = update.get("message")
        if (isinstance(message, dict) and message.get("chat", {}).get("type") == "private"
                and message.get("chat", {}).get("id") == self.owner_id
                and message.get("from", {}).get("id") == self.owner_id
                and not message.get("forward_origin")):
            words = (message.get("text") or "").split(maxsplit=1)
            command = words[0].split("@", 1)[0] if words else ""
            if command == "/diagnostics":
                if len(words) > 1 and words[1].strip().lower() == "off":
                    self.diagnostics_until = 0
                    await self.bot.send_text("Диагностика ответов выключена.", protect_content=False)
                else:
                    self.diagnostics_until = time.monotonic() + 600
                    self.diagnostics_count = 0
                    await self.bot.send_text("Диагностика ответов включена на 10 минут, максимум 10 отчётов.\n"
                                             "Ответьте в выбранной переписке на новое обычное фото, затем на новое фото "
                                             "на один просмотр. Здесь появятся только признаки без текста, имён, ID и файлов.\n"
                                             "Выключить раньше: /diagnostics off", protect_content=False)
            elif command in {"/status", "/start", "/help"}:
                active = sum(owned_connection(self.store.connection(x), self.owner_id) for x in self.store.connections())
                await self.bot.send_text(
                    f"Программа работает. Подключений автоматизации: {active}.\n"
                    f"Сообщений в архиве: {self.store.count()}. Хранение: {self.config['retention_days']} дн.\n"
                    "Для сохранения самоуничтожающегося вложения отправьте ответ на него в выбранной переписке.\n"
                    "Обычные вложения при ответе не копируются. Неоднозначные случаи пропускаются; "
                    "файл на один просмотр может быть недоступен.\n"
                    "Проверить признаки без содержимого: /diagnostics (на 10 минут)."
                )

    async def poll(self):
        while True:
            try:
                updates = await self.bot.updates(self.store.offset())
                for update in updates:
                    update_id = update.get("update_id")
                    if not isinstance(update_id, int):
                        raise MonitorError("Telegram вернул некорректное событие.")
                    offset = self.store.offset()
                    if offset is not None and update_id < offset:
                        continue
                    await self.process(update)
                    # Advance only after durable archive/outbox writes. On a crash,
                    # replays are safe due to composite keys and sent tombstones.
                    self.store.set_offset(update_id + 1)
                if not updates:
                    await asyncio.sleep(0.2)
            except BotError as error:
                fatal_bot_error(error)
                await asyncio.sleep(error.retry_after)

    async def download_once(self) -> bool:
        row = self.store.next_download()
        if row is None:
            return False
        key = self.store.key(row["connection"], row["chat"], row["message"])
        try:
            if not await self.connection_allowed(row["connection"], refresh=True):
                return True
            media = self.store.record(row)["media"]
            async with asyncio.timeout(150):
                data = await self.bot.download(media["file_id"], max_bytes=self.config["max_media_bytes"])
            # A disconnect while downloading removes the row. A changed revision
            # cannot be overwritten by a delayed old download.
            self.store.finish_media(key, row["revision"], data=data)
        except FileTooLarge:
            self.store.finish_media(key, row["revision"], state="too_large")
        except (BotError, TimeoutError) as error:
            if isinstance(error, BotError):
                fatal_bot_error(error)
            delay = error.retry_after if isinstance(error, BotError) else 15
            permanent = isinstance(error, BotError) and error.code in {400, 403, 404}
            self.store.finish_media(key, row["revision"], retry_after=None if permanent else delay)
        return True

    async def downloads(self):
        while True:
            if not await self.download_once():
                await asyncio.sleep(0.5)

    async def notify_once(self) -> bool:
        row = self.store.next_notification()
        if row is None:
            return False
        key = self.store.key(row["connection"], row["chat"], row["message"])
        kind = row["kind"]
        if kind == "reply" and not filtered_reply_record(self.store.record(row)):
            self.store.cancel_reply(key)
            return True
        try:
            if not await self.connection_allowed(row["connection"], refresh=True):
                return True
            parts = notification_parts(self.store.record(row), row["media_state"], kind, row["chat"])
            step = row["step"]
            for index, part in enumerate(parts):
                if step <= index:
                    if self.store.get(key) is None or not self.store.queued(key, kind):
                        return True
                    await self.bot.send_text(part)
                    self.store.advance(key, kind, index + 1)
                    await asyncio.sleep(1.1)
            if row["media_state"] == "ready" and step <= len(parts):
                # A disconnect can happen while awaiting an HTTP request.
                current = self.store.get(key)
                if (current is None or not await self.connection_allowed(row["connection"], refresh=True)
                        or not self.store.queued(key, kind)):
                    return True
                await self.bot.send_media(self.store.record(row)["media"]["kind"], self.store.media(row))
                self.store.advance(key, kind, len(parts) + 1)
                await asyncio.sleep(1.1)
            self.store.complete(key, kind)
        except BotError as error:
            fatal_bot_error(error)
            self.store.retry_notification(key, kind, error.retry_after)
        return True

    async def notifications(self):
        while True:
            if not await self.notify_once():
                await asyncio.sleep(0.5)

    async def maintenance(self):
        while True:
            await asyncio.sleep(3600)
            self.store.expire()
            for connection_id in self.store.connections():
                try:
                    await self.connection_allowed(connection_id, refresh=True)
                except BotError as error:
                    fatal_bot_error(error)

    async def run(self):
        self.store.expire()
        # An upgrade must not send ordinary copies left by the older version.
        for row in self.store.reply_rows():
            if not filtered_reply_record(self.store.record(row)):
                self.store.cancel_reply(self.store.key(row["connection"], row["chat"], row["message"]))
        for connection_id in self.store.connections():
            await self.connection_allowed(connection_id, refresh=True)
        print("Программа запущена. Ожидаю сообщения из выбранных переписок.", flush=True)
        tasks = [asyncio.create_task(f()) for f in (self.poll, self.downloads, self.notifications, self.maintenance)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
