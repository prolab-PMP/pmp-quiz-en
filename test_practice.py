"""Regression tests for guest/member practice, using a local in-memory DB."""
from datetime import datetime, timedelta
import os
import unittest
from unittest.mock import patch

os.environ.update(DATABASE_URL='sqlite:///:memory:', SECRET_KEY='test-only',
                  ADMIN_EMAILS='', PMP_PAYMENT_WEBAPP='', PMP_PAYMENT_TOKEN='')
with patch('threading.Thread.start'):
    import app as site
from models import db, User, Question, QuizSession, QuizAnswer, UserAnswerStat


class PracticeTests(unittest.TestCase):
    def setUp(self):
        site.app.config.update(TESTING=True)
        self.enterContext(patch.object(site, '_DB_INITIALIZED', True))
        self.enterContext(site.app.app_context())
        self.assertEqual(str(db.engine.url), 'sqlite:///:memory:')
        db.create_all()
        self.addCleanup(db.drop_all)
        self.client = site.app.test_client()
        self.user = User(email='learner@example.invalid')
        db.session.add(self.user)
        for no, answer in enumerate(('B', 'A,C', 'D'), 1):
            db.session.add(Question(no=no, question=f'Example {no}', opt_a='One', opt_b='Two',
                                    opt_c='Three', opt_d='Four', answer=answer))
        db.session.commit()

    def test_practice(self):
        with self.client.session_transaction() as session:
            session['_user_id'] = str(self.user.id)
        with patch.object(site.random, 'shuffle', lambda items: items.sort(key=lambda q: q.no)):
            first = self.client.post('/quiz/begin', data={'count': '3'}, follow_redirects=True)
        self.assertEqual(first.text.count('class="choice-input" type="radio"'), 4)
        self.assertIn('Resume', self.client.get('/dashboard').text)

        def save(number, **data):
            return self.client.post('/quiz/save_answer', follow_redirects=True,
                                    data=dict(question_no=str(number), mcq='1', **data)).text

        multi = save(1, selected='B', goto_num='2')
        self.assertEqual(multi.count('class="choice-input" type="checkbox"'), 4)
        self.assertIn('value="B" checked', save(2, selected=['A', 'C'], action='prev'))
        final = save(1, goto_num='3')
        self.assertEqual(final.count('value="grade"'), 1)
        self.assertIn('66.7%', save(3, selected='D', action='grade'))
        self.assertIn('66.7%', self.client.get('/quiz/grade').text)
        self.assertEqual(QuizAnswer.query.count(), 3)
        self.assertNotIn('Resume', self.client.get('/dashboard').text)
        self.client.post('/quiz/begin', data={'count': '3'})
        self.assertIn('66.7%', self.client.get('/quiz/grade').text)
        self.assertEqual(QuizAnswer.query.count(), 3)
        self.assertIn('Resume', self.client.get('/dashboard').text)
        self.assertEqual(site._growth_stats()['practice']['answered_total'], 2)

    def assert_progress_page(self, page):
        self.assertNotIn('class="wx-card blog', page)
        self.assertNotIn('class="tab-content"', page)
        self.assertNotIn('switchStatusTab', page)
        for key in ('trend', 'pmbok8', 'pmbok7'):
            self.assertIn(f'href="#tab-{key}"', page)
            self.assertIn(f'id="tab-{key}"', page)
        dock = page.partition('class="pmp-dock"')[2].partition('</nav>')[0]
        self.assertRegex(dock, r'<a href="/progress"[^>]*aria-current="page"')
        for key in ('practice', 'review'):
            self.assertIn(f'href="/#{key}"', dock)

    def test_guest_progress_is_separate_from_the_blog(self):
        home = self.client.get('/').text
        self.assertIn('class="wx-card blog', home)
        dock = home.partition('class="pmp-dock"')[2].partition('</nav>')[0]
        self.assertIn('href="/progress"', dock)
        self.assertEqual(self.client.get('/status').status_code, 302)
        page = self.client.get('/progress').text
        self.assertIn('Sample progress', page)
        self.assertIn('73.4%', page)
        self.assertNotIn('id="tab-history"', page)
        self.assertNotIn('action="/quiz/begin"', page)
        self.assertNotIn(self.user.email, page)
        self.assert_progress_page(page)

    def test_paid_progress_shows_personal_results(self):
        self.user.is_premium = True
        self.user.set_validity()
        db.session.add(UserAnswerStat(user_id=self.user.id, question_no=1,
                                      total_attempts=8, correct_attempts=7))
        db.session.commit()
        with self.client.session_transaction() as session:
            session['_user_id'] = str(self.user.id)
        for path in ('/progress', '/status'):
            page = self.client.get(path, follow_redirects=True).text
            self.assertIn('87.5%', page)
            self.assertIn('id="tab-history"', page)
            self.assert_progress_page(page)

    def test_guest(self):
        self.client.post('/free/start', data={'count': '2'})
        self.client.post('/free/answer', data={'question_no': '1', 'selected': 'B'})
        self.assertIn('Resume', self.client.get('/free').text)
        result = self.client.post('/free/answer', data={'question_no': '2'}, follow_redirects=True)
        self.assertIn('50.0%', result.text)
        self.assertIn('Unanswered', result.text)
        self.assertEqual(QuizSession.query.count(), 0)

    def test_start_and_submission_windows(self):
        admin = User(email='admin@example.invalid', is_admin=True)
        db.session.add(admin)
        db.session.flush()
        now = datetime.utcnow()
        for user, days, answers in ((admin, 1, ['A']), (self.user, 0, []),
                                    (self.user, 2, ['', '{}']), (self.user, 10, ['B', 'A,C'])):
            at = now - timedelta(days=days)
            quiz = QuizSession(user_id=user.id, started_at=at, is_completed=bool(answers),
                               completed_at=at if answers else None)
            db.session.add(quiz)
            db.session.flush()
            for no, answer in enumerate(answers, 1):
                db.session.add(QuizAnswer(session_id=quiz.id, question_no=no, user_answer=answer))
        db.session.commit()
        stats = site._practice_stats(now)
        self.assertEqual(stats['starters_7d'], 1)
        self.assertEqual(stats['solvers_7d'], 0)
        self.assertEqual(stats['solvers_30d'], 1)
        self.assertEqual(stats['submitted_30d'], 1)
        self.assertEqual(stats['starts_total'], 3)
        self.assertEqual(stats['answered_total'], 2)
