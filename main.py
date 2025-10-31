import asyncio
import os
from datetime import datetime
from telethon import TelegramClient, events
import requests
import vk_api
from vk_api.longpoll import VkLongPoll, VkEventType
import sqlite3
import threading

# ==== НАСТРОЙКИ ====

TG_API_ID = 5555
TG_API_HASH = "555"
VK_TOKEN = "555555"
ADMIN_VK_ID = 6262
SESSION_NAME = "telegram_bridge"
MEDIA_ROOT = "media"

# ==== TELEGRAM ====
tg_client = TelegramClient(SESSION_NAME, TG_API_ID, TG_API_HASH)

# ==== VK ====
vk_session = vk_api.VkApi(token=VK_TOKEN)
vk = vk_session.get_api()
longpoll = VkLongPoll(vk_session)

# ==== БАЗА ====
conn = sqlite3.connect("bridge.db", check_same_thread=False)
c = conn.cursor()
c.execute("""
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_chat_id INTEGER,
    tg_msg_id INTEGER,
    vk_msg_id INTEGER
)
""")
conn.commit()


# ==== Папка для медиа по дате ====
def get_daily_folder():
    today_str = datetime.now().strftime("%Y-%m-%d")
    folder_path = os.path.join(MEDIA_ROOT, today_str)
    os.makedirs(folder_path, exist_ok=True)
    return folder_path


# ==== TELEGRAM -> VK ====
@tg_client.on(events.NewMessage(incoming=True))
async def handle_tg_message(event):
    if not event.is_private:
        return

    sender = await event.get_sender()
    name = sender.first_name if sender else "Неизвестно"
    chat_id = event.chat_id

    text = event.raw_text or ""
    msg_header = f"📩 Сообщение от {name} (Telegram)\n\n" if text else f"📩 Медиа от {name} (Telegram)"
    vk_msg_text = msg_header + text

    attachments = []
    if event.media:
        folder = get_daily_folder()
        file_path = await event.download_media(file=folder)
        if file_path and os.path.isfile(file_path):
            try:
                ext = os.path.splitext(file_path)[1].lower()
                upload = vk_api.VkUpload(vk_session)
                if ext in [".jpg", ".jpeg", ".png", ".gif", ".webp"]:
                    data = upload.photo_messages(photos=file_path)
                    attachments.append(f"photo{data[0]['owner_id']}_{data[0]['id']}")
                elif ext in [".mp4", ".mov", ".avi", ".mkv"]:
                    data = upload.video(video_file=file_path, name="Видео из Telegram")
                    attachments.append(f"video{data['owner_id']}_{data['video_id']}")
                elif ext in [".ogg", ".mp3", ".wav", ".m4a"]:
                    data = upload.audio(audio=file_path)
                    attachments.append(f"audio{data['owner_id']}_{data['id']}")
                else:
                    data = upload.document(doc=file_path, title=os.path.basename(file_path))
                    attachments.append(f"doc{data['owner_id']}_{data['id']}")
            except Exception as e:
                print(f"Ошибка загрузки медиа в VK: {e}")
        else:
            print(f"⚠️ Файл для загрузки не найден: {file_path}")

    try:
        response = vk.messages.send(
            user_id=ADMIN_VK_ID,
            message=vk_msg_text,
            random_id=0,
            attachment=",".join(attachments) if attachments else None
        )
        c.execute("INSERT INTO messages (tg_chat_id, tg_msg_id, vk_msg_id) VALUES (?, ?, ?)",
                  (event.chat_id, event.id, response))
        conn.commit()
    except Exception as e:
        print(f"Ошибка отправки в VK: {e}")


# ==== VK -> TELEGRAM + /send ====
def vk_listener(loop):
    conn_vk = sqlite3.connect("bridge.db", check_same_thread=False)
    c_vk = conn_vk.cursor()
    current_chat = None

    for event in longpoll.listen():
        if event.type == VkEventType.MESSAGE_NEW and event.to_me:
            user_id = event.user_id
            if user_id != ADMIN_VK_ID:
                continue

            # Получаем полное сообщение
            msg = vk.messages.getById(message_ids=event.message_id)['items'][0]
            text = msg.get('text', '')
            attachments = msg.get('attachments', [])

            # ==== Команда /send <@username> ====
            if text.startswith("/send "):
                username = text.split(" ")[1].lstrip("@")
                try:
                    user = tg_client.get_entity(username)
                    current_chat = user.id
                    messages = asyncio.run_coroutine_threadsafe(
                        tg_client.get_messages(current_chat, limit=5), loop
                    ).result()
                    msg_text = "\n\n".join(f"{m.sender_id}: {m.text}" for m in messages)
                    vk.messages.send(
                        user_id=ADMIN_VK_ID,
                        message=f"📜 Последние 5 сообщений с @{username}:\n\n{msg_text}",
                        random_id=0
                    )
                except Exception as e:
                    vk.messages.send(
                        user_id=ADMIN_VK_ID,
                        message=f"❌ Не удалось найти пользователя @{username}: {e}",
                        random_id=0
                    )
                continue

            # ==== Отправка текста в TG ====
            if current_chat and text:
                asyncio.run_coroutine_threadsafe(
                    tg_client.send_message(current_chat, text), loop
                )

            # ==== Отправка медиа в TG ====
            if current_chat and attachments:
                folder = get_daily_folder()
                for att in attachments:
                    try:
                        att_type = att.get('type')
                        url = None
                        if att_type == 'photo':
                            sizes = att['photo']['sizes']
                            max_photo = max(sizes, key=lambda s: s['height'] * s['width'])
                            url = max_photo['url']
                        elif att_type == 'doc':
                            url = att['doc']['url']
                        elif att_type == 'audio_message':
                            url = att['audio_message']['link_ogg']
                        elif att_type == 'video':
                            vk.messages.send(
                                user_id=ADMIN_VK_ID,
                                message="⚠️ Видео нельзя переслать в Telegram напрямую.",
                                random_id=0
                            )
                            continue  # видео пропускаем
                        if url:
                            file_name = os.path.join(folder, os.path.basename(url))
                            r = requests.get(url)
                            with open(file_name, "wb") as f:
                                f.write(r.content)
                            asyncio.run_coroutine_threadsafe(
                                tg_client.send_file(current_chat, file_name), loop
                            )
                    except Exception as e:
                        print(f"Ошибка пересылки медиа VK->TG: {e}")


# ==== ЗАПУСК ====
async def main():
    await tg_client.start()
    print("✅ Telegram подключен.")
    loop = asyncio.get_running_loop()
    threading.Thread(target=vk_listener, args=(loop,), daemon=True).start()
    await tg_client.run_until_disconnected()


asyncio.run(main())
