"""
Telegram-бот "Орёл или решка" — версия БЕЗ ГРУППЫ, по коду комнаты.

ПРАВИЛА ИГРЫ (пример: Алёша, Кама, Крис; начинает Кама)
---------------------------------------------------------
1. Ведущий (Кама) ПУБЛИЧНО выбирает кнопкой одного из игроков (Алёшу).
2. Ведущий пишет вопрос — текст видно ТОЛЬКО выбранному игроку (Алёше).
3. Выбранный игрок (Алёша) тоже ПУБЛИЧНО выбирает кнопкой ещё одного
   игрока (Криса) — кому, по его мнению, вопрос подходит больше всего.
4. Алёша и Крис (НЕ ведущий) ОДНОВРЕМЕННО и ТАЙНО (не видя выбор друг
   друга) жмут "Орёл" или "Решка".
5. Совпали — вопрос раскрывается всем. Не совпали — остаётся тайной.
6. Новый ведущий — Крис. Цикл повторяется.

Каждый игрок общается с ботом в своей личке, игры объединяются по коду
комнаты. Состояние хранится в памяти процесса (сбрасывается при
перезапуске бота).
"""

import asyncio
import logging
import os
import random
import string
from dataclasses import dataclass, field
from enum import Enum, auto

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

# -------------------- НАСТРОЙКИ --------------------
#
# Токен и прокси НЕ хранятся прямо в коде, чтобы их не закоммитить в Git.
# Источники (по приоритету):
#   1) переменные окружения BOT_TOKEN / PROXY_URL
#   2) локальный файл config.py (он в .gitignore, создай по примеру config.example.py)

BOT_TOKEN = os.getenv("BOT_TOKEN")
PROXY_URL = os.getenv("PROXY_URL")

if not BOT_TOKEN:
    try:
        from config import BOT_TOKEN  # type: ignore
    except ImportError:
        BOT_TOKEN = None
if not PROXY_URL:
    try:
        from config import PROXY_URL  # type: ignore
    except ImportError:
        PROXY_URL = None

if not BOT_TOKEN:
    raise RuntimeError(
        "Не найден BOT_TOKEN. Создай файл config.py (см. config.example.py) "
        "или задай переменную окружения BOT_TOKEN."
    )

logging.basicConfig(level=logging.INFO)

if PROXY_URL:
    session = AiohttpSession(proxy=PROXY_URL)
    bot = Bot(token=BOT_TOKEN, session=session)
else:
    bot = Bot(token=BOT_TOKEN)

dp = Dispatcher()


# -------------------- СОСТОЯНИЕ ИГРЫ --------------------

class Phase(Enum):
    LOBBY = auto()
    WAITING_LEADER_PICK = auto()
    WAITING_QUESTION = auto()
    WAITING_PLAYER_PICK = auto()
    WAITING_CHOICES = auto()


@dataclass
class Player:
    user_id: int
    name: str


@dataclass
class Room:
    code: str
    host_id: int
    phase: Phase = Phase.LOBBY
    players: list = field(default_factory=list)
    leader: Player | None = None
    picked1: Player | None = None
    picked2: Player | None = None
    question: str | None = None
    choices: dict = field(default_factory=dict)

    def player_by_id(self, user_id: int) -> Player | None:
        for p in self.players:
            if p.user_id == user_id:
                return p
        return None


rooms: dict[str, Room] = {}
user_room: dict[int, str] = {}
# uid -> (code, "create"/"join")  -- ждём, что человек напишет своё имя
pending_name: dict[int, tuple] = {}


def gen_code() -> str:
    while True:
        code = "".join(random.choices(string.digits, k=4))
        if code not in rooms:
            return code


def get_room_of(user_id: int) -> Room | None:
    code = user_room.get(user_id)
    return rooms.get(code) if code else None


