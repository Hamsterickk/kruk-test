"""API спортсмена: профиль, еда, вес-сон-шаги, цели, клуб, чат. Всё – только своё."""
from datetime import date, datetime, timedelta

import os

from flask import Blueprint, jsonify, request, g, send_file, abort

from app.auth import user_required
from app.models import db, Club, Food, Meal, Goal, Location
from app.services import foods, body, goals, club, chat, profile, ai, avatars, guide, support

bp = Blueprint('athlete', __name__)


def _num(value, lo, hi):
    try:
        v = float(str(value).replace(',', '.'))
    except (TypeError, ValueError):
        return None
    return v if lo <= v <= hi else None


def _day(raw, back: int = 6):
    """Дата из запроса: сегодня или задним числом в пределах недели."""
    if not raw:
        return date.today()
    try:
        d = date.fromisoformat(str(raw))
    except ValueError:
        return None
    return d if date.today() - timedelta(days=back) <= d <= date.today() else None


# ===== ПРОФИЛЬ =====

@bp.route('/me')
@user_required
def me():
    u = g.user
    c = db.session.get(Club, u.club_id) if u.club_id else None
    return jsonify({
        'id': u.id, 'name': u.name, 'role': u.role, 'is_trainer': u.is_trainer, 'club': c.name if c else None,
        'avatar': avatars.url(u), 'kcal_target': u.kcal_target, 'protein_target': u.protein_target,
        'kcal_manual': bool(u.kcal_manual), 'protein_manual': bool(u.protein_manual),
        'sex': u.sex, 'age': u.age, 'height_cm': u.height_cm, 'ai_left': ai.left_today(u.id),
    })


@bp.route('/me', methods=['POST'])
@user_required
def update_me():
    u, data = g.user, request.json or {}
    if 'age' in data:
        a = _num(data['age'], 5, 90)
        if a is None:
            return jsonify({'error': 'Возраст от 5 до 90'}), 400
        u.age = int(a)
    if data.get('sex') in ('m', 'f'):
        u.sex = data['sex']
    if 'height_cm' in data:
        h = _num(data['height_cm'], 120, 230)
        if h is None:
            return jsonify({'error': 'Рост от 120 до 230 см'}), 400
        u.height_cm = int(h)
    if data.get('name'):
        name = profile.clean_name(str(data['name']))
        if not name:
            return jsonify({'error': 'Имя – только буквы, до 40 символов'}), 400
        u.name = name
    # норма: число – своя навсегда, пусто – снова по анкете
    for key, flag in (('kcal_target', 'kcal_manual'), ('protein_target', 'protein_manual')):
        if key not in data:
            continue
        if data[key] in (None, ''):
            setattr(u, flag, False)
            continue
        v = _num(data[key], 0, 100000)
        err = profile.set_targets(u, **({'kcal': v} if key == 'kcal_target' else {'protein': v})) if v is not None else 'Норма числом'
        if err:
            db.session.rollback()
            return jsonify({'error': err}), 400
    profile.compute_targets(u, profile.latest_weight(u.id))
    db.session.commit()
    return me()


@bp.route('/avatar/<int:user_id>')
def avatar(user_id):
    """Картинка по подписанной ссылке из ответов API – чужую без подписи не открыть."""
    if not avatars.check_sign(user_id, request.args.get('s', '')):
        abort(404)
    path = avatars.file_path(user_id)
    if not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype='image/jpeg', max_age=7 * 86400)


@bp.route('/today')
@user_required
def today():
    u = g.user
    t = foods.totals(foods.day_meals(u.id))
    m = body.peek(u.id, date.today())
    return jsonify({
        'food': t, 'kcal_target': u.kcal_target, 'protein_target': u.protein_target,
        'weight': m.weight, 'sleep': m.sleep, 'steps': m.steps,
        'goals': goals.as_json(u.id),
        'sessions': _trainer_sessions(u) if u.is_trainer else _my_sessions(u),
        'week': dict(zip(('present', 'total'), club.week_count(u.id))),
    })


