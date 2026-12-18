"""Local checks use an isolated database and no payment or email providers."""
import os
import unittest
from datetime import timedelta
from unittest.mock import patch
from contextlib import redirect_stdout
import io
import json

os.environ.update(PMP_PAYMENT_WEBAPP='', PMP_PAYMENT_TOKEN='', DATABASE_URL='sqlite:///:memory:', ADMIN_EMAILS='',
                  PAYPAL_MODE='live', PAYPAL_CLIENT_ID='local', PAYPAL_CLIENT_SECRET='local',
                  SECRET_KEY='test-only', LEMONSQUEEZY_WEBHOOK_SECRET='test-only')
import app as site
from models import db, User


def confirmed(order='X110', status='COMPLETED', amount='19.00', currency='USD',
              plan='3mo', capture_status='COMPLETED'):
    return {'id': order, 'status': status, 'purchase_units': [{
        'reference_id': plan,
        'payments': {'captures': [{'id': 'CAP' + order, 'status': capture_status,
            'amount': {'currency_code': currency, 'value': amount},
            'create_time': '2026-12-17T00:42:06Z'}]}}]}


class PaymentTests(unittest.TestCase):
    def setUp(self):
        self.ctx = site.app.app_context()
        self.ctx.push()
        self.addCleanup(self.ctx.pop)
        site.app.config.update(TESTING=True)
        site._DB_INITIALIZED = True
        db.create_all()
        self.addCleanup(db.drop_all)
        self.client = site.app.test_client()
        self.buyer = User(email='buyer+en@example.org', is_premium=True)
        self.buyer.set_trial()
        self.before = self.buyer.validity_end
        db.session.add(self.buyer)
        db.session.commit()
        with self.client.session_transaction() as ses:
            ses['_user_id'] = str(self.buyer.id)
            ses['_fresh'] = True

    def capture(self, result, plan='3mo'):
        with patch.object(site, '_paypal_request', return_value=result):
            return self.client.post('/api/paypal/capture-order/' + result['id'], json={'plan': plan})

    def test_bad_capture_does_not_extend(self):
        for change in [dict(status='DECLINED'),dict(amount='0.01'),dict(currency='EUR'),dict(plan='6mo')]:
            with self.subTest(change=change), redirect_stdout(io.StringIO()):
                response = self.capture(confirmed(**change))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.buyer.validity_end, self.before)
                from payment_notices import PaymentNotice
                self.assertEqual(PaymentNotice.query.count(), 0)

    def test_premium_extension(self):
        for months, price in [(3, '19.00'),(6, '29.00'),(12, '49.00')]:
            plan = str(months) + 'mo'
            before = self.buyer.validity_end
            with self.subTest(plan=plan), redirect_stdout(io.StringIO()):
                response = self.capture(confirmed(order=plan, plan=plan, amount=price), plan)
                self.assertEqual(response.get_json()['status'], 'COMPLETED')
                self.assertEqual(self.buyer.validity_end, before + timedelta(days=30 * months))

    def test_referral_expiration(self):
        ref = User(email='referrer@example.org', is_premium=True)
        ref.set_validity(6)
        self.buyer.referrer_email = ref.email
        db.session.add(ref)
        db.session.commit()
        with redirect_stdout(io.StringIO()):
            response = self.capture(confirmed())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.buyer.validity_end, self.before + timedelta(days=120))

    def test_snapshot_keeps_final_expiry_and_real_payment_time(self):
        from payment_notices import PaymentNotice
        with redirect_stdout(io.StringIO()):
            self.test_referral_expiration()
        values = PaymentNotice.query.one().fields()
        self.assertEqual(values['provider'], 'PayPal')
        self.assertEqual(values['email'], 'buyer+en@example.org')
        self.assertEqual(values['amount'], '19.00 USD')
        self.assertEqual(values['months'], 3)
        self.assertEqual(values['paid_kst'], '2026-12-17 09:42:06')
        end = self.before + timedelta(days=120, hours=9)
        self.assertEqual(values['expires_kst'], end.strftime('%Y-%m-%d %H:%M:%S'))

    def test_pending_and_sandbox_are_silent(self):
        from payment_notices import PaymentNotice
        with redirect_stdout(io.StringIO()):
            self.capture(confirmed(capture_status='PENDING'))
            with patch.dict(os.environ, PAYPAL_MODE='sandbox'):
                self.capture(confirmed(order='SANDBOX'))
        self.assertEqual(PaymentNotice.query.count(), 0)

    def test_duplicate_notification(self):
        import payment_notices as mail
        with patch.object(mail, 'on_queued') as send:
            with redirect_stdout(io.StringIO()):
                self.capture(confirmed())
            first = confirmed()['purchase_units'][0]['payments']['captures'][0]
            mail.paypal_notice(self.buyer, 'X110', first, 3, 'live')
            self.assertEqual(mail.PaymentNotice.query.count(), 1)
            send.assert_called_once()

    def test_mail_failure_cannot_undo_payment(self):
        import payment_notices as mail
        with patch.object(mail, 'on_queued', side_effect=TimeoutError), redirect_stdout(io.StringIO()):
            response = self.capture(confirmed())
        self.assertEqual(response.get_json()['status'], 'COMPLETED')
        self.assertEqual(self.buyer.validity_end, self.before + timedelta(days=90))
        self.assertIsNone(mail.PaymentNotice.query.one().sent_at)

    def test_signed_card_order(self):
        import hmac
        import payment_notices as mail
        payload = {'meta': {'event_name': 'order_created', 'test_mode': False},
                   'data': {'id': '5678', 'attributes': {
                        'first_order_item': {'variant_id': 123}, 'status': 'paid', 'total': 2900,
                        'currency': 'USD', 'user_email': self.buyer.email,
                        'created_at': '2026-01-01T21:11:11Z'}}}
        body = json.dumps(payload).encode()
        sig = hmac.digest(b'test-only', body, 'sha256').hex()
        with redirect_stdout(io.StringIO()), patch.dict(os.environ, LEMONSQUEEZY_VARIANT_6MO='123'):
            for signature, status in [('invalid', 401), (sig, 200)]:
                response = self.client.post('/webhook/lemonsqueezy', data=body, headers={'X-Signature': signature}, content_type='application/json')
                self.assertEqual(response.status_code, status)
        fields = mail.PaymentNotice.query.one().fields()
        self.assertEqual(fields['months'], 6)
        self.assertEqual(fields['amount'], '29.00 USD')
        self.assertEqual(fields['paid_kst'], '2026-01-02 06:11:11')

    def test_nonpayments(self):
        import payment_notices as mail
        with patch.object(mail, 'on_queued') as send:
            for change in [{'status':'pending'},{'test_mode':True},{'total':0},{'refunded':True}]:
                data = {'total':1900,'currency':'USD','status':'paid', **change}
                mail.lemon_notice(self.buyer,'order_created',{'data':{'id':'1','attributes':data}},3)
            mail.lemon_notice(self.buyer,'subscription_created',{}, 3)
            mail.lemon_notice(self.buyer,'order_refunded',{}, 3)
            send.assert_not_called()
        self.assertEqual(mail.PaymentNotice.query.count(), 0)

    def test_queue_retry_ack_and_remove_extra_email(self):
        import payment_notices as mail
        with redirect_stdout(io.StringIO()):
            self.capture(confirmed())
            with patch.object(mail, '_deliver', side_effect=TimeoutError) as post:
                self.assertTrue(mail._drain_one())
                self.assertFalse(mail._drain_one())
                post.assert_called_once()
            row = mail.PaymentNotice.query.one()
            self.assertIsNone(row.sent_at)
            self.assertEqual(row.buyer, self.buyer.email)
            row.next_attempt = self.before - timedelta(days=10)
            db.session.commit()
            with patch.object(mail, '_deliver') as retry:
                self.assertTrue(mail._drain_one())
                self.assertFalse(mail._drain_one())
                retry.assert_called_once()
            self.assertEqual(row.buyer, '')
            self.assertIsNotNone(row.sent_at)

    def test_receipt_must_match(self):
        import payment_notices as mail
        with patch.object(mail, '_webapp', return_value=('https://example.org', 'test')), \
                patch.object(mail.urllib.request, 'urlopen') as send:
            response = send.return_value.__enter__.return_value
            for bad in [b'{"ok":false}', b'{"ok":true,"id":"wrong"}', b'<html>redirect</html>']:
                response.read.return_value = bad
                with self.assertRaises(ValueError):
                    mail._deliver({'id':'expected'})
            response.read.return_value = b'{"ok":true,"id":"expected"}'
            mail._deliver({'id':'expected'})

if __name__ == '__main__':
    unittest.main()
