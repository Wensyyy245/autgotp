"""FunPay Cardinal. Управление в личном чате с ботом по команде /gpt."""
from __future__ import annotations

import calendar
import logging
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

NAME = "ChatGPT Plus"
VERSION = "1.1.0"
DESCRIPTION = "Приветствие, выдача на месяц, автозамена, инструкция и помощь. Настройка через /gpt."
CREDITS = "Codex"
UUID = "1f095caa-63a3-4237-81a4-2ba71a858cec"
SETTINGS_PAGE = False
BIND_TO_DELETE = None

LOG = logging.getLogger("FPC.chatgpt_plus")
STORAGE = Path("storage/plugins/chatgpt_plus")
PREFIX = "gptplus:"
STATE = PREFIX + "edit"
MSK = timezone(timedelta(hours=3))
GOOD = {"PAID", "CLOSED"}
REVOKED = {"REFUNDED", "PARTIALLY_REFUNDED", "UNPAID"}
COMMANDS = ("!замена", "!инструкция", "!помощь")
GREETING = (
    "Привет! Все аккаунты выдаются автоматически. Можешь покупать сразу, "
    "ждать моего ответа не нужно. После оплаты пришлю сюда инструкцию по входу и использованию."
)
REPLACEMENT_PREFIX = "Вот ваш замененный аккаунт: "
MENU = (
    "Команды в этом чате\n"
    "!замена — запросить замену\n"
    "!инструкция — как войти в аккаунт\n"
    "!помощь — позвать продавца"
)
INSTRUCTION = (
    "Как войти в ChatGPT\n"
    "1. Откройте https://chatgpt.com/ и нажмите «Войти».\n"
    "2. Введите адрес электронной почты.\n"
    "3. Нажмите «Далее». Не переходите сразу на 2fa.live.\n"
    "4. Выберите «Продолжить с паролем».\n"
    "5. Введите пароль.\n"
    "6. После ввода пароля получите код в приложении-аутентификаторе. Если используете "
    "2fa.live, введите выданный ключ 2FA и нажмите Submit. Учтите, что с этим ключом "
    "сторонний сервис сможет создавать коды входа. Не вводите там почту и пароль.\n"
    "7. Внизу появится шестизначный код. Введите его на сайте ChatGPT, чтобы войти."
)
HELP_OK = "Продавцу уже отправлено ваше обращение, ждите ответа."
HELP_FAILED = "Не удалось уведомить продавца. Напишите о проблеме прямо в этом чате."


@contextmanager
def database(cardinal):
    """Разные профили FunPay не используют общие настройки и заказы."""
    seller = int(cardinal.account.id)
    if seller <= 0:
        raise ValueError("Профиль FunPay ещё не загружен")
    STORAGE.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = STORAGE / f"{seller}.sqlite3"
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete = ON")
        db.execute("""CREATE TABLE IF NOT EXISTS settings (
            id INTEGER PRIMARY KEY CHECK(id=1), owner INTEGER, enabled INTEGER DEFAULT 0,
            scope TEXT DEFAULT 'аккаунты', main TEXT DEFAULT '', replacement TEXT DEFAULT '',
            instruction TEXT DEFAULT '', auto_replace INTEGER NOT NULL DEFAULT 1)""")
        db.execute("""CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY, buyer INTEGER, username TEXT, chat TEXT, expires INTEGER,
            eligible INTEGER, revoked INTEGER DEFAULT 0, last_help INTEGER DEFAULT 0,
            last_manual INTEGER DEFAULT 0, last_replace INTEGER DEFAULT 0)""")
        db.execute("CREATE INDEX IF NOT EXISTS by_buyer ON orders(buyer, expires)")
        db.execute("CREATE TABLE IF NOT EXISTS presale_seen (buyer INTEGER PRIMARY KEY)")
        db.execute("INSERT OR IGNORE INTO settings(id) VALUES(1)")
        if "auto_replace" not in {row["name"] for row in db.execute("PRAGMA table_info(settings)")}:
            db.execute("ALTER TABLE settings ADD COLUMN auto_replace INTEGER NOT NULL DEFAULT 1")
            # В 1.0 при выключенной выдаче у всех заказов eligible=0, даже у аккаунтов.
            # Для них подкатегорию подтвердит FunPay при первой попытке замены.
            db.execute("UPDATE orders SET eligible=NULL WHERE eligible=0")
        yield db