def _card(s: dict, u, rs: dict | None = None, att: dict | None = None) -> dict:
    """Занятие для главной: кто ведёт, сколько придёт, список. Своё «буду» и «был» – отдельно."""
    r = club.roster(s['group'], s['date'])
    key = (s['group'].id, s['date'])
    a = (att or {}).get(key)
    r.update({'my_going': (rs or {}).get(key), 'my_present': a.present if a else None,
              'by_trainer': bool(a and a.set_by == 'trainer')})
    return r


def _my_sessions(u) -> list[dict]:
    """Спортсмену – его занятия на неделю вперёд. Прошедшее держим 4 часа, чтобы отметить «был»."""
    start, end = date.today(), date.today() + timedelta(days=7)
    rs, att = club.rsvp_map(u.id, start, end), club.attendance_map(u.id, start, start)
    sess = [s for s in club.sessions(club.user_groups(u.id), start, end)
            if club.session_end(s) + timedelta(hours=4) > datetime.now()]
    return [_card(s, u, rs, att) for s in sess[:6]]


def _trainer_sessions(u) -> list[dict]:
    """Тренеру – все занятия клуба сегодня и завтра."""
    sess = [s for s in club.club_sessions(u.club_id, date.today(), date.today() + timedelta(days=1))
            if club.session_end(s) + timedelta(hours=4) > datetime.now()]
    return [_card(s, u) for s in sess]


# ===== ЕДА =====

def _meal_json(m: Meal) -> dict:
    return {'id': m.id, 'name': m.name, 'grams': round(m.grams), 'kcal': round(m.kcal),
            'protein': round(m.protein, 1), 'fat': round(m.fat, 1), 'carbs': round(m.carbs, 1),
            'estimated': m.estimated, 'time': m.created_at.strftime('%H:%M') if m.created_at else ''}


def _food_json(f: Food) -> dict:
    return {'id': f.id, 'name': f.name, 'kcal': f.kcal, 'protein': f.protein, 'fat': f.fat, 'carbs': f.carbs,
            'portion': f.portion, 'personal': f.user_id is not None}


@bp.route('/food/today')
@user_required
def food_today():
    u = g.user
    meals = foods.day_meals(u.id)
    return jsonify({'meals': [_meal_json(m) for m in meals], 'totals': foods.totals(meals),
                    'kcal_target': u.kcal_target, 'protein_target': u.protein_target})


@bp.route('/food/search')
@user_required
def food_search():
    return jsonify([_food_json(f) for f in foods.search(g.user.id, request.args.get('q', ''), limit=15)])


@bp.route('/food/log', methods=['POST'])
@user_required
def food_log():
    data = request.json or {}
    food = db.session.get(Food, int(data.get('food_id') or 0))
    if not food or (food.user_id not in (None, g.user.id)):
        return jsonify({'error': 'Продукт не найден'}), 404
    grams = _num(data.get('grams') or food.portion or 100, 1, 3000)
    if grams is None:
        return jsonify({'error': 'Вес порции от 1 до 3000 г'}), 400
    meal = foods.log_from_food(g.user.id, food, grams=grams)
    db.session.commit()
    return jsonify(_meal_json(meal))


