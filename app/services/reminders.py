"""Всё, что бот присылает сам. Раз в минуту проверяем каждого: что пора отправить и что
ещё не отправляли. SentMark не даёт прислать одно и то же дважды после перезапуска."""
import logging
from datetime import date, datetime, timedelta

from sqlalchemy.exc import IntegrityError

from flask import current_app

from app.models import db, User, SentMark, Meal, Goal, GoalDone
from app.services import foods, body, goals, club, avatars, profile
from app.services.tg import send, buttons

logger = logging.getLogger(__name__)

BEFORE = timedelta(minutes=90)        # тренировка – за полтора часа, с кнопками «буду / не смогу»
GOALS_AT = 12                          # цели в день без тренировки – в полдень
ASK_AFTER = timedelta(minutes=10)      # «был?» – через 10 минут после конца
ASK_UNTIL = timedelta(hours=4)
EVENING_AT = (22, 30)


def mark(user_id: int, kind: str, ref: str) -> bool:
    """True – отметили сейчас, можно отправлять. False – уже отправляли."""
    if SentMark.query.filter_by(user_id=user_id, kind=kind, ref=ref).first():
        return False
    db.session.add(SentMark(user_id=user_id, kind=kind, ref=ref))
    try:
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        return False


def active_users() -> list[User]:
    # админу бот сам ничего не пишет
    return User.query.filter(User.is_active == True, User.onboarding_step.is_(None),  # noqa: E712
                             User.role != 'admin').all()


def tick(now: datetime | None = None) -> int:
    """Одна проверка для всех. Возвращает число отправленных сообщений."""
    now = now or datetime.now()
    sent = 0
    for user in active_users():
        try:
            sent += _user_tick(user, now)
        except Exception:
            db.session.rollback()
            logger.exception('Напоминания для %s упали', user.id)
    try:
        sent += onboarding_nudge(now)
    except Exception:
        db.session.rollback()
        logger.exception('Напоминание про анкету упало')
    if not current_app.config.get('TESTING'):
        try:
            avatars.refresh_due()
        except Exception:
            db.session.rollback()
            logger.exception('Аватарки упали')
    return sent


NUDGES = [(timedelta(hours=3), 'onb1'), (timedelta(hours=24), 'onb2')]


def onboarding_nudge(now: datetime) -> int:
    """Начал анкету и бросил – через 3 часа и через сутки напоминаем, на каком он вопросе.
    Ночью не пишем."""
    if not 10 <= now.hour < 21:
        return 0
    sent = 0
    stuck = User.query.filter(User.is_active == True, User.onboarding_step.isnot(None),  # noqa: E712
                              User.role != 'admin').all()
    for u in stuck:
        age = datetime.utcnow() - (u.created_at or datetime.utcnow())
        due = [kind for after, kind in NUDGES if age >= after]
        # давно бросившим – одно напоминание, а не все сразу
        if due and mark(u.id, due[-1], '1'):
            for kind in due[:-1]:
                mark(u.id, kind, '1')
            q = profile.QUESTIONS.get(u.onboarding_step, '')
            n = profile.STEPS.index(u.onboarding_step) + 1 if u.onboarding_step in profile.STEPS else 1
            sent += send(u.tg_id, f"👋 Ты не закончил анкету – осталось совсем чуть-чуть, вопрос {n} из "
                                  f"{len(profile.STEPS)}:\n\n{q}\n\nПросто ответь сообщением. "
                                  f"Непонятно, что делать – напиши /help")
    return sent


def rsvp_row(group_id: int, day: date, going: bool | None) -> list:
    return [('✅ Буду' if going is True else 'Буду', f"rsvp:{group_id}:{day}:1"),
            ('✖️ Не смогу' if going is False else 'Не смогу', f"rsvp:{group_id}:{day}:0")]


def goal_rows(items: list[dict]) -> list:
    return [[(('✅ ' if x['done'] else '▫️ ') + x['title'][:40], f"goal:{x['id']}")] for x in items]