def settings(db):
    return db.execute("SELECT * FROM settings WHERE id=1").fetchone()


def expires_at(when):
    # FunPayAPI возвращает московское время без tzinfo.
    when = when or datetime.now(MSK)
    if when.tzinfo is None:
        when = when.replace(tzinfo=MSK)
    year = when.year + (when.month == 12)
    month = when.month % 12 + 1
    day = min(when.day, calendar.monthrange(year, month)[1])
    return int(when.replace(year=year, month=month, day=day).timestamp())


def category(order):
    """Используем категорию продажи. В описании лота могут быть поля покупателя."""
    sub = getattr(order, "subcategory", None)
    parent = getattr(sub, "category", None)
    game, _, section = (getattr(order, "subcategory_name", "") or "").partition(",")
    if parent is not None:
        game = parent.name
    if sub is not None:
        section = sub.name
    chatgpt = getattr(parent, "id", None) == 334 or game.strip().casefold() == "chatgpt"
    accounts = getattr(sub, "id", None) == 1355 or section.strip().casefold() in {
        "аккаунты", "accounts", "акаунти"
    }
    return chatgpt, accounts


def notify(c, order, reason):
    """В заголовок и ссылку попадают только данные заказа, без текста выдачи."""
    tg = c.telegram
    with database(c) as db:
        owner = settings(db)["owner"]
    if not tg or owner not in tg.authorized_users:
        LOG.warning("ChatGPT Plus: для уведомлений откройте /gpt в личном чате Cardinal.")
        return False
    oid, username, chat = (escape(str(order[k])) for k in ("id", "username", "chat"))
    text = (f"<b>ChatGPT · {reason}</b>\nПокупатель {username}\n"
            f'<a href="https://funpay.com/orders/{oid}/">Заказ #{oid}</a> · '
            f'<a href="https://funpay.com/chat/?node={chat}">Открыть чат</a>')
    try:
        return bool(tg.bot.send_message(owner, text, disable_web_page_preview=True))
    except Exception as exc:
        LOG.warning("ChatGPT Plus: Telegram недоступен (%s).", type(exc).__name__)
        return False


def send(c, order, text):
    # Всегда адресуем ответ чату из продажи, даже если событие содержит другой ID.
    chat = order["chat"]
    try:
        ok = c.send_message(int(chat) if chat.isdigit() else chat, text, order["username"],
                            interlocutor_id=order["buyer"], watermark=False)
        if ok:
            return True
    except Exception as exc:
        LOG.warning("ChatGPT Plus: ошибка FunPay (%s).", type(exc).__name__)
    LOG.warning("ChatGPT Plus: нет подтверждения отправки по заказу #%s.", order["id"])
    notify(c, order, "Проверьте чат. FunPay не подтвердил отправку сообщения")
    return False


def node(c, buyer):
    first, second = sorted((int(c.account.id), buyer))
    return f"users-{first}-{second}"


def blocked(c, name):
    return getattr(c, "bl_delivery_enabled", False) and name in c.blacklist


def new_order(c, event):
    o = event.order
    if o.status.name not in GOOD or o.id == "ADTEST" or not o.buyer_id or not o.chat_id:
        return
    is_gpt, accounts = category(o)
    if not is_gpt or blocked(c, o.buyer_username) or o.buyer_id == c.account.id:
        return
    chat = str(o.chat_id)
    if not chat.isdigit() and chat != node(c, o.buyer_id):
        return
    expires = expires_at(getattr(o, "date", None))
    if expires <= time.time():
        return
    lot = getattr(event, "lot_id", None)
    with database(c) as db:
        db.execute("DELETE FROM orders WHERE expires<=?", (int(time.time()),))
        cfg = settings(db)
        scope = cfg["scope"]
        matches = accounts if scope == "аккаунты" else str(lot) in scope.split(",")
        inserted = db.execute(
            "INSERT OR IGNORE INTO orders(id,buyer,username,chat,expires,eligible) VALUES(?,?,?,?,?,?)",
            (o.id, o.buyer_id, o.buyer_username, chat, expires, matches))
        if not inserted.rowcount:
            return
        order = db.execute("SELECT * FROM orders WHERE id=?", (o.id,)).fetchone()
    text = f"Спасибо за заказ #{o.id}!\n"
    if matches and cfg["enabled"] and cfg["main"] and not getattr(event, "delivered", False):
        end = datetime.fromtimestamp(expires, MSK).strftime("%d.%m.%Y %H:%M")
        text += f"ChatGPT Plus на месяц, до {end} МСК.\n{cfg['main']}\n"
    text += MENU
    if matches:
        instruction = cfg["instruction"] or INSTRUCTION
        # Cardinal сам разрежет длинный ответ через 20 строк, в том числе посреди шага.
        together = text + "\n" + instruction
        if len(together.splitlines()) <= 20 and len(together) <= 1900:
            text = together
        else:
            if not send(c, order, text):
                return
            text = instruction
    send(c, order, text)
    if (cfg["enabled"] or cfg["auto_replace"]) and scope != "аккаунты" and not lot:
        notify(c, order, "Cardinal не определил лот. Проверьте выдачу вручную")