@bp.route('/food/ai', methods=['POST'])
@user_required
def food_ai():
    """Продукта нет в базе – ИИ сам прикидывает КБЖУ и записывает (с пометкой ≈)."""
    data = request.json or {}
    name = str(data.get('name') or '').strip()[:120]
    if sum(ch.isalpha() for ch in name) < 2:
        return jsonify({'error': 'Напиши, что съел'}), 400
    grams = _num(data.get('grams'), 1, 3000) if data.get('grams') not in (None, '') else None
    if data.get('grams') not in (None, '') and grams is None:
        return jsonify({'error': 'Вес порции от 1 до 3000 г'}), 400
    if ai.left_today(g.user.id) == 0:
        return jsonify({'error': 'ИИ на сегодня закончился. Добавь продукт в «Мою базу» – цифры с упаковки'}), 429
    last = Meal.query.filter_by(user_id=g.user.id).order_by(Meal.id.desc()).first()
    last_id = last.id if last else 0
    text = f"Запиши еду, съел сегодня: {name}" + (f", {grams:g} г" if grams else '')
    try:
        out = ai.reply(g.user, text, [])
    except ai.AiUnavailable:
        return jsonify({'error': 'ИИ сейчас не отвечает, попробуй через минуту или напиши в чат'}), 503
    except Exception:
        db.session.rollback()
        return jsonify({'error': 'Не получилось, попробуй ещё раз'}), 500
    new = Meal.query.filter(Meal.user_id == g.user.id, Meal.id > last_id).order_by(Meal.id).all()
    if not new:
        return jsonify({'error': out.get('text') or 'ИИ не смог посчитать, попробуй написать иначе'}), 422
    return jsonify({'meals': [_meal_json(m) for m in new], 'left': ai.left_today(g.user.id)})


@bp.route('/support', methods=['POST'])
@user_required
def support_send():
    t, answer = support.create(g.user, str((request.json or {}).get('text') or ''), 'app')
    if not t:
        return jsonify({'error': answer}), 400
    return jsonify({'id': t.id, 'reply': answer})


@bp.route('/support')
@user_required
def support_mine():
    return jsonify([{'id': t.id, 'text': t.text[:80], 'status': support.STATUS_TEXT.get(t.status, t.status)}
                    for t in support.mine(g.user.id)])


@bp.route('/guide')
@user_required
def guide_json():
    return jsonify(guide.as_json(g.user))


@bp.route('/food/meal/<int:meal_id>', methods=['POST', 'DELETE'])
@user_required
def food_meal(meal_id):
    meal = Meal.query.filter_by(id=meal_id, user_id=g.user.id).first()
    if not meal:
        return jsonify({'error': 'Запись не найдена'}), 404
    if request.method == 'DELETE':
        db.session.delete(meal)
        db.session.commit()
        return jsonify({'ok': True})
    grams = _num((request.json or {}).get('grams'), 1, 3000)
    if grams is None:
        return jsonify({'error': 'Вес от 1 до 3000 г'}), 400
    k = grams / meal.grams if meal.grams else 1
    meal.kcal, meal.protein, meal.fat, meal.carbs = (round(v * k, 1) for v in (meal.kcal, meal.protein, meal.fat, meal.carbs))
    meal.grams = round(grams)
    db.session.commit()
    return jsonify(_meal_json(meal))


@bp.route('/food/base')
@user_required
def food_base():
    rows = Food.query.filter_by(user_id=g.user.id).order_by(Food.name).all()
    return jsonify([_food_json(f) for f in rows])


@bp.route('/food/base', methods=['POST'])
@user_required
def food_base_add():
    data = request.json or {}
    name = str(data.get('name') or '').strip()
    kcal = _num(data.get('kcal'), 0, 950)
    p, f, c = (_num(data.get(k) or 0, 0, 100) for k in ('protein', 'fat', 'carbs'))
    portion = _num(data.get('portion'), 1, 3000) if data.get('portion') not in (None, '') else None
    if not name or kcal is None or None in (p, f, c) or p + f + c > 100.5:
        return jsonify({'error': 'Нужны название и КБЖУ на 100 г: белки + жиры + углеводы не больше 100'}), 400
    food = foods.remember_food(g.user.id, name, kcal, p, f, c, portion)
    return jsonify(_food_json(food))


@bp.route('/food/base/<int:food_id>', methods=['DELETE'])
@user_required
def food_base_delete(food_id):
    food = Food.query.filter_by(id=food_id, user_id=g.user.id).first()
    if not food:
        return jsonify({'error': 'Продукт не найден'}), 404
    db.session.delete(food)
    db.session.commit()
    return jsonify({'ok': True})