def control_keyboard(is_host: bool, game_active: bool) -> InlineKeyboardMarkup:
    rows = []
    if is_host and not game_active:
        rows.append([InlineKeyboardButton(text="▶️ Начать игру", callback_data="room:begin")])
    row = [InlineKeyboardButton(text="🚪 Выйти", callback_data="room:leave")]
    if is_host and game_active:
        row.append(InlineKeyboardButton(text="⏹ Остановить игру", callback_data="room:stop"))
    rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def broadcast(room: Room, text: str, exclude: int | None = None, with_controls: bool = False):
    for p in room.players:
        if p.user_id == exclude:
            continue
        markup = None
        if with_controls:
            markup = control_keyboard(p.user_id == room.host_id, room.phase != Phase.LOBBY)
        try:
            await bot.send_message(p.user_id, text, parse_mode="HTML", reply_markup=markup)
        except Exception as e:
            logging.warning(f"Не смог отправить {p.user_id}: {e}")


def reset_round_state(room: Room):
    room.leader = None
    room.picked1 = None
    room.picked2 = None
    room.question = None
    room.choices = {}


def remove_player(room: Room, uid: int) -> Player | None:
    player = room.player_by_id(uid)
    if not player:
        return None
    room.players.remove(player)
    user_room.pop(uid, None)
    if room.host_id == uid:
        room.host_id = room.players[0].user_id if room.players else None
    return player


def choice_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🦅 Орёл", callback_data="choice:orel"),
                InlineKeyboardButton(text="🪙 Решка", callback_data="choice:reshka"),
            ]
        ]
    )


def players_keyboard(room: Room, exclude_ids: set, prefix: str) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text=p.name, callback_data=f"{prefix}:{p.user_id}")]
        for p in room.players
        if p.user_id not in exclude_ids
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# -------------------- /start --------------------

def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Создать игру", callback_data="menu:newgame")],
            [InlineKeyboardButton(text="🟢 Открытые лобби", callback_data="menu:lobbies")],
        ]
    )


@dp.message(Command("start"))
async def cmd_start(message: Message):
    await message.answer(
        "👋 Привет! Это игра «Орёл или решка».\n\n"
        "Играем без группы — каждый пишет мне в личку.\n"
        "Выбери действие кнопкой ниже, либо командой:\n"
        "/newgame, /lobbies, /join КОД, /begin, /leave, /stop",
        reply_markup=main_menu_keyboard(),
    )


@dp.callback_query(F.data == "menu:newgame")
async def menu_newgame(callback: CallbackQuery):
    await callback.answer()
    await do_newgame(callback.from_user.id, callback.message.answer)


@dp.callback_query(F.data == "menu:lobbies")
async def menu_lobbies(callback: CallbackQuery):
    await callback.answer()
    await do_lobbies(callback.message.answer)


# -------------------- ЛОББИ --------------------

async def do_newgame(uid: int, reply):
    old = get_room_of(uid)
    if old:
        remove_player(old, uid)

    code = gen_code()
    rooms[code] = Room(code=code, host_id=uid)
    pending_name[uid] = (code, "create")

    await reply(
        f"🎲 Комната создана! Код: <b>{code}</b>\n\n"
        f"Сначала введи своё имя для игры (как тебя называть в чате):",
        parse_mode="HTML",
    )


async def do_join(uid: int, code: str, reply):
    room = rooms.get(code)
    if not room:
        await reply("Комнаты с таким кодом не существует.")
        return
    if room.phase != Phase.LOBBY:
        await reply("Игра в этой комнате уже идёт.")
        return
    if room.player_by_id(uid):
        await reply("Ты уже в этой игре.")
        return

    old = get_room_of(uid)
    if old and old.code != code:
        remove_player(old, uid)

    pending_name[uid] = (code, "join")
    await reply("Введи своё имя для игры (как тебя называть в чате):")