def status_changed(c, event):
    # При старте синхронизируем возвраты, но не рассылаем старые заказы.
    if event.order.status.name in REVOKED:
        with database(c) as db:
            db.execute("UPDATE orders SET revoked=1 WHERE id=?", (event.order.id,))


def confirm_order(c, order, scope):
    """Повторно сверяем статус перед заменой на случай возврата во время простоя."""
    try:
        fresh = c.account.get_order(order["id"])
        if (fresh.id == order["id"] and fresh.buyer_id == order["buyer"]
                and fresh.seller_id == c.account.id and fresh.status.name in GOOD):
            if order["eligible"] is None:
                # Для старых заказов с неизвестным лотом не угадываем его по описанию.
                if scope != "аккаунты" or category(fresh) != (True, True):
                    return False
                with database(c) as db:
                    db.execute("UPDATE orders SET eligible=1 WHERE id=?", (order["id"],))
            return True
        if fresh.id == order["id"] and fresh.status.name in REVOKED:
            with database(c) as db:
                db.execute("UPDATE orders SET revoked=1 WHERE id=?", (order["id"],))
    except Exception as exc:
        LOG.warning("ChatGPT Plus: не удалось проверить заказ (%s).", type(exc).__name__)
    return False


def command(c, text, buyer, chat, node_name, username=None, stack=None, old_chat=None):
    cmd = (text or "").strip().casefold()
    if not cmd or not buyer or buyer <= 0 or buyer == c.account.id:
        return
    if node_name and node_name != node(c, buyer):
        return
    if not str(chat).isdigit() and str(chat) != node(c, buyer):
        return
    now = int(time.time())
    with database(c) as db:
        order = db.execute("""
            SELECT * FROM orders WHERE buyer=? AND revoked=0 AND expires>?
            ORDER BY (COALESCE(eligible,0.5) * ?) DESC, expires DESC, rowid DESC LIMIT 1
        """, (buyer, now, cmd == "!замена")).fetchone()
        if order and cmd in COMMANDS:
            cfg = settings(db)
    if not order:
        greet(c, buyer, username, chat, stack, old_chat)
        return
    if cmd not in COMMANDS or blocked(c, order["username"]):
        return
    if order["chat"].isdigit() and order["chat"] != str(chat):
        return
    if cmd == "!инструкция":
        send(c, order, cfg["instruction"] or INSTRUCTION)
        return
    revoked_owner = c.telegram and cfg["owner"] is not None and cfg["owner"] not in c.telegram.authorized_users
    if (cmd == "!замена" and not revoked_owner and order["eligible"] != 0 and cfg["auto_replace"]
            and cfg["replacement"]):
        if now - order["last_replace"] < 60:
            send(c, order, "Замена уже отправлена выше. Если она не подошла, напишите !помощь.")
            return
        if not confirm_order(c, order, cfg["scope"]):
            send(c, order, "Не удалось подтвердить заказ. Напишите !помощь для проверки.")
            return
        replacement = cfg["replacement"]
        if not replacement.startswith(REPLACEMENT_PREFIX):
            replacement = REPLACEMENT_PREFIX + replacement
        if send(c, order, replacement):
            with database(c) as db:
                db.execute("UPDATE orders SET last_replace=? WHERE id=?", (now, order["id"]))
        return
    if cmd == "!помощь":
        stamp, reason = "last_help", "Покупатель просит помощи"
    else:
        stamp, reason = "last_manual", "Нужна ручная замена"
    if now - order[stamp] >= 60:
        if not notify(c, order, reason):
            send(c, order, HELP_FAILED)
            return
        with database(c) as db:
            db.execute(f"UPDATE orders SET {stamp}=? WHERE id=?", (now, order["id"]))
    send(c, order, HELP_OK)


