"""Restricted Bot API client: no calls that act on behalf of the user."""

import asyncio
import json
import re
import time
from urllib.parse import quote

import httpx


UPDATES = ["message", "business_connection", "business_message",
           "edited_business_message", "deleted_business_messages"]


class BotError(Exception):
    def __init__(self, message="Не удалось выполнить запрос к Telegram.", *, code=0, retry_after=30):
        super().__init__(message)
        self.code = code
        self.retry_after = max(1, int(retry_after))


class FileTooLarge(Exception):
    pass


def valid_token(token: str) -> bool:
    return bool(re.fullmatch(r"[0-9]{5,20}:[A-Za-z0-9_-]{20,100}", token))


class Bot:
    def __init__(self, token: str, owner_id: int | None = None, *, transport=None):
        if not valid_token(token):
            raise BotError("Некорректный формат токена бота.")
        self._token = token
        self._base = f"https://api.telegram.org/bot{token}/"
        self.owner_id = owner_id
        self._owner_verified = False
        self._pause_until = 0.0
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(75, connect=15),
                                      trust_env=False, follow_redirects=False, transport=transport)

    async def close(self):
        await self.http.aclose()

    async def wait_rate_limit(self):
        while self._pause_until > time.monotonic():
            await asyncio.sleep(min(60, self._pause_until - time.monotonic()))

    async def call(self, method: str, *, data=None, files=None):
        # A fixed allowlist avoids accidentally using a business connection to send,
        # read, delete messages, edit a profile, or access gifts and Stars.
        if method not in {"getMe", "getChat", "getWebhookInfo", "getUpdates",
                          "getBusinessConnection", "getFile", "sendMessage", "sendPhoto",
                          "sendVideo", "sendVoice", "sendAudio", "sendVideoNote", "sendDocument"}:
            raise BotError("Этот метод не используется программой.")
        if data and "business_connection_id" in data and method != "getBusinessConnection":
            raise BotError("Отправка от имени аккаунта запрещена в этой программе.")
        if method.startswith("send"):
            if not self._owner_verified or not data or data.get("chat_id") != self.owner_id:
                raise BotError("Отправка разрешена только проверенному владельцу.")
        await self.wait_rate_limit()
        try:
            async with self.http.stream("POST", self._base + method,
                                        **({"data": data, "files": files} if files else {"json": data or {}})) as response:
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > 8 * 1024**2:
                        raise BotError("Ответ Telegram превышает допустимый размер.")
                    content.extend(chunk)
                body = json.loads(content)
                if not isinstance(body, dict):
                    raise ValueError
                if response.status_code != 200 or body.get("ok") is not True:
                    code = int(body.get("error_code", response.status_code))
                    retry = (body.get("parameters") or {}).get("retry_after", 30)
                    error = BotError(code=code, retry_after=retry)
                    if code == 429:
                        self._pause_until = max(self._pause_until, time.monotonic() + error.retry_after)
                    raise error
                return body["result"]
        except BotError:
            raise
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            # Error text and request URLs may contain the token; never propagate them.
            raise BotError() from None

    async def identity(self):
        me = await self.call("getMe")
        if not me.get("is_bot") or not me.get("username"):
            raise BotError("Токен не соответствует Telegram-боту.")
        return me

    async def require_polling(self):
        info = await self.call("getWebhookInfo")
        if info.get("url"):
            raise BotError("У этого бота настроен webhook. Используйте отдельного бота без webhook.")

    async def verify_owner(self):
        if not isinstance(self.owner_id, int) or self.owner_id <= 0:
            raise BotError("Владелец бота не настроен.")
        chat = await self.call("getChat", data={"chat_id": self.owner_id})
        if chat.get("type") != "private" or chat.get("id") != self.owner_id:
            raise BotError("Получателем должен быть личный чат владельца.")
        self._owner_verified = True

    async def updates(self, offset: int | None, *, timeout=40):
        args = {"timeout": timeout, "limit": 20, "allowed_updates": UPDATES}
        if offset is not None:
            args["offset"] = offset
        updates = await self.call("getUpdates", data=args)
        if not isinstance(updates, list):
            raise BotError()
        return updates

    async def connection(self, connection_id: str):
        return await self.call("getBusinessConnection", data={"business_connection_id": connection_id})

    async def download(self, file_id: str, *, max_bytes: int):
        file = await self.call("getFile", data={"file_id": file_id})
        size = file.get("file_size")
        if size is not None and int(size) > max_bytes:
            raise FileTooLarge
        path = file.get("file_path", "")
        if (not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+", path)
                or path.startswith("/") or any(part in {"", ".", ".."} for part in path.split("/"))):
            raise BotError("Telegram не предоставил доступный файл.")
        url = f"https://api.telegram.org/file/bot{self._token}/{quote(path, safe='/')}"
        await self.wait_rate_limit()
        try:
            async with self.http.stream("GET", url) as response:
                if response.status_code != 200:
                    error = BotError(code=response.status_code, retry_after=response.headers.get("retry-after", 30))
                    if response.status_code == 429:
                        self._pause_until = max(self._pause_until, time.monotonic() + error.retry_after)
                    raise error
                length = response.headers.get("content-length")
                if length and int(length) > max_bytes:
                    raise FileTooLarge
                result = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    if len(result) + len(chunk) > max_bytes:
                        raise FileTooLarge
                    result.extend(chunk)
                if not result:
                    raise BotError("Пустое вложение.")
                return bytes(result)
        except (httpx.HTTPError, ValueError):
            raise BotError() from None

    async def send_text(self, text: str, *, protect_content: bool = True):
        await self.call("sendMessage", data={"chat_id": self.owner_id, "text": text,
                                             "protect_content": protect_content,
                                             "link_preview_options": {"is_disabled": True}})

    async def send_media(self, kind: str, content: bytes):
        options = {
            "photo": ("sendPhoto", "photo", "attachment.jpg", "image/jpeg"),
            "video": ("sendVideo", "video", "attachment.mp4", "video/mp4"),
            "voice": ("sendVoice", "voice", "attachment.ogg", "audio/ogg"),
            "audio": ("sendAudio", "audio", "attachment.mp3", "audio/mpeg"),
            "video_note": ("sendVideoNote", "video_note", "attachment.mp4", "video/mp4"),
            "document": ("sendDocument", "document", "attachment.bin", "application/octet-stream"),
        }
        if kind not in options or (kind == "photo" and len(content) > 10 * 1024**2):
            kind = "document"
        method, field, name, mime = options[kind]
        data = {"chat_id": self.owner_id, "protect_content": "true"}
        try:
            await self.call(method, data=data, files={field: (name, content, mime)})
        except BotError as error:
            if error.code != 400 or kind == "document":
                raise
            await self.call("sendDocument", data=data,
                            files={"document": (name, content, "application/octet-stream")})
