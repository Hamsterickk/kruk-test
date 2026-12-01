"""Телеграм-бот: вход по приглашению, анкета, один чат и кнопки. Всё, что трогает базу,
выполняется в отдельном потоке внутри контекста Flask."""
import asyncio
import logging
from datetime import date, datetime, timedelta

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo, MenuButtonWebApp
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters

from app.models import db, User, Club, Message, AiUsage, Goal, ATHLETE, TRAINER, ADMIN
from app.services import chat, profile, goals, reminders, club, avatars, guide, support
from app.services.tg import md_to_html, send, remember, clean_chats
from app.services.club import new_code

logger = logging.getLogger(__name__)
INVITE_ONLY = ('Это тестовый бот клуба Kruk Team. Вход только по приглашению – попроси ссылку у тренера.')
USED_LINK = ('Эта ссылка уже использована: каждая ссылка-приглашение работает только для одного человека. '
             'Попроси у тренера новую – у него в приложении она уже есть.')


class Ctx:
    flask_app = None


async def run(fn, *args):
    """Синхронную работу с базой – в поток, внутри контекста приложения."""
    def wrapped():
        with Ctx.flask_app.app_context():
            try:
                return fn(*args)
            finally:
                db.session.remove()
    return await asyncio.to_thread(wrapped)


def _kb(rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows]) if rows else None


def _app_kb(text='Открыть приложение'):
    url = Ctx.flask_app.config.get('WEBAPP_URL')
    return InlineKeyboardMarkup([[InlineKeyboardButton(text, web_app=WebAppInfo(url=url))]]) if url else None


def _markup_from_dict(markup: dict | None):
    if not markup:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(b['text'], callback_data=b['callback_data']) for b in row]
                                 for row in markup.get('inline_keyboard', [])])


async def _reply(update: Update, text: str, markup=None):
    msg = update.effective_message
    try:
        sent = await msg.reply_text(md_to_html(text)[:3900], parse_mode=ParseMode.HTML, reply_markup=markup,
                                    disable_web_page_preview=True)
    except BadRequest:
        sent = await msg.reply_text(text[:3900], reply_markup=markup)
    await _track(sent)
    return sent


async def _track(message):
    """Всё, что есть в чате, запоминаем – в 01:00 бот это удалит."""
    if not message:
        return
    try:
        await run(remember, message.chat_id, message.message_id)
    except Exception:
        logger.warning('Не запомнил сообщение для чистки', exc_info=True)