def human_message(m):
    flags = ("by_bot", "by_vertex", "is_autoreply", "is_employee", "is_support",
             "is_arbitration", "is_moderation", "badge")
    return (bool(m.text and m.text.strip()) and not any(getattr(m, k, False) for k in flags)
            and (m.type is None or m.type.name == "NON_SYSTEM")
            and getattr(m, "interlocutor_id", None) in (None, m.author_id))


def has_purchase_event(messages):
    return any(m.author_id == 0 and getattr(m.type, "name", None) == "ORDER_PURCHASED"
               for m in messages)


def greet(c, buyer, username, chat, stack, old_chat):
    """Первое личное сообщение до покупки. Приветствие никогда не содержит данных выдачи."""
    if not username or blocked(c, username):
        return
    if getattr(c, "bl_response_enabled", False) and username in c.blacklist:
        return
    with database(c) as db:
        if db.execute("SELECT 1 FROM orders WHERE buyer=? UNION ALL "
                      "SELECT 1 FROM presale_seen WHERE buyer=? LIMIT 1", (buyer, buyer)).fetchone():
            return
    known = getattr(getattr(c, "runner", None), "saved_orders", None) or {}
    if any(o.buyer_id == buyer for o in known.values()):
        return
    if stack and has_purchase_event(e.message for e in stack.get_stack()):
        return
    try:
        if old_chat is not None:
            history = c.account.get_chat_history(old_chat.id, interlocutor_username=username)
            last = next((m for m in history if m.id == old_chat.node_msg_id), None)
            if (not last or last.author_id != buyer or not human_message(last)
                    or has_purchase_event(history)):
                return
        # У Cardinal в памяти только первая страница продаж. Проверяем также старые заказы.
        sales = c.account.get_sales(buyer=username)[1]
        purchased = any(o.buyer_id == buyer for o in sales)
    except Exception as exc:
        LOG.warning("ChatGPT Plus: пропуск приветствия, не удалось проверить историю (%s).",
                    type(exc).__name__)
        return
    with database(c) as db:
        # Повторно проверяем заказ после сетевого запроса и резервируем одно приветствие.
        first = db.execute("INSERT OR IGNORE INTO presale_seen(buyer) SELECT ? "
                           "WHERE NOT EXISTS (SELECT 1 FROM orders WHERE buyer=?)",
                           (buyer, buyer)).rowcount
    if not first or purchased:
        return
    try:
        if c.send_message(chat, GREETING, username, interlocutor_id=buyer, watermark=False):
            return
    except Exception as exc:
        LOG.warning("ChatGPT Plus: ошибка отправки приветствия (%s).", type(exc).__name__)
    with database(c) as db:
        db.execute("DELETE FROM presale_seen WHERE buyer=?", (buyer,))


def new_message(c, event):
    m = event.message
    if c.old_mode_enabled or not human_message(m):
        return
    name = getattr(m, "node_name", None)
    username = getattr(m, "author", None) or getattr(m, "chat_name", None)
    if not name and getattr(m, "interlocutor_id", None) != m.author_id:
        username = None  # Не доказано, что это личный чат.
    command(c, m.text, m.author_id, m.chat_id, name, username, getattr(event, "stack", None))


def old_message(c, event):
    if not c.old_mode_enabled:
        return
    chat = event.chat
    if not chat.unread or chat.last_by_bot or chat.last_by_vertex:
        return
    if chat.last_message_type is None or chat.last_message_type.name != "NON_SYSTEM":
        return
    command(c, chat.last_message_text, chat.interlocutor_id, chat.id, chat.node_name,
            getattr(chat, "name", None), old_chat=chat)


# Управление через Telegram. В callback_data и подтверждениях нет содержимого выдачи.
PROMPTS = {
    "main": "Пришлите одним сообщением основной текст выдачи. Его получит каждый покупатель выбранного товара.",
    "replacement": ("Пришлите одним сообщением текст с новым аккаунтом для !замена. "
                    "Бот добавит «Вот ваш замененный аккаунт: » в начале, если этих слов нет."),
    "instruction": "Пришлите новую инструкцию для !инструкция. Она доступна всей категории ChatGPT.",
    "scope": ("Введите один или несколько ID лотов ChatGPT через запятую, например 12345,67890. "
              "Чтобы выбрать всю подкатегорию «Аккаунты», отправьте слово <b>аккаунты</b>. "
              "После изменения фильтра отдельно включите нужные функции."),
}