def before_message(s: dict, going: bool | None, now: datetime, goal_items: list | None = None) -> tuple[str, dict]:
    g = s['group']
    r = club.roster(g, s['date'])
    minutes = int((club.session_start(s) - now).total_seconds() // 60)
    when = 'через полтора часа' if minutes >= 80 else f"через {max(minutes, 1)} мин"
    lines = [f"🥋 Тренировка {when}, в {g.start_time} – {g.name}, {r['location']}"]
    who = f"Ведёт {r['lead']['name']} · " if r['lead'] else ''
    lines.append(f"{who}будут {r['going']} из {r['members_count']}")
    lines.append('Ты отметил, что будешь 💪' if going else 'Придёшь?')
    rows = [rsvp_row(g.id, s['date'], going)]
    if goal_items:
        lines.append('\n🎯 Цели на сегодня – отмечай кнопками:')
        rows += goal_rows(goal_items)
    return '\n'.join(lines), buttons(rows)


def _user_tick(user: User, now: datetime) -> int:
    sent = 0
    today = now.date()
    groups = club.user_groups(user.id)
    todays = [s for s in club.sessions(groups, today, today) if not s['cancelled']]
    rsvp = club.rsvp_map(user.id, today, today)
    going_today = [s for s in todays if rsvp.get((s['group'].id, today)) is not False]
    goal_items = goals.as_json(user.id, today)
    open_goals = [x for x in goal_items if not x['done']]
    for s in going_today:
        start, ref = club.session_start(s), f"{s['group'].id}:{today}"
        # за полтора часа – с кнопками и целями дня
        if start - BEFORE <= now < start and mark(user.id, 'before', ref):
            with_goals = bool(open_goals) and mark(user.id, 'goals', today.isoformat())
            text, markup = before_message(s, rsvp.get((s['group'].id, today)), now, goal_items if with_goals else None)
            sent += send(user.tg_id, text, markup)
    # день без тренировки – цели в полдень, если они есть
    noon = datetime.combine(today, datetime.min.time()).replace(hour=GOALS_AT)
    if not going_today and open_goals and noon <= now < noon + timedelta(hours=3) \
            and mark(user.id, 'goals', today.isoformat()):
        sent += send(user.tg_id, '🎯 Цели на сегодня – отмечай кнопками:', buttons(goal_rows(goal_items)))
    # был?
    for s in going_today:
        end, ref = club.session_end(s), f"{s['group'].id}:{today}"
        if end + ASK_AFTER <= now < end + ASK_UNTIL:
            marked = club.attendance_map(user.id, today, today).get((s['group'].id, today))
            if not marked and mark(user.id, 'ask', ref):
                g = s['group']
                kb = buttons([[('💪 Был', f"att:{g.id}:{today}:1"), ('Не был', f"att:{g.id}:{today}:0")]])
                sent += send(user.tg_id, f"Как тренировка – {g.name}, {g.start_time}? Отметь:", kb)
    if user.role == 'trainer' and user.club_id:  # админ тренерских уведомлений не получает
        sent += _trainer_tick(user, now)
    # итоги недели: спортсменам – в воскресенье вечером, тренерам – в понедельник утром
    week_ref = (today - timedelta(days=today.weekday())).isoformat()
    if user.role == 'athlete' and today.weekday() == WEEK_REPORT[0] and now.hour >= WEEK_REPORT[1] \
            and mark(user.id, 'week', week_ref):
        text = week_report(user, today)
        if text:
            sent += send(user.tg_id, text)
    if user.role == 'trainer' and user.club_id and today.weekday() == TRAINER_DIGEST[0] \
            and now.hour >= TRAINER_DIGEST[1] and mark(user.id, 'tweek', week_ref):
        text = trainer_digest(user, today)
        if text:
            sent += send(user.tg_id, text)
    # итог дня
    evening =datetime.combine(today, datetime.min.time()).replace(hour=EVENING_AT[0], minute=EVENING_AT[1])
    if evening <= now and mark(user.id, 'evening', today.isoformat()):
        sent += send(user.tg_id, evening_summary(user, today))
    return sent


def _ask_time(s: dict) -> datetime:
    """Когда спрашивать тренеров «кто берёт»: утренние занятия – накануне в 20:00,
    остальные – в 9:00 того же дня."""
    start = club.session_start(s)
    if start.hour < 11:
        return datetime.combine(s['date'] - timedelta(days=1), datetime.min.time()).replace(hour=20)
    return datetime.combine(s['date'], datetime.min.time()).replace(hour=9)


def _trainer_tick(user: User, now: datetime) -> int:
    sent = 0
    today = now.date()
    sessions = [s for s in club.club_sessions(user.club_id, today, today + timedelta(days=1)) if not s['cancelled']]
    leads = club.leads([s['group'].id for s in sessions], today, today + timedelta(days=1))
    for s in sessions:
        g, start = s['group'], club.session_start(s)
        ref = f"{g.id}:{s['date']}"
        lead = leads.get((g.id, s['date']))
        if not lead and _ask_time(s) <= now < start and mark(user.id, 'whotakes', ref):
            day = 'Сегодня' if s['date'] == today else 'Завтра'
            kb = buttons([[('🙋 Беру', f"lead:{g.id}:{s['date']}")]])
            sent += send(user.tg_id, f"🥋 {day} {club.session_text(s, with_day=False)}\nКто ведёт?", kb)
        if lead and lead.trainer_id == user.id and s['date'] == today and start - BEFORE <= now < start \
                and mark(user.id, 'lead_soon', ref):
            r = club.roster(g, s['date'])
            sent += send(user.tg_id, f"⏰ Ты ведёшь в {g.start_time}: {club.session_text(s, with_day=False)}\n"
                                     f"В группе {len(r['members'])}, будут {r['going']}, не смогут {r['not_going']}")
    return sent


def _trainers(club_id: int, except_id: int) -> list[User]:
    return User.query.filter(User.club_id == club_id, User.id != except_id, User.is_active == True,  # noqa: E712
                             User.role == 'trainer').all()  # админ невидим – ему не пишем


def notify_lead_taken(trainer: User, group, day: date) -> int:
    """Тренерам – кто взял, спортсменам группы – кто у них ведёт."""
    s = {'group': group, 'date': day, 'cancelled': False, 'note': None}
    if club.session_start(s) <= datetime.now():
        return 0
    n = sum(send(o.tg_id, f"✅ {trainer.name} ведёт: {club.session_text(s)}") for o in _trainers(trainer.club_id, trainer.id))
    when = club.day_word(day)
    text = f"🥋 {when[:1].upper() + when[1:]} в {group.start_time} {group.name} ведёт {trainer.name}"
    for uid in club.group_members(group.id):
        u = db.session.get(User, uid)
        if u and u.is_active and u.onboarded:
            n += send(u.tg_id, text)
    return n


def notify_lead_released(trainer: User, group, day: date) -> int:
    """Тренер отказался – остальным снова «кто ведёт?» с кнопкой."""
    s = {'group': group, 'date': day, 'cancelled': False, 'note': None}
    if club.session_start(s) <= datetime.now():
        return 0
    kb = buttons([[('🙋 Беру', f"lead:{group.id}:{day}")]])
    return sum(send(o.tg_id, f"⚠️ {trainer.name} не сможет вести: {club.session_text(s)}\nКто ведёт?", kb)
               for o in _trainers(trainer.club_id, trainer.id))


WEEK_REPORT = (6, 19)       # воскресенье, 19:00
TRAINER_DIGEST = (0, 10)    # понедельник, 10:00
MISSING_DAYS = 14           # «давно не был» – две недели без отметки «был»


def _weeks(rows: list[dict], monday: date) -> tuple[int, int, int]:
    """(был на этой неделе, занятий на этой неделе, серия недель подряд с хотя бы одной тренировкой).
    Недели без занятий по расписанию серию не рвут."""
    by_week: dict[date, list[dict]] = {}
    for r in rows:
        if r['cancelled']:
            continue
        d = date.fromisoformat(r['date'])
        by_week.setdefault(d - timedelta(days=d.weekday()), []).append(r)
    this = by_week.get(monday, [])
    streak = 0
    for i in range(9):
        w = by_week.get(monday - timedelta(weeks=i))
        if not w:
            continue
        if any(r['present'] for r in w):
            streak += 1
        elif i == 0:
            continue  # эта неделя ещё не показатель, если не отметился – серия считается с прошлой
        else:
            break
    return sum(1 for r in this if r['present']), len(this), streak


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def week_report(user: User, day: date) -> str | None:
    """Итог недели спортсмену: тренировки и серия, плюс то, что он сам ведёт. Пусто – не пишем."""
    monday = day - timedelta(days=day.weekday())
    present, total, streak = _weeks(club.history(user.id, 63), monday)
    lines = [f"📅 Итог недели, {user.name or 'чемпион'}"]
    if total:
        lines.append(f"🥋 Тренировки: {present} из {total}")
        if present == total:
            lines.append('Ни одной пропущенной – так держать 💪')
        elif present == 0:
            lines.append('На этой неделе не получилось дойти – на следующей ждём 👊')
    if streak >= 2:
        lines.append(f"🔥 Серия: {streak} {_plural(streak, 'неделя', 'недели', 'недель')} подряд с тренировками")
    meals = Meal.query.filter(Meal.user_id == user.id, Meal.on_date >= monday, Meal.on_date <= day).all()
    if meals:
        days: dict[date, float] = {}
        for m in meals:
            days[m.on_date] = days.get(m.on_date, 0) + (m.kcal or 0)
        avg = round(sum(days.values()) / len(days))
        norm = f" при норме {user.kcal_target}" if user.kcal_target else ''
        lines.append(f"🍽 Еду записывал {len(days)} {_plural(len(days), 'день', 'дня', 'дней')}, в среднем {avg} ккал{norm}")
    s = body.summary(user.id, 7)
    if s['weight_change'] is not None:
        ch = s['weight_change']
        lines.append(f"⚖️ Вес: {s['weight']:g} кг ({'+' if ch > 0 else ''}{ch:g} за неделю)")
    if s['steps_avg']:
        lines.append(f"👟 Шаги: в среднем {s['steps_avg']} в день")
    if s['sleep_avg']:
        lines.append(f"😴 Сон: в среднем {s['sleep_avg']:g} ч")
    done = GoalDone.query.join(Goal, Goal.id == GoalDone.goal_id).filter(
        Goal.user_id == user.id, GoalDone.on_date >= monday, GoalDone.on_date <= day).count()
    if done:
        lines.append(f"🎯 Целей выполнено: {done}")
    if len(lines) == 1:
        return None  # ни тренировок, ни записей – пустой отчёт только раздражает
    if not total and not club.user_groups(user.id):
        lines.append('\nТренер ещё не поставил тебе группу – как поставит, буду напоминать о тренировках.')
    return '\n'.join(lines)


def trainer_digest(trainer: User, day: date) -> str | None:
    """Сводка тренеру по клубу: кто без группы и кто две недели не отмечался на тренировках."""
    athletes = User.query.filter(User.club_id == trainer.club_id, User.is_active == True,  # noqa: E712
                                 User.role == 'athlete', User.onboarding_step.is_(None)).all()
    if not athletes:
        return None
    no_group, missing, total_present, total_sessions = [], [], 0, 0
    last_monday = day - timedelta(days=day.weekday() + 7)
    for a in athletes:
        if not club.user_groups(a.id):
            no_group.append(a.name or '?')
            continue
        hist = [r for r in club.history(a.id, 60) if not r['cancelled']]
        week = [r for r in hist if last_monday.isoformat() <= r['date'] < (last_monday + timedelta(days=7)).isoformat()]
        total_present += sum(1 for r in week if r['present'])
        total_sessions += len(week)
        recent = [r for r in hist if r['date'] >= (day - timedelta(days=MISSING_DAYS)).isoformat()]
        if len(recent) >= 2 and not any(r['present'] for r in recent):
            last = next((r['date'] for r in hist if r['present']), None)
            missing.append(f"{a.name or '?'} – {'последний раз ' + last[8:10] + '.' + last[5:7] if last else 'ни разу не отмечался'}")
    lines = ['📊 Клуб за прошлую неделю']
    if total_sessions:
        lines.append(f"Отметок «был»: {total_present} из {total_sessions} ({round(total_present * 100 / total_sessions)}%)")
    if missing:
        lines.append(f"\n⚠️ Нет отметки «был» 2+ недели ({len(missing)}) – может, стоит написать:")
        lines += [f"• {x}" for x in missing[:15]]
    if no_group:
        lines.append(f"\n🆕 Без группы ({len(no_group)}): {', '.join(no_group[:15])}")
        lines.append('Поставь в приложении: «Тренер» → «Спортсмены» → нажми на человека. Пока группы нет, '
                     'бот не может напоминать ему о тренировках.')
    if not missing and not no_group:
        lines.append('Все в группах и ходят 💪')
    return '\n'.join(lines)


def evening_summary(user: User, day: date) -> str:
    meals = foods.day_meals(user.id, day)
    t = foods.totals(meals)
    lines = ['🌙 Итог дня']
    if not meals:
        lines.append('🍽 Еду сегодня не записывал')
    elif user.kcal_target:
        diff = t['kcal'] - user.kcal_target
        verdict = 'в норме' if abs(diff) <= user.kcal_target * 0.1 else (f"недобор {-diff}" if diff < 0 else f"перебор {diff}")
        lines.append(f"🍽 {t['kcal']} из {user.kcal_target} ккал – {verdict}, белок {t['protein']} из {user.protein_target} г")
    else:
        lines.append(f"🍽 {t['kcal']} ккал, белок {t['protein']} г")
    m = body.peek(user.id, day)
    lines.append(f"👟 Шаги: {m.steps if m.steps is not None else 'не записаны'}")
    lines.append(f"😴 Сон: {f'{m.sleep:g} ч' if m.sleep is not None else 'не записан'}")
    a, b = goals.progress(user.id, day)
    if b:
        lines.append(f"🎯 Цели: {a} из {b}")
    todays = [s for s in club.sessions(club.user_groups(user.id), day, day) if not s['cancelled']]
    if todays:
        att = club.attendance_map(user.id, day, day)
        for s in todays:
            a_ = att.get((s['group'].id, day))
            mark_ = 'был 💪' if a_ and a_.present else 'не был' if a_ else 'не отмечено'
            lines.append(f"🥋 {s['group'].name}: {mark_}")
    if m.steps is None:
        lines.append('\nНапиши шаги за сегодня, например «8500 шагов»')
    return '\n'.join(lines)


# ===== СООБЩЕНИЯ ОТ ДЕЙСТВИЙ ТРЕНЕРА =====

def notify_group_added(athlete: User, group) -> bool:
    nxt = next((s for s in club.sessions([group], date.today(), date.today() + timedelta(days=7))
                if not s['cancelled'] and club.session_start(s) > datetime.now()), None)
    text = f"🥋 Тренер поставил тебе занятия: {club.group_line(group)}"
    if nxt:
        text += f"\nБлижайшее – {club.session_text(nxt)}"
    return send(athlete.tg_id, text)


def notify_group_removed(athlete: User, group) -> bool:
    return send(athlete.tg_id, f"Тренер убрал у тебя группу: {group.name}")


def notify_cancel(group, day: date, note: str | None, restored: bool = False) -> int:
    s = {'group': group, 'date': day, 'cancelled': False, 'note': None}
    if restored:
        text = f"✅ Занятие состоится: {club.session_text(s)}"
    else:
        text = f"❌ Тренер отменил занятие: {club.session_text(s)}" + (f"\n{note}" if note else '')
    n = 0
    for uid in club.group_members(group.id):
        u = db.session.get(User, uid)
        if u and u.is_active:
            n += send(u.tg_id, text)
    return n
