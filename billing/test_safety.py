"""Money and access rules that broke quietly (December 2026 audit)."""
import threading

from django.core.cache import cache
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from articles.models import Article
from training.models import TrainingCourse
from users.models import User

from .access import article_is_accessible
from .models import ArticlePurchase, Payment, PromoCode, PromoRedemption, SubscriptionPlan, UserSubscription
from .services import start_subscription


def make_user(email, **extra):
    return User.objects.create_user(email=email, password='pw', first_name='S', last_name='T', **extra)


def make_plan(**extra):
    return SubscriptionPlan.objects.create(
        name='Monthly', plan_type=SubscriptionPlan.PlanType.INDIVIDUAL_MONTHLY, price=499, duration_days=30, **extra)


def special(**extra):
    return Article.objects.create(title='Special report', status=Article.Status.PUBLISHED, html_content='<p>x</p>',
                                  access_type=Article.AccessType.PAY_PER_ARTICLE, price=50, **extra)


def payment(**extra):
    return Payment.objects.create(subtotal=50, vat_amount=6, amount=56, description='d',
                                  gateway=Payment.Gateway.FONEPAY, expires_at=timezone.now(), **extra)


@override_settings(PAYMENT_GATEWAY='stub')
class AccessAndRecordTests(TestCase):
    def setUp(self):
        self.reader = make_user('reader@example.com')
        self.client.force_login(self.reader)

    def test_a_bought_article_stays_readable_when_archived(self):
        article = special()
        ArticlePurchase.objects.create(user=self.reader, article=article, amount=50)
        article.status = Article.Status.ARCHIVED
        article.save()
        self.assertTrue(article_is_accessible(self.reader, article))
        self.assertFalse(article_is_accessible(make_user('other@example.com'), article))

    def test_a_plan_without_unlimited_articles_can_buy_one(self):
        article = special()
        start_subscription(self.reader, make_plan(grants_unlimited_articles=False))
        url = reverse('billing:purchase_checkout', args=[article.slug])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.post(url)
        self.assertTrue(article_is_accessible(self.reader, article))

    def test_thirty_days_means_thirty_days(self):
        subscription = start_subscription(self.reader, make_plan())
        self.assertEqual((subscription.end_date - subscription.start_date).days + 1, 30)  # both ends count

    def test_admin_cannot_delete_a_user_with_receipts(self):
        paid = payment(user=self.reader, kind=Payment.Kind.SUBSCRIPTION, plan=make_plan(),
                       status=Payment.Status.SUCCESS, receipt_number='AHL-T-1', completed_at=timezone.now())
        self.client.force_login(User.objects.create_superuser(email='root@example.com', password='pw', first_name='R',
                                                              last_name='T'))
        self.client.post(reverse('admin:users_user_delete', args=[self.reader.pk]), {'post': 'yes'})
        self.assertTrue(Payment.objects.filter(pk=paid.pk, user=self.reader).exists())

    def test_deleting_something_with_payments_explains_instead_of_crashing(self):
        article = special()
        course = TrainingCourse.objects.create(title='Course', description='d', price=50, duration='1 week', instructor='I')
        payment(user=self.reader, kind=Payment.Kind.ARTICLE, article=article, status=Payment.Status.EXPIRED)
        payment(user=self.reader, kind=Payment.Kind.COURSE, course=course, status=Payment.Status.EXPIRED)
        self.client.force_login(make_user('admin@example.com', role=User.Role.ADMIN))
        for url in (reverse('articles:manage_article_delete', args=[article.slug]),
                    reverse('training:manage_course_delete', args=[course.pk])):
            self.assertContains(self.client.post(url, follow=True), 'has payments on record')
        self.assertTrue(Article.objects.filter(pk=article.pk).exists())
        self.assertTrue(TrainingCourse.objects.filter(pk=course.pk).exists())


@override_settings(PAYMENT_GATEWAY='stub')
class PromoRaceTests(TransactionTestCase):
    """Real threads and real commits: a limit that is only checked, not locked, passes every other test."""

    def at_once(self, url, clients):
        gate = threading.Barrier(len(clients))

        def click(client):
            try:
                gate.wait()
                client.post(url)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=click, args=(client,)) for client in clients]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def clients(self, user, code=''):
        clients = []
        for _ in range(5):
            client = Client()
            client.force_login(user)
            session = client.session
            session['promo_code'] = code
            session.save()
            clients.append(client)
        return clients

    def setUp(self):
        cache.clear()
        self.reader, self.plan = make_user('race@example.com'), make_plan()

    def test_a_one_use_free_code_grants_once(self):
        PromoCode.objects.create(code='FREE100', percent_off=100, per_user_limit=1, max_redemptions=1)
        self.at_once(reverse('billing:subscribe_checkout', args=[self.plan.pk]), self.clients(self.reader, 'FREE100'))
        self.assertEqual(UserSubscription.objects.count(), 1)
        self.assertEqual(PromoRedemption.objects.count(), 1)

    def test_a_trial_starts_once(self):
        PromoCode.objects.create(code='TRY7', trial_days=7, trial_plan=self.plan, per_user_limit=1)
        self.at_once(reverse('billing:start_trial', args=['TRY7']), self.clients(self.reader))
        self.assertEqual(UserSubscription.objects.count(), 1)