def validate(field, text):
    value = text.strip()
    if field == "scope":
        if value.casefold() == "аккаунты":
            return "аккаунты"
        ids = [part.strip() for part in value.split(",")]
        if len(ids) > 30 or not all(re.fullmatch(r"[1-9][0-9]{0,17}", i) for i in ids):
            raise ValueError("Укажите до 30 числовых ID через запятую или слово «аккаунты».")
        return ",".join(dict.fromkeys(ids))
    if value == "-":
        return ""
    if not value or len(value) > 1300 or len(value.splitlines()) > 12:
        raise ValueError("Нужен непустой текст до 1300 символов и 12 строк.")
    if re.search(r"\$(?:new|photo=|sleep=)", value):
        raise ValueError("Текст содержит служебную команду Cardinal. Уберите её и повторите ввод.")
    return value


def is_admin(c, user, chat):
    plugin = c.plugins.get(UUID)
    return (plugin and plugin.enabled and chat.type == "private" and chat.id == user
            and user in c.telegram.authorized_users)


def menu(c, uid, notice=""):
    from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

    with database(c) as db:
        cfg = settings(db)
    status = "включена" if cfg["enabled"] else "выключена"
    replacement = "автоматически" if cfg["auto_replace"] and cfg["replacement"] else "через продавца"
    scope = "ChatGPT → все аккаунты" if cfg["scope"] == "аккаунты" else "Лоты " + cfg["scope"]
    text = (
        f"<b>ChatGPT Plus · основная выдача {status}</b>\n"
        f"{scope}\n"
        f"Основной текст — {'задан' if cfg['main'] else 'не задан'}\n"
        f"Замена — {replacement}\n"
        "Приветствие — один раз до первой покупки\n"
        f"Инструкция — {'своя' if cfg['instruction'] else 'стандартная, с 2fa.live'}\n\n"
        "Заявки по !помощь приходят сюда. Команды доступны месяц с покупки. "
        "Доступ к самому аккаунту нужно отзывать отдельно.\n\n"
        "OpenAI запрещает передачу аккаунтов. Получив секрет 2FA, сторонний сайт "
        "сможет генерировать коды входа. Безопаснее использовать приложение-аутентификатор."
    )
    if notice:
        text = f"{notice}\n\n{text}"
    kb = InlineKeyboardMarkup()

    def button(title, action):
        return InlineKeyboardButton(title, callback_data=PREFIX + action)

    kb.row(button("Основной текст", "main"), button("Замена", "replacement"))
    kb.row(button("Товары", "scope"), button("Инструкция", "instruction"))
    if cfg["replacement"]:
        kb.row(button("Отключить автозамену", "replace_off") if cfg["auto_replace"]
               else button("Включить автозамену", "replace_on"))
    kb.row(button("Остановить выдачу", "off") if cfg["enabled"] else button("Включить выдачу", "on"))
    c.telegram.bot.send_message(uid, text, reply_markup=kb, disable_web_page_preview=True)


