"""Отправка в телеграм обычным HTTP-запросом. Так пишут и мини-апп (тренер поставил
группу – спортсмену сразу сообщение), и напоминания."""
import html
import logging
import re

import requests
from flask import current_app

from app.models import db, TgMessage, User

logger = logging.getLogger(__name__)
MAX_LEN = 3900


def md_to_html(text: str) -> str:
    """Ответы в markdown, телеграм понимает HTML."""
    lines = []
    for line in (text or '').split('\n'):
        stripped = line.lstrip()
        heading = re.match(r'^#{1,6}\s+(.*)', stripped)
        if heading:
            line = f"**{heading.group(1).strip('*')}**"
        elif re.match(r'^[-*]\s+', stripped):
            line = '• ' + re.sub(r'^[-*]\s+', '', stripped)
        lines.append(line)
    t = html.escape('\n'.join(lines), quote=False)
    t = re.sub(r'`([^`\n]+)`', r'<code>\1</code>', t)
    t = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', t)
    t = re.sub(r'(?<![\w*])\*(?![\s*])([^*\n]+?)(?<!\s)\*(?![\w*])', r'<i>\1</i>', t)
    t = re.sub(r'(?<!\w)_(?![\s_])([^_\n]+?)(?<!\s)_(?!\w)', r'<i>\1</i>', t)
    return t


def buttons(rows: list[list[tuple[str, str]]]) -> dict:
    """[[('Был', 'att:1:2026-11-20:1')]] → inline_keyboard."""
    return {'inline_keyboard': [[{'text': t, 'callback_data': d} for t, d in row] for row in rows]}


def webapp_button(text: str = 'Открыть приложение') -> dict | None:
    url = current_app.config.get('WEBAPP_URL')
    return {'inline_keyboard': [[{'text': text, 'web_app': {'url': url}}]]} if url else None


def send(tg_id: int, text: str, markup: dict | None = None, markdown: bool = True, keep: bool = False,
         to_admin: bool = False) -> bool:
    """Сообщение от бота по его инициативе. Админу бот сам ничего не пишет – только отвечает.
    keep – не удалять при ночной чистке (рассылка, ответы поддержки).
    to_admin – исключение: обращение в поддержку ждёт решения админа."""
    if tg_id and tg_id == current_app.config.get('ADMIN_TELEGRAM_ID') and not to_admin:
        return False
    token = current_app.config.get('TELEGRAM_BOT_TOKEN')
    if not token:
        logger.warning('Нет токена бота, сообщение не отправлено')
        return False
    body = {'chat_id': tg_id, 'text': md_to_html(text)[:MAX_LEN] if markdown else text[:MAX_LEN],
            'parse_mode': 'HTML', 'disable_web_page_preview': True}
    if markup:
        body['reply_markup'] = markup
    try:
        r = requests.post(f'https://api.telegram.org/bot{token}/sendMessage', json=body, timeout=8)
        if r.status_code != 200:
            logger.warning('Телеграм не принял сообщение для %s: %s', tg_id, r.text[:300])
            return False
        if keep:
            return True
        try:
            remember(tg_id, r.json()['result']['message_id'])
        except (ValueError, KeyError, TypeError):
            pass
        return True
    except requests.RequestException:
        logger.warning('Телеграм недоступен', exc_info=True)
        return False


def fetch_avatar(tg_id: int) -> tuple[str, bytes] | None:
    """Аватарка из профиля телеграма: (file_unique_id, jpg). ('', b'') – аватарки нет или она скрыта.
    None – телеграм не ответил, попробуем позже."""
    token = current_app.config.get('TELEGRAM_BOT_TOKEN')
    if not token:
        return None
    base = f'https://api.telegram.org/bot{token}'
    try:
        r = requests.get(f'{base}/getUserProfilePhotos', params={'user_id': tg_id, 'limit': 1}, timeout=8)
        if r.status_code != 200:
            return None
        photos = r.json().get('result', {}).get('photos') or []
        if not photos:
            return '', b''
        # самый маленький размер не меньше 160 px – для кружка хватает
        sizes = sorted(photos[0], key=lambda p: p.get('width', 0))
        size = next((p for p in sizes if p.get('width', 0) >= 160), sizes[-1])
        r = requests.get(f'{base}/getFile', params={'file_id': size['file_id']}, timeout=8)
        path = r.json().get('result', {}).get('file_path') if r.status_code == 200 else None
        if not path:
            return None
        r = requests.get(f'https://api.telegram.org/file/bot{token}/{path}', timeout=15)
        if r.status_code != 200 or len(r.content) > 2_000_000:
            return None
        return size.get('file_unique_id', 'x'), r.content
    except (requests.RequestException, ValueError, KeyError):
        logger.warning('Не получилось скачать аватарку %s', tg_id, exc_info=True)
        return None


# ===== НОЧНАЯ ЧИСТКА ЧАТА =====

def remember(chat_id: int, message_id: int):
    """Запомнить сообщение в чате с ботом – ночью удалим."""
    if not chat_id or not message_id:
        return
    db.session.add(TgMessage(chat_id=chat_id, message_id=message_id))
    db.session.commit()


def clean_chats() -> int:
    """В 01:00 по Москве: удалить вчерашнюю переписку в телеграме. Записи (еда, вес, тренировки)
    остаются. Телеграм даёт удалять сообщения не старше 48 часов – чистим каждую ночь.
    Кто сейчас посреди анкеты – того не трогаем, чтобы не пропал вопрос."""
    token = current_app.config.get('TELEGRAM_BOT_TOKEN')
    busy = {u.tg_id for u in User.query.filter(User.onboarding_step.isnot(None)).all()}
    rows = TgMessage.query.order_by(TgMessage.chat_id, TgMessage.message_id).all()
    by_chat: dict[int, list[TgMessage]] = {}
    for row in rows:
        if row.chat_id not in busy:
            by_chat.setdefault(row.chat_id, []).append(row)
    deleted = 0
    for chat_id, items in by_chat.items():
        ids = [x.message_id for x in items]
        for i in range(0, len(ids), 100):
            part = ids[i:i + 100]
            if token:
                try:
                    r = requests.post(f'https://api.telegram.org/bot{token}/deleteMessages',
                                      json={'chat_id': chat_id, 'message_ids': part}, timeout=10)
                    if r.status_code == 200:
                        deleted += len(part)
                    else:
                        logger.info('Чат %s почистить не вышло: %s', chat_id, r.text[:200])
                except requests.RequestException:
                    logger.warning('Телеграм недоступен при чистке', exc_info=True)
                    continue
        for x in items:
            db.session.delete(x)
    db.session.commit()
    return deleted
