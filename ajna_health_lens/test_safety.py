"""Server plumbing that failed quietly (December 2026 audit)."""
import datetime
import gzip
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.utils import timezone

from admin_custom.retention import prune_analytics_events
from articles.models import Article
from billing.models import MeteredArticleRead
from users.models import User

from .health import HEARTBEAT_KEY, worker_heartbeat
from .visitor import client_ip


class BackupScriptTests(SimpleTestCase):
    """backup.sh, run for real with a stand-in mysqldump."""

    def test_backs_up_with_the_kind_of_env_file_django_accepts(self):
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, True)
        shutil.copy(settings.BASE_DIR / 'backup.sh', work)
        (work / '.env').write_text(
            'JOURNAL_NAME=Ajna Health Lens\nJOURNAL_NAME_NE=अज्ना हेल्थ लेन्स\nPODCAST_CATEGORY=Health & Fitness\n'
            'DB_NAME=news_db  # the live one\nDB_USER="news user"\nDB_PASSWORD=\'p$a s#s&1\'\n', encoding='utf-8')
        (work / 'media').mkdir()
        (work / 'media/photo.jpg').write_text('x')
        (work / 'bin').mkdir()
        fake = work / 'bin/mysqldump'
        fake.write_text('#!/bin/sh\necho "PASSWORD=$MYSQL_PWD"\nfor a in "$@"; do echo "$a"; done\n')
        fake.chmod(0o755)
        env = {'PATH': f'{work}/bin:{os.environ["PATH"]}'}
        result = subprocess.run(['bash', 'backup.sh'], cwd=work, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        dump = gzip.decompress(next((work / 'backups').glob('db-*.sql.gz')).read_bytes()).decode().splitlines()
        self.assertIn('PASSWORD=p$a s#s&1', dump)
        self.assertIn('--user=news user', dump)
        self.assertEqual(dump[-1], 'news_db')
        self.assertEqual(len(list((work / 'backups').glob('media-*.tar.gz'))), 1)


class VisitorAddressTests(SimpleTestCase):
    def test_the_proxy_header_counts_only_from_our_own_proxy(self):
        def ip(remote):
            return client_ip(RequestFactory().get('/', REMOTE_ADDR=remote, HTTP_X_REAL_IP='203.0.113.9'))

        self.assertEqual(ip('127.0.0.1'), '203.0.113.9')  # nginx on this machine
        self.assertEqual(ip('198.51.100.7'), '198.51.100.7')  # straight from a visitor: they typed the header


class CacheSizeTests(TestCase):
    def test_many_pictures_do_not_push_out_the_heartbeat(self):
        cache.clear()
        worker_heartbeat()
        for i in range(400):
            cache.set(f'srcset:photo-{i}.jpg', 'x', None)
        self.assertIsNotNone(cache.get(HEARTBEAT_KEY))


class RetentionTests(TestCase):
    def test_old_free_reads_are_deleted(self):
        article = Article.objects.create(title='A', status=Article.Status.PUBLISHED)
        old = MeteredArticleRead.objects.create(session_key='old', article=article, period='2025-01')
        MeteredArticleRead.objects.filter(pk=old.pk).update(read_at=timezone.now() - datetime.timedelta(days=500))
        MeteredArticleRead.objects.create(session_key='new', article=article, period='2026-12')
        prune_analytics_events()
        self.assertEqual(list(MeteredArticleRead.objects.values_list('session_key', flat=True)), ['new'])


class CommentApiTests(TestCase):
    def test_the_comment_api_has_the_forms_limit(self):
        from django_comments.forms import CommentSecurityForm

        cache.clear()
        article = Article.objects.create(title='A', status=Article.Status.PUBLISHED, html_content='<p>x</p>')
        self.client.force_login(User.objects.create_user(email='c@example.com', password='pw', first_name='C', last_name='C'))
        initial = CommentSecurityForm(article).initial
        codes = [self.client.post('/comments/api/comment/', {
            'content_type': 'articles.article', 'object_pk': str(article.pk), 'timestamp': initial['timestamp'],
            'security_hash': initial['security_hash'], 'honeypot': '', 'name': '', 'email': '', 'comment': f'Hi {i}',
            'followup': False, 'reply_to': 0}, content_type='application/json').status_code for i in range(12)]
        self.assertEqual(codes, [201] * 10 + [429] * 2)