def init(c):
    tg = c.telegram
    c.add_telegram_commands(UUID, [("gpt", "ChatGPT Plus · выдача и помощь", True)])
    if not tg:
        return
    from telebot.types import ForceReply

    bot = tg.bot

    def open_menu(m):
        uid = m.from_user.id
        if not is_admin(c, uid, m.chat):
            return
        if not c.account.id:
            bot.send_message(uid, "Cardinal загружает профиль FunPay. Повторите /gpt через минуту.")
            return
        notice = ""
        with database(c) as db:
            owner = settings(db)["owner"]
            if owner not in tg.authorized_users:
                if owner is not None:
                    notice = "Прежний администратор отключён. Перед включением выдачи обновите оба текста."
                db.execute("UPDATE settings SET owner=?, enabled=0, auto_replace=0 WHERE id=1", (uid,))
                owner = uid
        if uid != owner:
            bot.send_message(uid, "Управление уже привязано к другому администратору.")
            return
        if tg.check_state(uid, uid, STATE):
            tg.clear_state(uid, uid, del_msg=True)
        menu(c, uid, notice)

    def ask(uid, field, prompt):
        msg = bot.send_message(
            uid, prompt + "\n\nОтветьте на это сообщение в течение 10 минут. Отмена — /gpt",
            reply_markup=ForceReply(), disable_web_page_preview=True)
        tg.set_state(uid, msg.message_id, uid, STATE,
                     {"field": field, "seller": c.account.id, "until": time.monotonic() + 600})

    def action(q):
        uid = q.from_user.id
        if not q.message or not is_admin(c, uid, q.message.chat) or not c.account.id:
            bot.answer_callback_query(q.id, "Недоступно")
            return
        key = q.data[len(PREFIX):]
        with database(c) as db:
            cfg = settings(db)
        if cfg["owner"] != uid:
            bot.answer_callback_query(q.id, "Откройте /gpt в своём чате.")
            return
        if tg.check_state(uid, uid, STATE):
            tg.clear_state(uid, uid, del_msg=True)
        elif tg.get_state(uid, uid):
            bot.answer_callback_query(q.id, "Завершите другое действие в Cardinal.", show_alert=True)
            return
        bot.answer_callback_query(q.id)
        if key in PROMPTS:
            prompt = PROMPTS[key]
            if key != "scope":
                reset = "вернуть стандартную инструкцию" if key == "instruction" else "очистить текст"
                prompt += (f"\n\nДо 1300 символов и 12 строк. Отправьте один минус, чтобы {reset}."
                           "\nТекст хранится на сервере Cardinal без шифрования.")
            if key == "instruction":
                current = escape(cfg["instruction"] or INSTRUCTION)
                prompt = f"<b>Сейчас покупателям отправляется</b>\n{current}\n\n{prompt}"
            ask(uid, key, prompt)
        elif key in ("replace_on", "replace_off"):
            with database(c) as db:
                db.execute("UPDATE settings SET auto_replace=? WHERE owner=? AND replacement!=''",
                           (key == "replace_on", uid))
            menu(c, uid)
        elif key in ("on", "off"):
            if key == "on" and not cfg["main"]:
                menu(c, uid, "Сначала задайте основной текст.")
                return
            with database(c) as db:
                db.execute("UPDATE settings SET enabled=? WHERE owner=?", (key == "on", uid))
            menu(c, uid)

    def editing(m):
        uid = m.from_user.id
        if not is_admin(c, uid, m.chat) or not tg.check_state(uid, uid, STATE):
            return False
        state = tg.get_state(uid, uid)
        return (state and m.reply_to_message and m.reply_to_message.message_id == state["mid"]
                and bool(m.text) and not m.text.startswith("/"))

    def save(m):
        if not editing(m):
            return
        uid = m.from_user.id
        data = tg.get_state(uid, uid)["data"]
        field = data["field"]
        tg.clear_state(uid, uid, del_msg=True)
        deleted = True
        try:
            bot.delete_message(uid, m.message_id)
        except Exception:
            deleted = False
        warning = "" if deleted else "Удалите своё сообщение с данными вручную. "
        if field not in PROMPTS or data["seller"] != c.account.id or time.monotonic() >= data["until"]:
            bot.send_message(uid, warning + "Запрос устарел. Откройте /gpt ещё раз.")
            return
        try:
            value = validate(field, m.text)
        except ValueError as exc:
            ask(uid, field, f"{warning}{exc}")
            return
        with database(c) as db:
            cfg = settings(db)
            if cfg["owner"] != uid:
                return
            # Имена столбцов ограничены ключами PROMPTS, значения передаются параметрами.
            db.execute(f"UPDATE settings SET {field}=? WHERE id=1", (value,))
            if field == "scope":
                db.execute("UPDATE settings SET enabled=0, auto_replace=0 WHERE id=1")
            elif field == "main" and not value:
                db.execute("UPDATE settings SET enabled=0 WHERE id=1")
            elif field == "replacement":
                db.execute("UPDATE settings SET auto_replace=? WHERE id=1", (bool(value),))
                if cfg[field] != value:
                    db.execute("UPDATE orders SET last_replace=0 WHERE last_replace<>0")
        menu(c, uid, warning + "Настройки сохранены.")

    tg.msg_handler(open_menu, commands=["gpt"])
    tg.cbq_handler(action, lambda q: bool(q.data) and q.data.startswith(PREFIX))
    tg.msg_handler(save, func=editing, content_types=["text"])


BIND_TO_PRE_INIT = [init]
BIND_TO_NEW_ORDER = [new_order]
BIND_TO_INIT_ORDER = [status_changed]
BIND_TO_ORDER_STATUS_CHANGED = [status_changed]
BIND_TO_NEW_MESSAGE = [new_message]
BIND_TO_LAST_CHAT_MESSAGE_CHANGED = [old_message]
