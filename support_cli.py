"""Пульт агента техподдержки. Запускается на сервере по ssh, текст – через stdin.

  list               – очередь агента: новые, одобренные и отклонённые админом (JSON)
  show ID            – одно обращение (JSON)
  reply ID STATUS    – ответить человеку текстом из stdin и поставить статус (answered / done / closed)
  ask ID             – отправить админу на решение, в stdin – что агент понял и что предлагает
  note ID            – записать заметку агента из stdin, статус не меняется
"""
import json
import sys

from app import create_app
from app.models import db, SupportTicket, User
from app.services import support

FINAL = ('answered', 'done', 'closed')


def as_json(t: SupportTicket) -> dict:
    u = db.session.get(User, t.user_id)
    return {'id': t.id, 'status': t.status, 'source': t.source, 'text': t.text, 'context': t.context,
            'agent_note': t.agent_note, 'created_at': t.created_at.isoformat() if t.created_at else None,
            'user': {'name': u.name, 'role': u.role} if u else None}


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 1
    cmd = argv[0]
    app = create_app()
    with app.app_context():
        if cmd == 'list':
            rows = SupportTicket.query.filter(SupportTicket.status.in_(['new', 'approved', 'rejected'])) \
                .order_by(SupportTicket.id).all()
            print(json.dumps([as_json(t) for t in rows], ensure_ascii=False, indent=1))
            return 0
        t = db.session.get(SupportTicket, int(argv[1])) if len(argv) > 1 and argv[1].isdigit() else None
        if not t:
            print('нет такого обращения', file=sys.stderr)
            return 2
        if cmd == 'show':
            print(json.dumps(as_json(t), ensure_ascii=False, indent=1))
            return 0
        text = sys.stdin.read().strip()
        if not text:
            print('пустой текст в stdin', file=sys.stderr)
            return 2
        if cmd == 'reply':
            status = argv[2] if len(argv) > 2 else 'answered'
            if status not in FINAL:
                print(f'статус только {FINAL}', file=sys.stderr)
                return 2
            ok = support.reply(t, text)
            t.status = status
            db.session.commit()
            print('отправлено' if ok else 'НЕ доставлено (бот заблокирован?), статус всё равно поставлен')
            return 0
        if cmd == 'ask':
            t.agent_note = text[:3000]
            t.status = 'waiting_admin'
            db.session.commit()
            print('админ спрошен' if support.ask_admin(t) else 'НЕ доставлено админу')
            return 0
        if cmd == 'note':
            t.agent_note = text[:3000]
            db.session.commit()
            print('записано')
            return 0
    print(__doc__)
    return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