async def track_incoming(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Отдельная группа обработчиков: срабатывает на каждое входящее и ничего не блокирует."""
    msg = update.message
    if msg and update.effective_chat and update.effective_chat.type == 'private':
        await _track(msg)


# ===== АНКЕТА =====

def question(user_id: int) -> tuple[str, list]:
    u = db.session.get(User, user_id)
    step = u.onboarding_step
    rows = []
    if step == 'name' and u.name:
        rows = [[(f"Оставить: {u.name}"[:40], 'ob:name_keep')]]
    if u.is_trainer:
        rows.append([('Пропустить анкету', 'ob:skip')])
    n = profile.STEPS.index(step) + 1 if step in profile.STEPS else 1
    return f"Анкета {n}/{len(profile.STEPS)}. {profile.QUESTIONS.get(step, '')}", rows


NORM_OFFER = ('🍽 Хочешь, посчитаю твою норму калорий и белка? Ещё 3 коротких вопроса: пол, рост, вес.\n'
              'Не нужно – просто пропусти, всё остальное работает и так.')
NORM_LATER = 'Ок 👌 Посчитать норму можно в любой момент: команда /norm или в приложении «Тело» → «Профиль».'


def extra_question(user_id: int) -> tuple[str, list]:
    u = db.session.get(User, user_id)
    step = u.profile_step
    rows = [[('Мужской', 'pf:sex:m'), ('Женский', 'pf:sex:f')]] if step == 'sex' else []
    rows.append([('Пропустить вопрос', 'pf:skip'), ('Потом', 'pf:stop')])
    return f"Норма {profile.EXTRA.index(step) + 1}/{len(profile.EXTRA)}. {profile.QUESTIONS[step]}", rows


def extra_start(user_id: int) -> bool:
    """Начать вопросы для нормы. False – всё уже заполнено."""
    u = db.session.get(User, user_id)
    u.profile_step = profile.next_extra(u)
    db.session.commit()
    return bool(u.profile_step)


def extra_skip(user_id: int) -> str | None:
    u = db.session.get(User, user_id)
    u.profile_step = profile.next_extra(u, u.profile_step) if u.profile_step else None
    db.session.commit()
    return u.profile_step


def extra_stop(user_id: int):
    u = db.session.get(User, user_id)
    u.profile_step = None
    db.session.commit()


def extra_pending(user_id: int) -> str | None:
    return db.session.get(User, user_id).profile_step


def extra_done_text(user_id: int) -> str:
    u = db.session.get(User, user_id)
    if u.kcal_target:
        return (f"Готово 🔥 {profile.norm_text(u)}.\nТеперь в приложении и в итоге дня видно, сколько осталось. "
                f"Поменять – «Тело» → «Профиль» или напиши «моя норма 2400».")
    return 'Записал. Для нормы не хватает пары ответов – добавишь, когда захочешь: /norm'


def _extra_answer(user_id: int, text: str) -> str | None:
    return profile.extra_answer(db.session.get(User, user_id), text)


def finish_text(user_id: int) -> str:
    u = db.session.get(User, user_id)
    lines = [f"Готово 🔥 Добро пожаловать, {u.name}!", '']
    if u.role == ATHLETE:
        lines.append('Группы и расписание тебе поставит тренер – я сразу напишу.')
    else:
        lines.append('Ты тренер: в приложении есть вкладка «Тренер» – спортсмены, группы, посещаемость.')
    lines += ['', chat.HELP]
    if u.role == TRAINER:
        lines += ['', 'Как звать спортсменов, ставить группы и брать занятия – /help']
    return '\n'.join(lines)


def notify_trainers_new(user_id: int):
    u = db.session.get(User, user_id)
    if u.role != ATHLETE:
        return
    trainers = User.query.filter(User.club_id == u.club_id, User.role == TRAINER, User.is_active == True).all()  # noqa: E712
    for t in trainers:
        send(t.tg_id, f"👋 Новый спортсмен: {u.name}. Поставь ему группы в приложении, вкладка «Тренер».")


def use_code(club, code: str | None):
    """Ссылка одноразовая: по ней вошли – выдаём клубу новую, старая больше не пускает."""
    if not club or not code:
        return
    if club.join_code == code:
        club.join_code = new_code()
    elif club.trainer_code == code:
        club.trainer_code = new_code()


def register(tg_id: int, first_name: str, username: str | None, code: str | None) -> dict:
    """Вход по /start. {'status': new|exists|inactive|invite, 'user_id'}"""
    admin_id = Ctx.flask_app.config['ADMIN_TELEGRAM_ID']
    user = User.query.filter_by(tg_id=tg_id).first()
    club = None
    role = None
    if code:
        club = Club.query.filter_by(join_code=code).first()
        role = ATHLETE if club else None
        if not club:
            club = Club.query.filter_by(trainer_code=code).first()
            role = TRAINER if club else None
    if tg_id == admin_id:
        club = club or Club.query.order_by(Club.id).first()
        role = ADMIN
    if user:
        changed = False
        if club and (not user.is_active or user.club_id != club.id):
            user.is_active, user.club_id = True, club.id
            changed = True
        if role and user.role != role and (role == ADMIN or (role == TRAINER and user.role == ATHLETE)):
            user.role = role
            changed = True
        if changed:
            use_code(club, code)
        db.session.commit()
        if not user.is_active:
            return {'status': 'inactive', 'user_id': user.id}
        return {'status': 'exists', 'user_id': user.id}
    if not club:
        return {'status': 'invite'}
    user = User(tg_id=tg_id, club_id=club.id, role=role, name=(first_name or '')[:40] or None,
                username=username, onboarding_step='name')
    db.session.add(user)
    use_code(club, code)
    db.session.commit()
    return {'status': 'new', 'user_id': user.id}


def _refresh_avatar(user_id: int):
    """На /start аватарку берём сразу, не ждём ночной проверки."""
    if Ctx.flask_app.config.get('TESTING'):
        return
    try:
        avatars.refresh(db.session.get(User, user_id))
    except Exception:
        db.session.rollback()
        logger.warning('Аватарка не обновилась', exc_info=True)


def user_state(tg_id: int) -> dict | None:
    u = User.query.filter_by(tg_id=tg_id).first()
    if not u:
        return None
    return {'id': u.id, 'active': u.is_active, 'step': u.onboarding_step, 'pstep': u.profile_step}


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg = update.effective_user
    code = context.args[0] if context.args else None
    res = await run(register, tg.id, tg.first_name, tg.username, code)
    if res['status'] == 'invite':
        await _reply(update, USED_LINK if code else INVITE_ONLY)
        return
    if res['status'] == 'inactive':
        await _reply(update, 'Тренер убрал тебя из клуба. Чтобы вернуться – попроси у него новую ссылку.')
        return
    state = await run(user_state, tg.id)
    # сначала ответ человеку, аватарка потом: телеграм бывает отвечает по 10+ секунд
    if state['step']:
        if res['status'] == 'new':
            await _reply(update, guide.WELCOME)
        text, rows = await run(question, state['id'])
        await _reply(update, text, _kb(rows))
    else:
        await _reply(update, 'На месте 👊 Пиши, что съел, вес, сон, шаги – или открой приложение.\n'
                             'Как всем пользоваться – /help', _app_kb())
    await run(_refresh_avatar, state['id'])


async def _after_answer(update: Update, user_id: int):
    state = await run(lambda: db.session.get(User, user_id).onboarding_step)
    if state:
        text, rows = await run(question, user_id)
        await _reply(update, text, _kb(rows))
        return
    await _reply(update, await run(finish_text, user_id), _app_kb())
    await run(notify_trainers_new, user_id)
    await _reply(update, NORM_OFFER, _kb([[('🍽 Посчитать норму', 'pf:start'), ('Не сейчас', 'pf:stop')]]))


async def _ask_extra(update: Update, user_id: int):
    """Следующий вопрос для нормы или итог, если вопросов больше нет."""
    if await run(extra_pending, user_id):
        text, rows = await run(extra_question, user_id)
        await _reply(update, text, _kb(rows))
    else:
        await _reply(update, await run(extra_done_text, user_id))


async def cmd_norm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = await run(user_state, update.effective_user.id)
    if not state or not state['active'] or state['step']:
        return
    await run(extra_start, state['id'])
    await _ask_extra(update, state['id'])


def _answer(user_id: int, value: str) -> str | None:
    return profile.answer(db.session.get(User, user_id), value)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg = update.effective_user
    state = await run(user_state, tg.id)
    if not state:
        await _reply(update, INVITE_ONLY)
        return
    if not state['active']:
        await _reply(update, 'Тренер убрал тебя из клуба. Чтобы вернуться – попроси у него новую ссылку.')
        return
    text = update.effective_message.text or ''
    if text.strip().lower().strip('!?. ') in HELP_WORDS:
        await cmd_help(update, context)
        return
    if context.user_data.pop('support_wait', False):
        await _reply(update, await run(_support_create, state['id'], text, 'bot'))
        return
    if state['step']:
        err = await run(_answer, state['id'], text)
        if err:
            q, rows = await run(question, state['id'])
            await _reply(update, f"{err}\n\n{q}", _kb(rows))
            return
        await _after_answer(update, state['id'])
        return
    prefix = ''
    if state['pstep']:
        err = await run(_extra_answer, state['id'], text)
        if not err:
            await _ask_extra(update, state['id'])
            return
        # написал не ответ, а что-то своё (еду, вопрос) – вопросы для нормы откладываем и разбираем как обычно
        await run(extra_stop, state['id'])
        prefix = 'Норму посчитаем потом – /norm\n\n'
    stop = asyncio.Event()
    typing = asyncio.create_task(_typing(context.bot, update.effective_chat.id, stop))
    try:
        out = await run(_handle, state['id'], text)
    finally:
        stop.set()
        await typing
    await _reply(update, prefix + out['text'], _markup_from_dict(out.get('markup')))


async def _typing(bot, chat_id: int, stop: asyncio.Event):
    """«печатает…» держится 5 секунд – обновляем, пока ИИ думает."""
    while not stop.is_set():
        try:
            await bot.send_chat_action(chat_id, ChatAction.TYPING)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop.wait(), 4.5)
        except asyncio.TimeoutError:
            pass


def _handle(user_id: int, text: str) -> dict:
    u = db.session.get(User, user_id)
    u.last_seen_at = datetime.utcnow()
    db.session.commit()
    return chat.handle(u, text)


async def on_other(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _reply(update, 'Я понимаю только текст. Напиши словами, что съел или что нужно.')


def _callback(user_id: int, data: str, rows: list) -> dict:
    u = db.session.get(User, user_id)
    out = {'text': chat.callback(u, data)}
    if data.split(':')[0] in ('goal', 'rsvp') and rows:
        out['rows'] = refresh_rows(u, rows)  # кнопки остаются, на них видно, что выбрано
    else:
        chat.save(u.id, 'assistant', out['text'])
    return out


def refresh_rows(u: User, rows: list) -> list:
    """Те же кнопки сообщения с новыми подписями: цели – ✅, «буду / не смогу» – выбранное."""
    out = []
    for row in rows:
        new = []
        for text, data in row:
            kind, _, rest = data.partition(':')
            if kind == 'goal':
                g = Goal.query.filter_by(id=int(rest or 0), user_id=u.id, is_active=True).first()
                if not g:
                    continue
                text = ('✅ ' if g.id in goals.done_ids([g.id]) else '▫️ ') + g.title[:40]
            elif kind == 'rsvp':
                gid, day, val = rest.split(':')
                day = date.fromisoformat(day)
                cur = club.rsvp_map(u.id, day, day).get((int(gid), day))
                text = reminders.rsvp_row(int(gid), day, cur)[0 if val == '1' else 1][0]
            new.append((text, data))
        if new:
            out.append(new)
    return out


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    tg = update.effective_user
    state = await run(user_state, tg.id)
    if not state or not state['active']:
        await q.answer('Нет доступа')
        return
    data = q.data or ''
    if data.startswith('help:'):
        await q.answer()
        _, kind, key = (data.split(':') + ['', ''])[:3]
        if kind == 'admin' and await run(_help_kind, tg.id) != 'admin':
            kind, key = 'athlete', 'menu'  # там адрес сервера и команды – только админу
        text, rows = guide.topic(kind, key)
        try:
            await q.edit_message_text(md_to_html(text), parse_mode=ParseMode.HTML, reply_markup=_kb(rows),
                                      disable_web_page_preview=True)
        except BadRequest:
            pass
        return
    if data in ('sup:new', 'sup:cancel'):
        await q.answer()
        if data == 'sup:new':
            context.user_data['support_wait'] = True
            await _reply(update, SUPPORT_PROMPT, _kb([[('Отмена', 'sup:cancel')]]))
        else:
            context.user_data.pop('support_wait', None)
            try:
                await q.edit_message_text('Ок, отменил. Понадобится – /support')
            except BadRequest:
                pass
        return
    if data.startswith('tk:'):
        _, verdict, tid = (data.split(':') + ['', ''])[:3]
        text = await run(_ticket_decide, tg.id, int(tid or 0), verdict == 'ok')
        await q.answer(text[:190])
        try:
            await q.edit_message_reply_markup(None)
        except BadRequest:
            pass
        await _reply(update, text)
        return
    if data.startswith('pf:'):
        await q.answer()
        if state['step']:
            return
        try:
            await q.edit_message_reply_markup(None)
        except BadRequest:
            pass
        action = data.split(':')
        if action[1] == 'start':
            await run(extra_start, state['id'])
            await _ask_extra(update, state['id'])
        elif action[1] == 'stop':
            await run(extra_stop, state['id'])
            await _reply(update, NORM_LATER)
        elif action[1] == 'skip':
            await run(extra_skip, state['id'])
            await _ask_extra(update, state['id'])
        elif action[1] == 'sex' and len(action) == 3 and state['pstep'] == 'sex':
            await run(_extra_answer, state['id'], action[2])
            await _ask_extra(update, state['id'])
        return
    if data.startswith('bc:'):
        await on_broadcast(update, context, data)
        return
    if data.startswith('ob:'):
        await q.answer()
        if not state['step']:
            return
        if data == 'ob:skip':
            await run(lambda: profile.skip(db.session.get(User, state['id'])) if db.session.get(User, state['id']).is_trainer else None)
        else:
            value = {'ob:name_keep': None}.get(data)
            if data == 'ob:name_keep':
                value = await run(lambda: db.session.get(User, state['id']).name)
            elif data.startswith('ob:sex:'):
                value = data.split(':')[2]
            err = await run(_answer, state['id'], value or '')
            if err:
                await _reply(update, err)
                return
        try:
            await q.edit_message_reply_markup(None)
        except BadRequest:
            pass
        await _after_answer(update, state['id'])
        return
    if state['step']:
        await q.answer('Сначала закончи анкету')
        return
    rows = [[(b.text, b.callback_data) for b in row if b.callback_data]
            for row in (q.message.reply_markup.inline_keyboard if q.message and q.message.reply_markup else [])]
    out = await run(_callback, state['id'], data, rows)
    if 'rows' in out:
        await q.answer(out['text'][:190])
        try:
            await q.edit_message_reply_markup(_kb(out['rows']))
        except BadRequest:
            pass
        return
    await q.answer()
    try:
        await q.edit_message_reply_markup(None)
    except BadRequest:
        pass
    await _reply(update, out['text'])


async def cmd_app(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _reply(update, 'Приложение:', _app_kb())


HELP_WORDS = ('help', 'хелп', 'помощь', 'инструкция', 'как пользоваться', 'что умеешь', 'что ты умеешь')


def _help_kind(tg_id: int) -> str:
    return guide.kind_for(User.query.filter_by(tg_id=tg_id).first())


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Инструкция разделами: тренеру – своя, спортсмену – своя. Работает и посреди анкеты."""
    kind = await run(_help_kind, update.effective_user.id)
    text, rows = guide.menu(kind)
    await _reply(update, text, _kb(rows))


def admin_stats(tg_id: int) -> str | None:
    u = User.query.filter_by(tg_id=tg_id).first()
    if not u or u.role != ADMIN:
        return None
    users = User.query.filter_by(is_active=True).all()
    week = datetime.utcnow() - timedelta(days=7)
    day = datetime.utcnow() - timedelta(days=1)
    active7 = sum(1 for x in users if x.last_seen_at and x.last_seen_at >= week)
    active1 = sum(1 for x in users if x.last_seen_at and x.last_seen_at >= day)
    msgs = Message.query.filter(Message.role == 'user', Message.created_at >= day).count()
    ai = AiUsage.query.filter_by(on_date=date.today()).all()
    c = db.session.get(Club, u.club_id)
    name = Ctx.flask_app.config['BOT_USERNAME']
    return (f"Пользователей: {len(users)}, из них анкету прошли {sum(1 for x in users if x.onboarded)}\n"
            f"Активны за сутки: {active1}, за 7 дней: {active7}\n"
            f"Сообщений за сутки: {msgs}\n"
            f"ИИ сегодня: {sum(a.requests for a in ai)} запросов, {sum(a.tokens for a in ai)} токенов\n\n"
            f"Ссылка спортсменам: https://t.me/{name}?start={c.join_code}\n"
            f"Ссылка тренерам: https://t.me/{name}?start={c.trainer_code}\n\n"
            f"Рассылка: /send и текст в том же сообщении\n"
            f"Поддержка: открытых обращений {len(support.open_list())}, ждут тебя "
            f"{sum(1 for t in support.open_list() if t.status == 'waiting_admin')} – /tickets")


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = await run(admin_stats, update.effective_user.id)
    if text:
        await _track(await update.effective_message.reply_text(text, disable_web_page_preview=True))


# ===== ТЕХПОДДЕРЖКА =====

SUPPORT_PROMPT = ('🆘 **Поддержка**\n\nОпиши одним сообщением, что случилось или что хочешь поменять. '
                  'Например: «не записывается еда», «не пришло напоминание», «хочу, чтобы бот умел…».\n\n'
                  'Отвечаем здесь же, в боте – обычно в течение дня.')


def _support_create(user_id: int, text: str, source: str) -> str:
    return support.create(db.session.get(User, user_id), text, source)[1]


def _support_mine(user_id: int) -> str:
    items = support.mine(user_id)
    if not items:
        return ''
    lines = ['\n\nТвои обращения:']
    lines += [f"• №{t.id} – {support.STATUS_TEXT.get(t.status, t.status)}: {t.text[:50]}" for t in items]
    return '\n'.join(lines)


async def cmd_support(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/support текст – сразу обращение. Просто /support – бот ждёт описание следующим сообщением."""
    state = await run(user_state, update.effective_user.id)
    if not state or not state['active']:
        await _reply(update, INVITE_ONLY)
        return
    parts = (update.effective_message.text or '').split(None, 1)
    if len(parts) > 1 and parts[1].strip():
        await _reply(update, await run(_support_create, state['id'], parts[1], 'bot'))
        return
    context.user_data['support_wait'] = True
    await _reply(update, SUPPORT_PROMPT + await run(_support_mine, state['id']), _kb([[('Отмена', 'sup:cancel')]]))


def _ticket_decide(tg_id: int, ticket_id: int, approve: bool) -> str:
    u = User.query.filter_by(tg_id=tg_id).first()
    return support.decide(u, ticket_id, approve) if u else 'Нет доступа'


def _tickets_overview(tg_id: int) -> list[tuple[str, dict | None]] | None:
    u = User.query.filter_by(tg_id=tg_id).first()
    if not u or u.role != ADMIN:
        return None
    items = support.open_list()
    if not items:
        return [('Открытых обращений нет 👌', None)]
    out = [(f"Открытых обращений: {len(items)}", None)]
    for t in items[-10:]:
        out.append((support.admin_text(t), support.admin_buttons(t.id) if t.status == 'waiting_admin' else None))
    return out


async def cmd_tickets(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Админу: открытые обращения. Те, что ждут решения, – с кнопками «Делать / Не делать»."""
    items = await run(_tickets_overview, update.effective_user.id)
    if items is None:
        return
    for text, markup in items:
        sent = await update.effective_message.reply_text(text[:3900], reply_markup=_markup_from_dict(markup),
                                                         disable_web_page_preview=True)
        await _track(sent)


# ===== РАССЫЛКА (только админ) =====

AUDIENCES = {'all': 'всем', 'ath': 'спортсменам', 'tr': 'тренерам'}


def _is_admin(tg_id: int) -> bool:
    u = User.query.filter_by(tg_id=tg_id).first()
    return bool(u and u.role == ADMIN)


def _recipients(kind: str) -> list[int]:
    q = User.query.filter(User.is_active == True, User.role != ADMIN)  # noqa: E712
    if kind == 'ath':
        q = q.filter(User.role == ATHLETE)
    elif kind == 'tr':
        q = q.filter(User.role == TRAINER)
    return [u.tg_id for u in q.all()]


def _broadcast(kind: str, text: str) -> tuple[int, int]:
    import time
    ok = fail = 0
    for tg_id in _recipients(kind):
        if send(tg_id, text, keep=True):  # рассылку ночная чистка не трогает
            ok += 1
        else:
            fail += 1
        time.sleep(0.05)  # телеграм пускает ~30 сообщений в секунду
    return ok, fail


async def cmd_send(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/send Текст – бот показывает, как это будет выглядеть, и спрашивает, кому отправить."""
    if not await run(_is_admin, update.effective_user.id):
        return
    raw = update.effective_message.text or ''
    parts = raw.split(None, 1)
    text = parts[1].strip() if len(parts) > 1 else ''
    if not text:
        await _reply(update, 'Напиши текст рассылки в том же сообщении после команды, например:\n\n'
                             '/send Завтра тренировки не будет, зал закрыт 🙏\n\n'
                             'Можно в несколько строк. **Жирный** – двумя звёздочками.')
        return
    context.user_data['broadcast'] = text
    counts = {k: len(await run(_recipients, k)) for k in AUDIENCES}
    await _reply(update, f"📣 Так увидят рассылку:\n\n{text}")
    rows = [[(f"Всем ({counts['all']})", 'bc:all')],
            [(f"Спортсменам ({counts['ath']})", 'bc:ath'), (f"Тренерам ({counts['tr']})", 'bc:tr')],
            [('Отмена', 'bc:no')]]
    await _reply(update, 'Кому отправить?', _kb(rows))


async def on_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE, data: str):
    q = update.callback_query
    if not await run(_is_admin, update.effective_user.id):
        await q.answer('Нет доступа')
        return
    kind = data.split(':', 1)[1]
    text = context.user_data.pop('broadcast', None)
    if kind == 'no' or kind not in AUDIENCES or not text:
        await q.answer()
        await q.edit_message_text('Рассылка отменена' if kind == 'no' else 'Рассылка устарела – отправь /send ещё раз')
        return
    await q.answer('Отправляю…')
    await q.edit_message_text(f"⏳ Отправляю {AUDIENCES[kind]}…")
    ok, fail = await run(_broadcast, kind, text)
    tail = f", не дошло {fail} (заблокировали бота)" if fail else ''
    await q.edit_message_text(f"✅ Рассылка {AUDIENCES[kind]}: доставлено {ok}{tail}")


# ===== ЗАПУСК =====

async def tick_job():
    try:
        await run(reminders.tick)
    except Exception:
        logger.exception('Напоминания упали')


def _clean_all() -> int:
    n = clean_chats()
    chat.clear_all()
    return n


async def clean_job():
    """01:00 по Москве: чат в телеграме и в приложении – с чистого листа."""
    try:
        n = await run(_clean_all)
        logger.info('Ночная чистка: удалено сообщений в телеграме %s', n)
    except Exception:
        logger.exception('Ночная чистка упала')


async def setup_menu(app: Application):
    url = Ctx.flask_app.config.get('WEBAPP_URL')
    if url:
        try:
            await app.bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text='Приложение', web_app=WebAppInfo(url=url)))
        except Exception:
            logger.warning('Не получилось поставить кнопку приложения', exc_info=True)
    try:
        await app.bot.set_my_commands([('help', 'Инструкция: как пользоваться'), ('app', 'Открыть приложение'),
                                       ('norm', 'Посчитать норму калорий'), ('support', 'Написать в поддержку'),
                                       ('start', 'Перезапустить бота')])
    except Exception:
        logger.warning('Не получилось поставить список команд', exc_info=True)


def build(flask_app) -> Application:
    Ctx.flask_app = flask_app
    application = Application.builder().token(flask_app.config['TELEGRAM_BOT_TOKEN']).post_init(setup_menu).build()
    application.add_handler(MessageHandler(filters.ALL, track_incoming), group=-1)
    application.add_handler(CommandHandler('start', start))
    application.add_handler(CommandHandler('app', cmd_app))
    application.add_handler(CommandHandler('help', cmd_help))
    application.add_handler(CommandHandler('admin', cmd_admin))
    application.add_handler(CommandHandler('send', cmd_send))
    application.add_handler(CommandHandler('norm', cmd_norm))
    application.add_handler(CommandHandler('support', cmd_support))
    application.add_handler(CommandHandler('tickets', cmd_tickets))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    application.add_handler(MessageHandler(~filters.TEXT & ~filters.COMMAND, on_other))
    return application
