import asyncio
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import time
import uuid
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           InlineQuery, InlineQueryResultArticle, InputTextMessageContent, Message)
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name('.env'))
TOKEN = os.getenv('BOT_TOKEN', '').strip()
OWNER = int(os.getenv('OWNER_ID', '0') or '0')
DEFAULT_INTERVAL = 30
MIN_INTERVAL = 30
MAX_INTERVAL = 3600
logging.basicConfig(level=logging.INFO)
dp = Dispatcher()
# Session-only permissions and jobs: restart always stops all repeats.
connected = {}  # chat_instance -> chat id
requests = {}  # request id -> (expiry, text, interval)
jobs = {}  # chat id -> task


def keys(*buttons):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t,d in buttons]])


def is_owner(user):
    return bool(user and OWNER and user.id == OWNER)


async def is_admin(bot, chat, user_id):
    if chat.type == 'private':
        return chat.id == user_id
    if chat.type not in ('group', 'supergroup'):
        return False
    try:
        member = await bot.get_chat_member(chat.id, user_id)
        return member.status in ('creator', 'administrator')
    except TelegramAPIError:
        return False


@dp.message(Command('start', 'id'))
async def start(message: Message):
    if message.chat.type != 'private':
        return
    if not message.from_user:
        return
    await message.answer(f'MultiTools v1.0\nВаш Telegram ID: {message.from_user.id}\n'
                         'Владелец: укажите OWNER_ID в .env или переменных окружения Render и перезапустите бота.\n'
                         '/connect — подключить чат\n/stop — остановить повтор\n'
                         'Inline: @имя_бота текст или @имя_бота 60 | текст')


@dp.message(Command('connect'))
async def connect(message: Message, bot: Bot):
    if not is_owner(message.from_user) or not await is_admin(bot, message.chat, message.from_user.id):
        await message.answer('Подключение доступно владельцу бота, который является администратором этой группы.')
        return
    await message.answer('Разрешить повтор сообщений в этом чате? Нажмите кнопку. Для остановки: /stop.',
                         reply_markup=keys(('Подключить чат', 'connect')))


@dp.callback_query(F.data == 'connect')
async def connect_callback(query: CallbackQuery, bot: Bot):
    if not is_owner(query.from_user) or not isinstance(query.message, Message):
        await query.answer('Нет доступа', show_alert=True)
        return
    if not await is_admin(bot, query.message.chat, query.from_user.id):
        await query.answer('Нужны права администратора', show_alert=True)
        return
    connected[query.chat_instance] = query.message.chat.id
    await query.answer('Чат подключён')
    await query.message.edit_text('Чат подключён. Введите @имя_бота и текст. /stop — остановить повтор.')


def parse(text):
    text = text.strip()
    interval = DEFAULT_INTERVAL
    head, sep, tail = text.partition('|')
    if sep and head.strip().isdigit():
        interval = int(head.strip())
        text = tail.strip()
    if not MIN_INTERVAL <= interval <= MAX_INTERVAL:
        raise ValueError(f'Интервал от {MIN_INTERVAL} до {MAX_INTERVAL} секунд')
    if not text or len(text) > 400:
        raise ValueError('Введите текст длиной от 1 до 400 символов')
    return text, interval


@dp.inline_query()
async def inline(query: InlineQuery):
    if not is_owner(query.from_user):
        await query.answer([], cache_time=0, is_personal=True)
        return
    now = time.monotonic()
    for key in list(requests):
        if requests[key][0] < now:
            requests.pop(key, None)
    try:
        text, interval = parse(query.query)
    except ValueError:
        await query.answer([], cache_time=0, is_personal=True)
        return
    rid = uuid.uuid4().hex
    requests[rid] = (now + 3600, text, interval)
    await query.answer([InlineQueryResultArticle(
        id=rid, title='Auto Repeat', description=f'Каждые {interval} сек. | {text}',
        input_message_content=InputTextMessageContent(message_text=f'MultiTools | Auto Repeat\n\n{text}\n\nИнтервал: {interval} сек.'),
        reply_markup=keys(('▶ Запустить', 'go:'+rid), ('■ Остановить', 'stop')),
    )], cache_time=0, is_personal=True)


async def repeat(bot, chat_id, text, interval):
    try:
        while True:
            await bot.send_message(chat_id, text, reply_markup=keys(('■ Остановить повтор', 'stop')))
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        raise
    except TelegramAPIError:
        logging.exception('Telegram rejected a send; repeat stopped for %s', chat_id)
    finally:
        if jobs.get(chat_id) is asyncio.current_task():
            jobs.pop(chat_id, None)


async def stop_job(chat_id):
    task = jobs.pop(chat_id, None)
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return bool(task)


@dp.callback_query(F.data.startswith('go:'))
async def begin(query: CallbackQuery, bot: Bot):
    if not is_owner(query.from_user):
        await query.answer('Нет доступа', show_alert=True)
        return
    chat_id = connected.get(query.chat_instance)
    if chat_id is None:
        await query.answer('Сначала добавьте бота и выполните /connect в этом чате.', show_alert=True)
        return
    item = requests.get(query.data[3:])
    if not item or item[0] < time.monotonic():
        await query.answer('Запрос устарел. Введите текст заново.', show_alert=True)
        return
    try:
        chat = await bot.get_chat(chat_id)
    except TelegramAPIError:
        await query.answer('Чат недоступен', show_alert=True)
        return
    if not await is_admin(bot, chat, query.from_user.id):
        await query.answer('Нужны права администратора', show_alert=True)
        return
    if chat_id in jobs:
        await query.answer('Повтор уже запущен. Сначала остановите его.', show_alert=True)
        return
    _, text, interval = item
    jobs[chat_id] = asyncio.create_task(repeat(bot, chat_id, text, interval))
    await query.answer(f'Запущено: каждые {interval} сек.')


@dp.callback_query(F.data == 'stop')
async def stop_button(query: CallbackQuery):
    # Any member can stop a repeat in this chat; nobody but owner can start one.
    chat_id = connected.get(query.chat_instance)
    if chat_id is None and isinstance(query.message, Message):
        chat_id = query.message.chat.id
    stopped = await stop_job(chat_id) if chat_id is not None else False
    await query.answer('Повтор остановлен' if stopped else 'Нет активного повтора')


@dp.message(Command('stop'))
async def stop_command(message: Message):
    stopped = await stop_job(message.chat.id)
    await message.answer('Повтор остановлен.' if stopped else 'Нет активного повтора.')


async def main():
    if not TOKEN or TOKEN == 'YOUR_TOKEN':
        raise SystemExit('Укажите BOT_TOKEN в .env или переменных окружения Render')
    bot = Bot(TOKEN)
    try:
        await dp.start_polling(bot, close_bot_session=False)
    finally:
        for chat_id in list(jobs):
            await stop_job(chat_id)
        await bot.session.close()


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'MultiTools HTTP service is online'
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_http_server():
    # Render Web Service supplies PORT; local polling needs no HTTP server.
    port = os.getenv('PORT')
    if not port:
        return None
    server = ThreadingHTTPServer(('0.0.0.0', int(port)), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logging.info('HTTP server listening on port %s', port)
    return server


if __name__ == '__main__':
    server = start_http_server()
    try:
        asyncio.run(main())
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
