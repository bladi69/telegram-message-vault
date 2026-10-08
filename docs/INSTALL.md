# Установка на Linux-сервер

Инструкция рассчитана на новую установку на собственный сервер с доступом по SSH
и правами `sudo`. Примеры используют общие каталоги приложения и отдельного
системного пользователя; имя вашей SSH-учётной записи значения не имеет.

## 1. Проверьте требования

- Linux и Python 3.11 или новее. Проверенная среда: Ubuntu 24.04, Python 3.12.
- Для автозапуска: systemd 250 или новее и cgroup v2.
- Исходящий HTTPS-доступ к Telegram Bot API и PyPI. Входящий порт открывать не нужно.
- Собственный бот Telegram; к одному аккаунту подключается один бот автоматизации.

На Ubuntu/Debian установите необходимые пакеты:

```bash
sudo apt update
sudo apt install -y python3 python3-venv git
python3 --version
systemd --version
stat -fc %T /sys/fs/cgroup
```

Последняя команда для автозапуска с ограничением swap должна показать `cgroup2fs`.
Для другого дистрибутива установите эквивалентные пакеты его менеджером пакетов.

## 2. Создайте бота

Откройте официальный [BotFather](https://t.me/BotFather), отправьте `/newbot`
и выберите любое свободное имя. Сохраните токен в менеджере паролей.

В BotFather откройте `/mybots`, выберите созданного бота и включите **Secretary Mode**.
В некоторых интерфейсах пункт называется **Business Mode**; настройки также доступны
в мини-приложении BotFather. [Документация Telegram](https://core.telegram.org/bots/features#business-bots).

Используйте отдельного бота для этой программы: один токен нельзя одновременно обслуживать
другим процессом `getUpdates` или приложением с webhook.

## 3. Получите исходники

На странице репозитория нажмите **Code → HTTPS**, скопируйте адрес и вставьте его
на запрос первой команды:

```bash
read -r -p "HTTPS-адрес репозитория: " TMV_REPO_URL
git clone -- "$TMV_REPO_URL" telegram-message-vault
cd telegram-message-vault
```

Оставайтесь в каталоге репозитория до завершения установки: команды копирования
читают файлы из него. После установки запуск приложения не зависит от текущего каталога.

## 4. Создайте пользователя и установите программу

Код принадлежит root, архив — отдельному пользователю `telegram-vault`.
Следующие команды предназначены для первой установки:

```bash
sudo useradd --system --user-group --home-dir /var/lib/telegram-message-vault --shell /usr/sbin/nologin telegram-vault
sudo install -d -o root -g root -m 0755 /opt/telegram-message-vault
sudo install -d -o root -g root -m 0755 /opt/telegram-message-vault/telegram_vault
sudo install -o root -g root -m 0644 telegram_vault/*.py /opt/telegram-message-vault/telegram_vault/
sudo install -o root -g root -m 0644 start.py requirements.lock /opt/telegram-message-vault/
sudo python3 -m venv /opt/telegram-message-vault/.venv
sudo /opt/telegram-message-vault/.venv/bin/python -m pip install --require-hashes -r /opt/telegram-message-vault/requirements.lock
sudo install -d -o telegram-vault -g telegram-vault -m 0700 /var/lib/telegram-message-vault
sudo -u telegram-vault /opt/telegram-message-vault/.venv/bin/python /opt/telegram-message-vault/start.py --help
```

В конце должна появиться справка с командами `setup`, `run` и `update-token`.
Если пользователь или каталоги уже существуют после предыдущей установки,
сначала определите, на каком шаге она остановилась, вместо повторного создания.

## 5. Настройте архив и подтвердите владельца

```bash
sudo -u telegram-vault /opt/telegram-message-vault/.venv/bin/python /opt/telegram-message-vault/start.py setup --data-dir /var/lib/telegram-message-vault
```

Программа попросит пароль архива длиной не менее 16 символов, повтор пароля
и токен бота. Это отдельный пароль архива. Ввод пароля и токена скрыт.

Затем откройте одноразовую ссылку из терминала со своего Telegram-аккаунта
и нажмите **«Начать»**. Если кнопка не отправила команду, отправьте боту
показанную команду `/start …`. Ссылка действует 10 минут.

В терминале проверьте показанный аккаунт и подтвердите его словом **ДА**.
После этого появится сообщение об успешной настройке и подтверждение в личном чате бота.

При первой настройке можно сразу изменить лимиты, например:

```bash
sudo -u telegram-vault /opt/telegram-message-vault/.venv/bin/python /opt/telegram-message-vault/start.py setup --data-dir /var/lib/telegram-message-vault --retention-days 14 --max-media-mb 10 --max-archive-mb 512
```

Выберите один из вариантов `setup`. Параметры сохраняются в зашифрованной конфигурации;
повторный `setup` существующий архив не перенастраивает.

## 6. Подключите личные переписки

В Telegram откройте **Настройки → Автоматизация чатов**, укажите своего бота
и сначала выберите одну тестовую личную переписку. Расположение настройки
может отличаться между версиями клиентов.

Отключите ненужные права: ответы от имени аккаунта, удаление сообщений,
отметку прочитанного, управление профилем, историями, подарками и Stars.
Программа эти действия не выполняет. Право `can_read_messages` означает
возможность отмечать сообщения прочитанными, а не получать события переписки.
[Права ботов](https://core.telegram.org/bots/api#businessbotrights).

По текущей документации Telegram для подключения не требуется Premium.
Уже подключённый бот другого приложения будет заменён выбранным ботом.
[Подключённые боты](https://core.telegram.org/api/bots/connected-business-bots).

## 7. Проверьте ручной запуск

```bash
sudo -u telegram-vault /opt/telegram-message-vault/.venv/bin/python /opt/telegram-message-vault/start.py run --data-dir /var/lib/telegram-message-vault
```

Введите пароль архива и дождитесь сообщения «Программа запущена».
Оставьте терминал открытым. В личном чате бота отправьте `/status`.
После нового сообщения в выбранной переписке должно отображаться активное подключение.

Проверьте три сценария на несекретных тестовых данных:

1. Собеседник отправляет новый текст, затем удаляет его для обоих. Бот присылает
   уведомление с текстом и автором. Перед проверкой фото дайте программе время скачать файл.
2. Вы отвечаете на новое обычное фото. Немедленная копия по ответу не приходит.
3. Собеседник отправляет новое фото на один просмотр. До открытия отправьте
   реплику через **«Ответить»**. Если Telegram предоставил файл и фильтр его допустил,
   копия приходит в бот. Одного выбора сообщения недостаточно.

Видео, голосовые и вложения с исчезновением после открытия проверьте отдельно.
Для сравнения признаков используйте `/diagnostics`; отчёты доступны для копирования
и не содержат текстов, имён, ID или файлов. Завершите режим `/diagnostics off`.

## 8. Завершите ручной запуск

Нажмите **Ctrl+C** в терминале программы. При настройке автозапуска ручной
экземпляр должен быть остановлен, иначе оба процесса будут конфликтовать.

## 9. Сохраните пароль для автозапуска

systemd зашифрует пароль ключом сервера и передаст его только при запуске службы.
Администратор/root сервера способен его расшифровать. Отдельную копию пароля
сохраните в менеджере паролей.

```bash
sudo install -d -m 0700 /etc/credstore.encrypted
sudo systemd-creds setup
sudo -v
set -o pipefail
sudo systemd-ask-password --echo=no --timeout=0 "Пароль архива Telegram Message Vault:" | sudo systemd-creds encrypt --with-key=host --name=vault-password - /etc/credstore.encrypted/telegram-message-vault-password
sudo chmod 0600 /etc/credstore.encrypted/telegram-message-vault-password
```

На запрос введите тот же пароль, который использовали при `setup`.
Пароль не передаётся аргументом команды и не записывается в историю терминала.

Предупреждение `not located on encrypted media, using anyway` означает, что systemd
не обнаружил шифрование диска с ключом. Если затем сообщается `host key set up`,
ключ создан. Полная копия диска с ключом позволяет расшифровать пароль автозапуска.
[Хранение ключей systemd](https://systemd.io/CREDENTIALS/#encryption).

## 10. Включите сервис

Выполните из каталога скачанного репозитория:

```bash
sudo install -o root -g root -m 0644 deploy/telegram-message-vault.service /etc/systemd/system/telegram-message-vault.service
sudo systemctl daemon-reload
sudo systemctl enable --now telegram-message-vault
sudo systemctl status telegram-message-vault --no-pager
sudo journalctl -u telegram-message-vault -n 30 --no-pager
```

Ожидается **active (running)** и сообщение запуска в журнале. Повторите `/status`
и проверку новым сообщением. После этого можно закрыть SSH-терминал:
сервис продолжит работать и запустится после перезагрузки.

## 11. Добавьте нужные чаты

Расширьте выбор чатов в настройках автоматизации Telegram. Изменение подключения
может очистить локальный архив предыдущего подключения; новые события сохраняются
уже с новыми настройками. Проверяйте новым сообщением после изменения выбора.

Чаты, в которых управление ботом приостановлено, могут не присылать события.
Списки папок аккаунта не синхронизируются автоматически.

Дальнейшие команды, обновление, замена токена и устранение ошибок описаны
в [руководстве по эксплуатации](USAGE.md).