@bp.route('/food/yesterday')
@user_required
def food_yesterday():
    y = date.today() - timedelta(days=1)
    meals = foods.day_meals(g.user.id, y)
    today_keys = {(foods.norm(m.name), round(m.grams)) for m in foods.day_meals(g.user.id)}
    return jsonify({'meals': [_meal_json(m) for m in meals], 'kcal': foods.totals(meals)['kcal'],
                    'done': bool(meals) and all((foods.norm(m.name), round(m.grams)) in today_keys for m in meals)})


@bp.route('/food/repeat', methods=['POST'])
@user_required
def food_repeat():
    """Повторить вчерашние записи: все или выбранные id."""
    ids = set((request.json or {}).get('ids') or [])
    y = date.today() - timedelta(days=1)
    meals = [m for m in foods.day_meals(g.user.id, y) if not ids or m.id in ids]
    if not meals:
        return jsonify({'error': 'Вчера ничего не записано'}), 404
    for m in meals:
        per100 = {k: getattr(m, k) * 100 / m.grams if m.grams else 0 for k in ('kcal', 'protein', 'fat', 'carbs')}
        foods.add_meal(g.user.id, m.name, m.grams, per100, estimated=m.estimated)
    db.session.commit()
    return jsonify({'ok': True, 'count': len(meals)})


# ===== ВЕС, СОН, ШАГИ =====

@bp.route('/body')
@user_required
def body_week():
    offset = max(0, min(52, request.args.get('week', 0, type=int)))
    return jsonify({'days': body.week(g.user.id, offset), 'summary': body.summary(g.user.id), 'week': offset})


@bp.route('/body', methods=['POST'])
@user_required
def body_save():
    data = request.json or {}
    day = _day(data.get('date'))
    if not day:
        return jsonify({'error': 'Задним числом – только за последнюю неделю'}), 400
    w = _num(data['weight'], 30, 250) if data.get('weight') not in (None, '') else None
    s = _num(data['sleep'], 0.5, 16) if data.get('sleep') not in (None, '') else None
    st = body.parse_steps(str(data['steps'])) if data.get('steps') not in (None, '') else None
    if data.get('weight') not in (None, '') and w is None:
        return jsonify({'error': 'Вес от 30 до 250 кг'}), 400
    if data.get('sleep') not in (None, '') and s is None:
        return jsonify({'error': 'Сон от 0.5 до 16 часов'}), 400
    if data.get('steps') not in (None, '') and (st is None or st > 100000):
        return jsonify({'error': 'Шаги числом, например 8000 или 8к'}), 400
    if w is None and s is None and st is None:
        return jsonify({'error': 'Нечего записывать'}), 400
    body.save(g.user.id, day, w, s, st)
    if w is not None and day == date.today():
        profile.compute_targets(g.user, w)
        db.session.commit()
    return jsonify({'ok': True})


# ===== ЦЕЛИ =====

@bp.route('/goals')
@user_required
def goals_list():
    return jsonify(goals.as_json(g.user.id))


@bp.route('/goals', methods=['POST'])
@user_required
def goals_add():
    data = request.json or {}
    title = str(data.get('title') or '').strip()
    if not title:
        return jsonify({'error': 'Напиши цель'}), 400
    goal = goals.add(g.user.id, title, daily=bool(data.get('daily', True)))
    return jsonify({'id': goal.id})


@bp.route('/goals/<int:goal_id>/toggle', methods=['POST'])
@user_required
def goals_toggle(goal_id):
    goal = Goal.query.filter_by(id=goal_id, user_id=g.user.id, is_active=True).first()
    if not goal:
        return jsonify({'error': 'Цель не найдена'}), 404
    done = goal.id in goals.done_ids([goal.id])
    goals.set_done(goal, not done)
    return jsonify({'done': not done})


@bp.route('/goals/<int:goal_id>', methods=['DELETE'])
@user_required
def goals_delete(goal_id):
    goal = Goal.query.filter_by(id=goal_id, user_id=g.user.id, is_active=True).first()
    if not goal:
        return jsonify({'error': 'Цель не найдена'}), 404
    if goal.created_by and goal.created_by != g.user.id:
        return jsonify({'error': 'Эту цель поставил тренер, убрать её может только он'}), 403
    goals.remove(goal)
    return jsonify({'ok': True})


