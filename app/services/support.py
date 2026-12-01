"""Техподдержка: обращения из бота и приложения. Их разбирает агент (Claude на компьютере админа):
вопросы – отвечает, мелкие правки – делает сам, всё крупное и странное – только после решения админа."""
from datetime import datetime, timedelta

from flask import current_app

from app.models import db, SupportTicket, User, ADMIN
from app.services.tg import send, buttons

DAILY_LIMIT = 5          # обращений в день от одного человека – защита от спама
MAX_LEN = 2000
STATUS_TEXT = {
    'new': 'новое', 'answered': 'отвечено', 'done': 'сделано', 'waiting_admin': 'ждёт решения админа',
    'approved': 'одобрено, в работе', 'rejected': 'отклонено', 'closed': 'закрыто',
}
OPEN = ('new', 'waiting_admin', 'approved', 'rejected')


def create(user: User, text: str, source: str = 'bot', context: str | None = None) -> tuple[SupportTicket | None, str]:
    """(обращение, текст ответа человеку). None – не приняли, в тексте почему."""
    text = (text or '').strip()[:MAX_LEN]
    if len(text) < 3:
        return None, 'Опиши проблему или пожелание хотя бы парой слов.'
    since = datetime.utcnow() - timedelta(days=1)
    if SupportTicket.query.filter(SupportTicket.user_id == user.id, SupportTicket.created_at >= since).count() >= DAILY_LIMIT:
        return None, 'Сегодня ты уже отправил много обращений – мы их разбираем. Если что-то срочное, напиши тренеру.'
    t = SupportTicket(user_id=user.id, text=text, source=source, context=(context or '')[:MAX_LEN] or None)
    db.session.add(t)
    db.session.commit()
    return t, (f"✅ Обращение №{t.id} принято. Посмотрим и ответим здесь, в боте – обычно в течение дня.\n"
               "Если вспомнишь подробности – отправь ещё одно через /support.")


def mine(user_id: int, limit: int = 5) -> list[SupportTicket]:
    return SupportTicket.query.filter_by(user_id=user_id).order_by(SupportTicket.id.desc()).limit(limit).all()


def admin_buttons(ticket_id: int) -> dict:
    return buttons([[('✅ Делать', f"tk:ok:{ticket_id}"), ('❌ Не делать', f"tk:no:{ticket_id}")]])


def admin_text(t: SupportTicket) -> str:
    u = db.session.get(User, t.user_id)
    who = f"{u.name or '?'} ({'тренер' if u.role == 'trainer' else 'спортсмен'})" if u else '?'
    lines = [f"🆘 Обращение №{t.id} – {STATUS_TEXT.get(t.status, t.status)}", f"От: {who}", '', t.text]
    if t.context:
        lines += ['', f"Что было перед этим:\n{t.context[:600]}"]
    if t.agent_note:
        lines += ['', f"🤖 Агент: {t.agent_note[:1500]}"]
    return '\n'.join(lines)


def ask_admin(t: SupportTicket) -> bool:
    """Агент не уверен – спрашиваем админа кнопками. Это единственное, что бот сам пишет админу."""
    admin_id = current_app.config.get('ADMIN_TELEGRAM_ID')
    if not admin_id:
        return False
    return send(admin_id, admin_text(t), admin_buttons(t.id), markdown=False, keep=True, to_admin=True)


def decide(admin: User, ticket_id: int, approve: bool) -> str:
    if admin.role != ADMIN:
        return 'Это кнопка для админа'
    t = db.session.get(SupportTicket, ticket_id)
    if not t:
        return 'Обращения нет'
    if t.status != 'waiting_admin':
        return f"Уже решено: {STATUS_TEXT.get(t.status, t.status)}"
    t.status = 'approved' if approve else 'rejected'
    db.session.commit()
    return (f"✅ №{t.id}: делаем. Агент возьмёт при следующем запуске и напишет человеку." if approve
            else f"❌ №{t.id}: не делаем. Агент вежливо ответит человеку.")


def reply(t: SupportTicket, text: str) -> bool:
    """Ответ человеку от поддержки. Ночная чистка его не удаляет."""
    u = db.session.get(User, t.user_id)
    if not u:
        return False
    return send(u.tg_id, f"💬 Поддержка, обращение №{t.id}:\n\n{text}", keep=True)


def open_list() -> list[SupportTicket]:
    return SupportTicket.query.filter(SupportTicket.status.in_(OPEN)).order_by(SupportTicket.id).all()
