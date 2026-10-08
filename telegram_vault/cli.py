import argparse
import asyncio
import getpass
import logging
import os
from pathlib import Path
import resource
import secrets
import sys
import time

from .bot import Bot, BotError
from .messages import user_name
from .runner import MonitorError, Runner, fatal_bot_error
from .store import Store
from .vault import Vault, VaultError, data_lock


def secret(prompt: str) -> str:
    if not sys.stdin.isatty():
        raise VaultError("Секреты нужно вводить в интерактивном терминале.")
    return getpass.getpass(prompt)


def pairing_owner(update: dict, challenge: str, started: float):
    message = update.get("message", {})
    sender = message.get("from", {})
    chat = message.get("chat", {})
    if (message.get("text") == f"/start {challenge}" and chat.get("type") == "private"
            and isinstance(sender.get("id"), int) and sender["id"] > 0
            and chat.get("id") == sender["id"] and not sender.get("is_bot")
            and not message.get("forward_origin") and not message.get("via_bot")
            and message.get("date", 0) >= int(started) - 5):
        return sender
    return None


async def pair_owner(bot: Bot):
    identity = await bot.identity()
    if identity.get("can_connect_to_business") is not True:
        raise MonitorError("Сначала включите Secretary Mode / Business Mode для этого бота в BotFather.")
    await bot.require_polling()
    challenge = secrets.token_urlsafe(24)
    started = time.time()
    print(f"Откройте ссылку со своего аккаунта Telegram и нажмите «Начать»:\n"
          f"https://t.me/{identity['username']}?start={challenge}\n"
          "Если кнопка не отправила команду, отправьте этому боту:\n"
          f"/start {challenge}\nСсылка действует 10 минут.", flush=True)
    offset = None
    while time.time() - started < 600:
        updates = await bot.updates(offset, timeout=10)
        for update in updates:
            offset = update["update_id"] + 1
            owner = pairing_owner(update, challenge, started)
            if owner:
                return identity, owner, offset
    raise MonitorError("Время подтверждения истекло. Повторите setup и откройте новую ссылку.")


async def setup(vault: Vault, args):
    if (vault.root / "config.enc").exists():
        raise MonitorError("Настройка уже выполнена. Для запуска используйте run.")
    token = secret("Токен вашего бота из BotFather (ввод скрыт): ").strip()
    bot = Bot(token)
    try:
        identity, owner, offset = await pair_owner(bot)
        name = "".join(char for char in user_name(owner) if char.isprintable())[:200]
        print(f"Получено подтверждение от: {name}. Telegram ID: {owner['id']}.")
        if input("Если это ваш аккаунт, введите ДА: ").strip().upper() != "ДА":
            raise MonitorError("Привязка отменена. Настройки не сохранены.")
        bot.owner_id = owner["id"]
        await bot.verify_owner()
        config = {"bot_token": token, "bot_id": identity["id"], "bot_username": identity["username"],
                  "owner_id": owner["id"], "retention_days": args.retention_days,
                  "max_media_bytes": args.max_media_mb * 1024**2,
                  "max_archive_bytes": args.max_archive_mb * 1024**2,
                  "save_replies": True}
        vault.write_json("config", config)
        store = Store(vault, retention_days=config["retention_days"], max_bytes=config["max_archive_bytes"])
        try:
            store.set_offset(offset)
        finally:
            store.close()
        await bot.send_text("Настройка завершена. Подключите этого бота в Настройки → Автоматизация чатов, "
                            "выберите одну тестовую переписку и запустите программу на сервере. "
                            "Для проверки работы отправьте /status.")
        print("Настройка завершена. Данные сохранены в зашифрованном виде. Теперь выполните run.")
    finally:
        await bot.close()


async def run(vault: Vault):
    config = vault.read_json("config")
    bot = Bot(config["bot_token"], config["owner_id"])
    store = None
    try:
        identity = await bot.identity()
        if identity["id"] != config["bot_id"]:
            raise MonitorError("Токен относится к другому боту.")
        if identity.get("can_connect_to_business") is not True:
            raise MonitorError("Включите Secretary Mode / Business Mode для бота в BotFather.")
        await bot.require_polling()
        await bot.verify_owner()
        store = Store(vault, retention_days=config["retention_days"], max_bytes=config["max_archive_bytes"])
        await Runner(bot, store, config).run()
    finally:
        if store:
            store.close()
        await bot.close()


async def update_token(vault: Vault):
    config = vault.read_json("config")
    token = secret("Новый токен того же бота из BotFather (ввод скрыт): ").strip()
    bot = Bot(token, config["owner_id"])
    try:
        identity = await bot.identity()
        if identity["id"] != config["bot_id"]:
            raise MonitorError("Это другой бот. Токен в хранилище не изменён.")
        await bot.verify_owner()
        config["bot_token"] = token
        vault.write_json("config", config)
        print("Токен обновлён в зашифрованном хранилище. Теперь запустите сервис.")
    finally:
        await bot.close()


def read_password(args):
    if args.systemd_credential:
        if args.command == "setup":
            raise VaultError("Первую настройку выполните вручную без --systemd-credential.")
        directory = os.environ.get("CREDENTIALS_DIRECTORY")
        if not directory:
            raise VaultError("systemd не передал пароль хранилища.")
        path = Path(directory) / "vault-password"
        if path.is_symlink() or not path.is_file():
            raise VaultError("systemd не передал пароль хранилища.")
        return path.read_text().rstrip("\r\n")
    password = secret("Пароль нового зашифрованного хранилища (ввод скрыт): ")
    if args.command == "setup" and not (args.data_dir / "key.vault").exists():
        if password != secret("Повторите пароль хранилища: "):
            raise VaultError("Пароли не совпали.")
    return password


def parser():
    result = argparse.ArgumentParser(description="Архив и уведомления через Автоматизацию чатов Telegram.")
    result.add_argument("command", choices=["setup", "run", "update-token"])
    result.add_argument("--data-dir", type=Path, default=Path("~/.local/share/telegram-message-vault"))
    result.add_argument("--systemd-credential", action="store_true")
    result.add_argument("--retention-days", type=int, choices=range(1, 31), default=7, metavar="1..30")
    result.add_argument("--max-media-mb", type=int, choices=range(1, 21), default=20, metavar="1..20")
    result.add_argument("--max-archive-mb", type=int, choices=range(1, 4097), default=1024, metavar="1..4096")
    return result


def main():
    args = parser().parse_args()
    if sys.platform != "linux" or os.getuid() == 0:
        print("Запускайте программу на Linux от отдельного пользователя, не от root.", file=sys.stderr)
        raise SystemExit(1)
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    logging.disable(logging.CRITICAL)
    args.data_dir = args.data_dir.expanduser().absolute()
    try:
        with data_lock(args.data_dir):
            password = read_password(args)
            vault = Vault(args.data_dir, password, create=args.command == "setup")
            del password
            if args.command == "setup":
                asyncio.run(setup(vault, args))
            elif args.command == "update-token":
                asyncio.run(update_token(vault))
            else:
                asyncio.run(run(vault))
    except KeyboardInterrupt:
        print("Программа остановлена.")
    except (VaultError, MonitorError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
    except BotError as error:
        try:
            fatal_bot_error(error)
        except MonitorError as fatal:
            print(str(fatal), file=sys.stderr)
        else:
            print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as error:
        print(f"Операция не выполнена ({type(error).__name__}). Секреты в журнал не записаны.", file=sys.stderr)
        raise SystemExit(1) from None