# ===== КЛУБ =====

@bp.route('/club')
@user_required
def club_my():
    u = g.user
    locs = Location.query.filter_by(club_id=u.club_id).order_by(Location.id).all()
    return jsonify({'groups': [club.group_json(x) for x in club.user_groups(u.id)],
                    'locations': [{'id': l.id, 'name': l.name, 'address': l.address} for l in locs],
                    'history': club.history(u.id, 30), 'stats': club.attendance_stats(u.id, 30)})


@bp.route('/club/attendance', methods=['POST'])
@user_required
def club_attendance():
    data = request.json or {}
    day = _day(data.get('date'), back=30)
    group_id = int(data.get('group_id') or 0)
    if not day or group_id not in [x.id for x in club.user_groups(g.user.id)]:
        return jsonify({'error': 'Такого занятия у тебя нет'}), 400
    if not any(s['date'] == day and not s['cancelled'] for s in club.sessions([db.session.get(club.Group, group_id)], day, day)):
        return jsonify({'error': 'В этот день занятия не было'}), 400
    existing = club.attendance_map(g.user.id, day, day).get((group_id, day))
    if existing and existing.set_by == 'trainer' and 'present' in data:
        return jsonify({'error': 'Посещение уже отметил тренер, поменять может только он'}), 403
    present = data.get('present') if 'present' in data else (existing.present if existing else True)
    club.set_attendance(g.user.id, group_id, day, present, 'self' if not existing or existing.set_by == 'self' else 'trainer',
                        data.get('note') if 'note' in data else None)
    return jsonify({'ok': True})


@bp.route('/club/rsvp', methods=['POST'])
@user_required
def club_rsvp():
    data = request.json or {}
    try:
        day = date.fromisoformat(str(data.get('date')))
    except ValueError:
        day = None
    group_id = int(data.get('group_id') or 0)
    grp = db.session.get(club.Group, group_id)
    if not day or not grp or group_id not in [x.id for x in club.user_groups(g.user.id)] or day < date.today() \
            or day > date.today() + timedelta(days=14) or day.weekday() not in grp.days:
        return jsonify({'error': 'Такого занятия у тебя нет'}), 400
    club.set_rsvp(g.user.id, group_id, day, bool(data.get('going')))
    return jsonify({'ok': True})


# ===== ЧАТ =====

@bp.route('/chat')
@user_required
def chat_history():
    return jsonify([{'id': m.id, 'role': m.role, 'content': m.content} for m in chat.history(g.user.id, 100)])


@bp.route('/chat', methods=['POST'])
@user_required
def chat_send():
    text = str((request.json or {}).get('text') or '').strip()
    if not text:
        return jsonify({'error': 'Пустое сообщение'}), 400
    out = chat.handle(g.user, text)
    actions = []
    for row in (out.get('markup') or {}).get('inline_keyboard', []):
        actions += [{'label': b['text'], 'data': b['callback_data']} for b in row if 'callback_data' in b]
    last = chat.history(g.user.id, 1)
    return jsonify({'reply': out['text'], 'actions': actions, 'id': last[0].id if last else None})


@bp.route('/chat/action', methods=['POST'])
@user_required
def chat_action():
    data = str((request.json or {}).get('data') or '')
    text = chat.callback(g.user, data)
    m = chat.save(g.user.id, 'assistant', text)
    return jsonify({'reply': text, 'id': m.id})


@bp.route('/chat/<int:msg_id>', methods=['DELETE'])
@user_required
def chat_delete(msg_id):
    m = chat.Message.query.filter_by(id=msg_id, user_id=g.user.id).first()
    if not m:
        return jsonify({'error': 'Сообщение не найдено'}), 404
    db.session.delete(m)
    db.session.commit()
    return jsonify({'ok': True})
