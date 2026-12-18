"""Record only settled payments, independently of the entitlement transaction."""
import hashlib
import json
import os
import re
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from models import db

KST = timezone(timedelta(hours=9))


class PaymentNotice(db.Model):
    __tablename__ = 'payment_notices'
    notice_id = db.Column(db.String(32), primary_key=True)
    provider = db.Column(db.String(24), nullable=False)
    buyer = db.Column(db.String(255), nullable=False)
    amount = db.Column(db.String(32), nullable=False)
    months = db.Column(db.Integer, nullable=False)
    paid_at = db.Column(db.DateTime, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    sent_at = db.Column(db.DateTime, nullable=True)
    next_attempt = db.Column(db.DateTime, nullable=False, index=True)
    attempts = db.Column(db.Integer, default=0, nullable=False)

    def fields(self):
        def kst(dt):
            return dt.replace(tzinfo=timezone.utc).astimezone(KST).strftime('%Y-%m-%d %H:%M:%S')
        return dict(id=self.notice_id, provider=self.provider, email=self.buyer,
                    amount=self.amount, months=self.months, paid_kst=kst(self.paid_at),
                    expires_kst=kst(self.expires_at))


def _utc(value):
    if value:
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if parsed.tzinfo:
                return parsed.astimezone(timezone.utc).replace(tzinfo=None)
        except (TypeError, ValueError, AttributeError):
            pass
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _save(provider, transaction, user, amount, months, timestamp):
    email = user.email.strip()
    if (not transaction or not re.fullmatch(r'[^@\s\x00-\x1f]+@[^@\s\x00-\x1f]+', email)
            or not user.validity_end or months not in (3, 6, 12)):
        raise ValueError('invalid payment fields')
    key = hashlib.sha256(f'{provider}/{transaction}'.encode()).hexdigest()[:32]
    notice = PaymentNotice(notice_id=key, provider=provider, buyer=email,
                           amount=amount, months=months, paid_at=_utc(timestamp),
                           expires_at=user.validity_end, next_attempt=_utc(None))
    fields = notice.fields()
    db.session.add(notice)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if db.session.get(PaymentNotice, key) is not None:
            return
        raise
    on_queued(fields)


def _guard(action):
    try:
        action()
    except Exception as error:
        db.session.rollback()
        print('PMP_EN_NOTICE_ERROR', type(error).__name__, flush=True)


def paypal_notice(user, order_id, capture, months, mode):
    if mode != 'live' or capture.get('status') != 'COMPLETED':
        return
    def record():
        money = capture['amount']
        amount = f"{money['value']} {money['currency_code']}"
        _save('PayPal', capture.get('id') or order_id, user, amount, months, capture.get('create_time'))
    _guard(record)


def lemon_notice(user, event, payload, months):
    # Subscription creation alone is not evidence of a payment.
    if event not in ('order_created', 'subscription_payment_success'):
        return
    def record():
        item = payload['data']
        data = item['attributes']
        if (payload.get('meta', {}).get('test_mode') or data.get('test_mode') or
                data.get('status') != 'paid' or data.get('refunded') or not data.get('total')):
            return
        if event == 'subscription_payment_success' and data.get('billing_reason') == 'initial':
            return  # The original order covers this initial payment.
        if not item.get('id') or not re.fullmatch('[A-Z]{3}', data['currency']):
            raise ValueError('invalid transaction')
        total = Decimal(data['total'])
        if total <= 0:
            return
        amount = f"{total / 100:.2f} {data['currency']}"
        _save('Lemon Squeezy', f"{event}/{item['id']}", user, amount, months, data.get('created_at'))
    _guard(record)


_wake = threading.Event()


def _webapp():
    url = os.environ.get('PMP_PAYMENT_WEBAPP', '')
    secret = os.environ.get('PMP_PAYMENT_TOKEN', '')
    if not re.fullmatch(r'https://script\.google\.com/macros/s/[\w-]{20,}/exec', url):
        return None
    if not re.fullmatch(r'[a-f0-9]{64}', secret):
        return None
    return url, secret


def on_queued(fields):
    print('PMP_EN_NOTICE_QUEUED', fields['id'], flush=True)
    _wake.set()


def _deliver(fields):
    url, token = _webapp()
    body = json.dumps(dict(fields, token=token), ensure_ascii=True).encode()
    request = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'})
    # Apps Script ContentService redirects only the result to googleusercontent.
    with urllib.request.urlopen(request, timeout=20) as response:
        result = json.loads(response.read(4096))
        if result.get('ok') is not True or result.get('id') != fields['id']:
            raise ValueError('Missing delivery acknowledgement')


def _drain_one():
    """Take a short lease in SQL so multiple gunicorn workers can safely drain."""
    now = _utc(None)
    rows = PaymentNotice.query.filter(PaymentNotice.sent_at.is_(None), PaymentNotice.next_attempt <= now)
    row = rows.order_by(PaymentNotice.next_attempt).with_for_update(skip_locked=True).first()
    if row is None:
        db.session.rollback()
        return False
    fields = row.fields()
    row.attempts += 1
    row.next_attempt = now + timedelta(seconds=min(3600, 60 * 2 ** min(row.attempts - 1, 6)))
    db.session.commit()
    # Hold no database locks/connections across the HTTP request.
    try:
        _deliver(fields)
    except Exception as err:
        print('PMP_EN_NOTICE_RETRY', fields['id'], type(err).__name__, flush=True)
        return True
    row.sent_at = _utc(None)
    row.buyer = ''  # No permanent copy of the buyer's address is needed.
    db.session.commit()
    print('PMP_EN_NOTICE_SENT', fields['id'], flush=True)
    return True


def start_dispatcher(app):
    if not _webapp():
        print('PMP_EN_NOTICE_QUEUE_ONLY', flush=True)
        return
    print('PMP_EN_NOTICE_DISPATCH_READY', flush=True)

    def loop():
        while True:
            _wake.wait(30)
            _wake.clear()
            try:
                with app.app_context():
                    for _ in range(10):
                        if not _drain_one():
                            break
            except Exception as error:
                print('PMP_EN_NOTICE_DISPATCH_ERROR', type(error).__name__, flush=True)

    threading.Thread(target=loop, name='payment-notices', daemon=True).start()
