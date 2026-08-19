# Video Downloader Telegram Bot

YouTube va Instagram (Reels, post, story) havolasini yuborasiz — bot videoni **eng yuqori sifatda** yuklab, Telegramga qaytaradi.

## 1. Bot token

1. Telegramda [@BotFather](https://t.me/BotFather) ga `/newbot` yuboring.
2. Berilgan tokenni `.env` fayliga yozing:

```
BOT_TOKEN=123456789:AA....
```

`.env` yo'q bo'lsa, `.env.example` ni `.env` qilib nusxa oling.

## 2. Ishga tushirish (Windows)

`start.bat` ni ikki marta bosing. Yoki:

```bat
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python bot.py
```

Konsol ochiq turganda bot ishlaydi. Telegramda o'z botingizni ochib, link tashlang.

## 3. Instagram stories (ixtiyoriy)

Ochiq reels/post odatda token siz ishlaydi. Yopiq story yoki Instagram bloklaganda brauzerdan `sessionid` cookie ni oling va `.env` ga qo'shing:

```
INSTAGRAM_SESSIONID=sizning_sessionid
```

## Cheklov

Telegram bot orqali yuboriladigan fayl **50 MB** dan oshmasligi kerak. Juda uzun 4K YouTube videolar avtomatik siqiladi (1080p → 720p → 480p), shunda yuborish imkoni bo'ladi.
