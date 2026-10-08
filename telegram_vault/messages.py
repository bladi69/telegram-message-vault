"""Normalize only the content required for the owner's private archive."""

from datetime import datetime, timezone


REPLY_FILTER = "protected-media-v1"
EXPIRING_MEDIA_KINDS = {"photo", "video", "voice", "video_note"}


def expiring_reply_candidate(message: dict, reply: dict) -> bool:
    """Conservative inference: Bot API does not expose a media TTL flag.

    Self-destruct media cannot be saved, which becomes has_protected_content
    in Bot API. A protected chat also sets this on the ordinary outer reply;
    reject that ambiguous case rather than copy its ordinary attachments.
    The caller must additionally reject originals received as normal updates.
    """
    media = media_of(reply)
    return (reply.get("has_protected_content") is True
            and not message.get("has_protected_content")
            and not reply.get("forward_origin")
            and media is not None and media["kind"] in EXPIRING_MEDIA_KINDS)


def filtered_reply_record(record: dict) -> bool:
    """Only records admitted by the current filter can leave the reply queue."""
    media = record.get("media")
    return (record.get("reply_filter") == REPLY_FILTER
            and record.get("received_as_message") is False
            and record.get("protected") is True
            and isinstance(media, dict) and media.get("kind") in EXPIRING_MEDIA_KINDS)


def reply_diagnostic(message: dict, reply: dict, *, number: int, previous: str, accepted: bool) -> str:
    """Describe schema/flags only; never include arbitrary field values."""
    def flag(data, name):
        if name not in data:
            return "нет поля"
        if data[name] is True:
            return "true"
        if data[name] is False:
            return "false"
        return "другой тип"

    def fields(data):
        names = sorted(key for key in data if isinstance(key, str) and key.isascii()
                       and key.isidentifier() and len(key) <= 40)
        return ", ".join(names[:40])[:600] or "нет"

    media = media_of(reply)
    media_fields = set()
    for kind in ("photo", "video", "voice", "video_note", "audio", "document", "animation", "sticker"):
        item = reply.get(kind)
        if isinstance(item, dict):
            media_fields.update(item)
        elif isinstance(item, list):
            for entry in item:
                if isinstance(entry, dict):
                    media_fields.update(entry)
    return (f"Диагностика ответа #{number}\n"
            f"Тип вложения: {media['kind'] if media else 'нет доступного файла'}\n"
            f"Защита оригинала (has_protected_content): {flag(reply, 'has_protected_content')}\n"
            f"Защита вашего ответа: {flag(message, 'has_protected_content')}\n"
            f"Спойлер оригинала: {flag(reply, 'has_media_spoiler')}\n"
            f"Оригинал в архиве до ответа: {previous}\n"
            f"Копирование по фильтру: {'разрешено' if accepted else 'пропущено'}\n"
            f"Поля оригинала: {fields(reply)}\n"
            f"Поля вложения: {fields(media_fields)}\n"
            "Отчёт содержит только названия полей и признаки. Текста, имён, ID и файла в нём нет.")


def user_name(user: dict) -> str:
    name = " ".join(str(user.get(key, "")) for key in ("first_name", "last_name")).strip()
    if user.get("username"):
        name += f" (@{user['username']})"
    return name or f"Пользователь {user.get('id', '?')}"


def media_of(message: dict) -> dict | None:
    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        photo = max(photos, key=lambda p: p.get("width", 0) * p.get("height", 0))
        if photo.get("file_id"):
            return {"kind": "photo", "file_id": photo["file_id"], "size": photo.get("file_size")}
    for kind in ("video", "voice", "audio", "video_note", "document", "animation", "sticker"):
        item = message.get(kind)
        if isinstance(item, dict) and item.get("file_id"):
            return {"kind": kind if kind not in {"animation", "sticker"} else "document",
                    "file_id": item["file_id"], "size": item.get("file_size")}
    return None


def record_of(message: dict) -> dict:
    chat = message["chat"]
    author = message.get("from", {})
    text = message.get("text") or message.get("caption") or ""
    if not text and message.get("poll"):
        text = "[Опрос] " + str(message["poll"].get("question", ""))
    if not text and message.get("contact"):
        text = "[Контакт] " + user_name(message["contact"])
    if not text and message.get("location"):
        location = message["location"]
        text = f"[Геопозиция] {location.get('latitude')}, {location.get('longitude')}"
    if not text and not media_of(message):
        text = "[Сообщение без текста или неподдерживаемое содержимое]"
    return {"chat_title": user_name(chat), "author": user_name(author),
            "author_id": author.get("id"), "sent": int(message.get("date", 0)),
            "text": str(text)[:32768], "media": media_of(message),
            "protected": bool(message.get("has_protected_content")),
            "edit_date": message.get("edit_date", 0)}


def notification_parts(record: dict, state: str, kind: str, chat_id: int) -> list[str]:
    heading = "Удалено сообщение" if kind == "deleted" else "Вложение из сообщения, на которое вы ответили"
    sent = datetime.fromtimestamp(record["sent"], timezone.utc).strftime("%d.%m.%Y %H:%M:%S UTC")
    body = (f"{heading}\nПереписка: {record['chat_title']} (ID {chat_id})\n"
            f"Автор: {record['author']} (ID {record['author_id']})\nОтправлено: {sent}\n")
    if kind == "deleted":
        body += "Кто удалил: Telegram не сообщает.\n"
    if record.get("media"):
        descriptions = {"ready": "файл сохранён", "too_large": "превышен лимит скачивания",
                        "unavailable": "Telegram не предоставил файл или загрузка не удалась",
                        "quota": "превышен лимит архива"}
        body += f"Вложение: {descriptions.get(state, 'файл не сохранён')}.\n"
    body += "\nТекст сообщения:\n" + (record["text"] or "[Без текста]")
    return [body[pos:pos + 1900] for pos in range(0, len(body), 1900)]