async def do_lobbies(reply):
    open_rooms = [r for r in rooms.values() if r.phase == Phase.LOBBY and r.players]
    if not open_rooms:
        await reply(
            "Сейчас нет открытых лобби.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="➕ Создать игру", callback_data="menu:newgame")]]
            ),
        )
        return

    lines = ["🟢 Открытые лобби — жми кнопку, чтобы зайти:\n"]
    buttons = []
    for r in open_rooms:
        names = ", ".join(p.name for p in r.players) if r.players else "пока никого"
        lines.append(f"<b>{r.code}</b> — игроков: {len(r.players)} ({names})")
        buttons.append([InlineKeyboardButton(text=f"Зайти в {r.code}", callback_data=f"joinroom:{r.code}")])

    await reply("\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("joinroom:"))
async def cb_joinroom(callback: CallbackQuery):
    code = callback.data.split(":")[1]
    await callback.answer()
    await do_join(callback.from_user.id, code, callback.message.answer)


@dp.message(Command("newgame"))
async def cmd_newgame(message: Message):
    await do_newgame(message.from_user.id, message.answer)


@dp.message(Command("join"))
async def cmd_join(message: Message, command: CommandObject):
    code = (command.args or "").strip()
    if not code:
        await message.answer("Напиши код комнаты так: /join 4821 (или жми /lobbies и выбери кнопкой).")
        return
    await do_join(message.from_user.id, code, message.answer)


@dp.message(Command("lobbies"))
async def cmd_lobbies(message: Message):
    await do_lobbies(message.answer)


async def do_begin(uid: int, reply):
    room = get_room_of(uid)
    if not room:
        await reply("Ты не в игре. Напиши /newgame или /join КОД.")
        return
    if uid != room.host_id:
        await reply("Начать игру может только создатель комнаты.")
        return
    if room.phase != Phase.LOBBY:
        await reply("Игра уже идёт.")
        return
    if len(room.players) < 3:
        await reply(f"Нужно минимум 3 игрока, сейчас: {len(room.players)}.")
        return

    room.leader = random.choice(room.players)
    await broadcast(room, "🎬 Игра начинается!", with_controls=True)
    await start_round(room)


@dp.callback_query(F.data == "room:begin")
async def cb_begin(callback: CallbackQuery):
    await callback.answer()
    await do_begin(callback.from_user.id, callback.message.answer)


@dp.message(Command("begin"))
async def cmd_begin(message: Message):
    await do_begin(message.from_user.id, message.answer)


@dp.message(Command("leave"))
async def cmd_leave(message: Message):
    await do_leave(message.from_user.id, notify=message.answer)


@dp.message(Command("stop"))
async def cmd_stop(message: Message):
    await do_stop(message.from_user.id, notify=message.answer)


async def start_round(room: Room):
    room.phase = Phase.WAITING_LEADER_PICK
    room.question = None
    room.picked1 = None
    room.picked2 = None
    room.choices = {}

    await broadcast(
        room,
        f"🎙 Ведущий раунда: <b>{room.leader.name}</b>. Ждём, кого он выберет первым...",
        exclude=room.leader.user_id,
        with_controls=True,
    )
    kb = players_keyboard(room, exclude_ids={room.leader.user_id}, prefix="pick1")
    await bot.send_message(
        room.leader.user_id,
        "Твой ход! Выбери игрока, которому загадаешь вопрос:",
        reply_markup=kb,
    )


# -------------------- ВЫХОД / ОСТАНОВКА --------------------

async def do_leave(uid: int, notify):
    room = get_room_of(uid)
    if not room:
        await notify("Ты сейчас не в игре.")
        return

    was_active = room.phase != Phase.LOBBY
    player = remove_player(room, uid)
    if not player:
        await notify("Тебя и не было в этой игре.")
        return

    if not room.players:
        rooms.pop(room.code, None)
        await notify("Ты вышел. Комната опустела и была удалена.")
        return

    if was_active:
        reset_round_state(room)
        room.phase = Phase.LOBBY
        await broadcast(
            room,
            f"🚪 {player.name} вышел из игры. Раунд прерван, возвращаемся в лобби.\n"
            f"Когда соберётесь — создатель пишет /begin.",
            with_controls=True,
        )
    else:
        await broadcast(
            room,
            f"🚪 {player.name} вышел. Игроков в лобби: {len(room.players)}",
            with_controls=True,
        )
    await notify("Ты вышел из игры.")


async def do_stop(uid: int, notify):
    room = get_room_of(uid)
    if not room:
        await notify("Ты сейчас не в игре.")
        return
    if uid != room.host_id:
        await notify("Остановить игру может только создатель комнаты.")
        return
    if room.phase == Phase.LOBBY:
        await notify("Игра ещё не запущена.")
        return

    reset_round_state(room)
    room.phase = Phase.LOBBY
    await broadcast(
        room,
        "⏹ Игра остановлена создателем комнаты. Возвращаемся в лобби — /begin, чтобы начать заново.",
        with_controls=True,
    )
    await notify("Игра остановлена.")


@dp.callback_query(F.data == "room:leave")
async def cb_leave(callback: CallbackQuery):
    await do_leave(callback.from_user.id, notify=lambda t: callback.answer(t, show_alert=True))


@dp.callback_query(F.data == "room:stop")
async def cb_stop(callback: CallbackQuery):
    await do_stop(callback.from_user.id, notify=lambda t: callback.answer(t, show_alert=True))


# -------------------- ШАГ 1: ВЕДУЩИЙ ВЫБИРАЕТ 1-ГО ИГРОКА (ПУБЛИЧНО) --------------------

@dp.callback_query(F.data.startswith("pick1:"))
async def pick_first(callback: CallbackQuery):
    uid = callback.from_user.id
    room = get_room_of(uid)
    if not room or room.phase != Phase.WAITING_LEADER_PICK or uid != room.leader.user_id:
        await callback.answer()
        return

    target_id = int(callback.data.split(":")[1])
    room.picked1 = room.player_by_id(target_id)
    room.phase = Phase.WAITING_QUESTION

    await callback.message.edit_text(f"Ты выбрал: {room.picked1.name}")
    await callback.answer()

    await broadcast(
        room,
        f"👉 <b>{room.leader.name}</b> выбрал <b>{room.picked1.name}</b>! "
        f"Ждём, пока он придумает вопрос...",
        with_controls=True,
    )
    await bot.send_message(
        room.leader.user_id,
        f"Теперь напиши вопрос для {room.picked1.name} (например: «кто больше всех моется?»). "
        f"Текст увидит только {room.picked1.name}.",
    )


# -------------------- ШАГ 2: ВЕДУЩИЙ ПИШЕТ ВОПРОС --------------------

@dp.message(F.text & ~F.text.startswith("/"))
async def catch_text(message: Message):
    uid = message.from_user.id
    text = message.text.strip()

    # 1) если человек должен сейчас ввести имя — обрабатываем это первым делом
    if uid in pending_name:
        code, mode = pending_name.pop(uid)
        room = rooms.get(code)
        if not room:
            await message.answer("Комната уже не существует, попробуй /newgame заново.")
            return
        if not text:
            await message.answer("Имя не может быть пустым, попробуй ещё раз.")
            pending_name[uid] = (code, mode)
            return

        player = Player(uid, text)
        room.players.append(player)
        user_room[uid] = code

        if mode == "create":
            await message.answer(
                f"✅ Готово, {text}! Код комнаты: <b>{room.code}</b>\n\n"
                f"Скажи остальным написать мне в личку:\n<code>/join {room.code}</code>\n"
                f"(или дать им просто код {room.code} — увидят в /lobbies)\n\n"
                f"Когда все зайдут — жми «Начать игру».",
                parse_mode="HTML",
                reply_markup=control_keyboard(True, False),
            )
        else:
            names = ", ".join(p.name for p in room.players)
            await message.answer(
                f"✅ Ты зашёл в комнату {room.code} как {text}. Игроки: {names}",
                reply_markup=control_keyboard(uid == room.host_id, False),
            )
            await broadcast(room, f"👤 {text} присоединился! Игроков: {len(room.players)}", exclude=uid, with_controls=True)
        return

    room = get_room_of(uid)
    if not room:
        return

    if room.phase == Phase.WAITING_QUESTION and uid == room.leader.user_id:
        room.question = text
        room.phase = Phase.WAITING_PLAYER_PICK

        await message.answer(f"Вопрос отправлен {room.picked1.name} 🤫")

        kb = players_keyboard(
            room, exclude_ids={room.leader.user_id, room.picked1.user_id}, prefix="pick2"
        )
        await bot.send_message(
            room.picked1.user_id,
            f"{room.leader.name} тайно задал тебе вопрос:\n«{room.question}»\n\n"
            f"Выбери, кому из игроков, по-твоему, он подходит больше всего:",
            reply_markup=kb,
        )


# -------------------- ШАГ 3: PICKED1 ВЫБИРАЕТ 2-ГО ИГРОКА (ПУБЛИЧНО) --------------------

@dp.callback_query(F.data.startswith("pick2:"))
async def pick_second(callback: CallbackQuery):
    uid = callback.from_user.id
    room = get_room_of(uid)
    if not room or room.phase != Phase.WAITING_PLAYER_PICK or uid != room.picked1.user_id:
        await callback.answer()
        return

    target_id = int(callback.data.split(":")[1])
    room.picked2 = room.player_by_id(target_id)
    room.phase = Phase.WAITING_CHOICES

    await callback.message.edit_text(f"Ты выбрал: {room.picked2.name}")
    await callback.answer()

    await broadcast(
        room,
        f"👉 <b>{room.picked1.name}</b> выбрал <b>{room.picked2.name}</b>!\n"
        f"🤫 Теперь {room.picked1.name} и {room.picked2.name} тайно выбирают «Орёл» или «Решка»...",
        with_controls=True,
    )

    await bot.send_message(
        room.picked1.user_id,
        "Выбери «Орёл» или «Решка» (видишь только ты):",
        reply_markup=choice_keyboard(),
    )
    await bot.send_message(
        room.picked2.user_id,
        "Выбери «Орёл» или «Решка» (видишь только ты):",
        reply_markup=choice_keyboard(),
    )


# -------------------- ШАГ 4: ОРЁЛ/РЕШКА И ИТОГ --------------------

@dp.callback_query(F.data.startswith("choice:"))
async def make_choice(callback: CallbackQuery):
    uid = callback.from_user.id
    room = get_room_of(uid)
    if not room or room.phase != Phase.WAITING_CHOICES:
        await callback.answer()
        return
    if uid not in (room.picked1.user_id, room.picked2.user_id):
        await callback.answer("В этом раунде выбираешь не ты.", show_alert=True)
        return

    choice = callback.data.split(":")[1]
    room.choices[uid] = choice
    await callback.message.edit_text(
        f"Твой выбор: {'🦅 Орёл' if choice == 'orel' else '🪙 Решка'} (принято)"
    )
    await callback.answer()

    if len(room.choices) < 2:
        return

    picked1_choice = room.choices[room.picked1.user_id]
    picked2_choice = room.choices[room.picked2.user_id]

    if picked1_choice == picked2_choice:
        await broadcast(
            room,
            f"🎉 Совпадение ({'Орёл' if picked1_choice == 'orel' else 'Решка'} у обоих)!\n"
            f"Вопрос был: «{room.question}»\n"
            f"({room.leader.name} спросил у {room.picked1.name}, "
            f"а тот выбрал {room.picked2.name})",
            with_controls=True,
        )
    else:
        await broadcast(room, "Выборы не совпали. Вопрос останется тайной 🤐", with_controls=True)

    room.leader = room.picked2
    await start_round(room)


# -------------------- ЗАПУСК --------------------

async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
