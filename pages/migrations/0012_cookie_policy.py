# The Cookie policy page (/cookie-policy/), seeded as an UNPUBLISHED draft
# that lists the cookies the site actually sets (see
# templates/includes/cookie_consent.html). Senior staff review and publish it
# at /manage/pages/. An existing page is never overwritten.
from django.conf import settings
from django.db import migrations, models


def _body():
    name = settings.JOURNAL_NAME
    email = settings.JOURNAL_CONTACT_EMAIL
    return f'''
<p>Cookies are small text files a website stores in your browser. This page lists the ones {name} uses, what each is for
and how long it lasts. Questions: <a href="mailto:{email}">{email}</a>.</p>

<h2>Your choice</h2>
<p>On your first visit we ask what you allow. <strong>Essential</strong> cookies are always on, because the site doesn't
work without them. <strong>Analytics</strong> cookies are only set if you accept them. You can change your choice at any
time with "Cookie settings" at the bottom of every page. Turning analytics off deletes those cookies straight away. We ask
again after 6 months.</p>

<h2>Essential cookies (always on)</h2>
<ul>
<li><strong>sessionid</strong>: keeps you signed in, and counts the free subscriber articles you have read this month.
Lasts 2 weeks.</li>
<li><strong>csrftoken</strong>: protects forms against forgery from other websites. Lasts 1 year.</li>
<li><strong>django_language</strong>: remembers whether you chose Nepali or English. Ends when you close the browser.</li>
<li><strong>cookie_consent</strong>: remembers your cookie choice, so we don't ask on every page. Lasts 6 months.</li>
</ul>

<h2>Analytics cookies (only if you accept them)</h2>
<ul>
<li><strong>_ga</strong> and <strong>_ga_&lt;id&gt;</strong>: Google Analytics, to count visits and see which pages are
read, so we know what readers find useful. They last up to 2 years. Google's privacy policy applies to them.</li>
</ul>
<p>We don't use cookies for advertising, and we don't sell or share what they record. Ads on the site aren't chosen
based on you (subscribers on ad-free plans see none); we only count how often each ad is shown and clicked.</p>

<h2>Other companies' cookies inside our pages</h2>
<ul>
<li><strong>YouTube</strong>: videos use YouTube's privacy-enhanced mode, which sets no cookies until you press play.</li>
<li><strong>Google Forms</strong>: surveys in some stories load from Google only when you choose to open them; Google
may then set its own cookies inside the survey.</li>
</ul>
<p>These are set by those companies under their own policies. Our cookie settings don't cover them; you can block them
in your browser.</p>

<h2>Other things stored in your browser</h2>
<p>If you change the text size on an article, your browser remembers it (in its local storage, not a cookie). Nothing
about it is sent to us.</p>

<h2>Blocking cookies</h2>
<p>You can block or delete cookies in your browser's settings. If you block essential cookies, you won't be able to
sign in, and forms may not work.</p>
'''


# The banner's buttons were renamed ("Accept all cookies", "Manage preferences").
PRIVACY_CHANGES = [
    ('Google Analytics doesn\'t load until you choose "Accept analytics".',
     'Google Analytics doesn\'t load until you accept analytics cookies ("Accept all cookies", or the Analytics switch '
     'under "Manage preferences").'),
    ('Choosing "Only essential" deletes the analytics cookies straight away.',
     'Turning analytics off deletes the analytics cookies straight away.'),
]


def seed(apps, schema_editor):
    SitePage = apps.get_model('pages', 'SitePage')
    privacy = SitePage.objects.filter(slug='privacy', is_published=False, updated_by__isnull=True).first()
    if privacy:  # the untouched draft only, like the earlier privacy migrations
        body = privacy.body_en
        for old, new in PRIVACY_CHANGES:
            body = body.replace(old, new)
        if body != privacy.body_en:
            privacy.body = privacy.body_en = body
            privacy.save(update_fields=['body', 'body_en'])
    if not SitePage.objects.filter(slug='cookie-policy').exists():
        body = _body().strip()
        SitePage.objects.create(slug='cookie-policy', title='Cookie policy', title_en='Cookie policy',
                                body=body, body_en=body, is_published=False)


class Migration(migrations.Migration):

    dependencies = [
        ('pages', '0011_google_forms_in_privacy'),
    ]

    operations = [
        migrations.AlterField(
            model_name='sitepage',
            name='slug',
            field=models.SlugField(choices=[('terms', 'Terms of use'), ('privacy', 'Privacy policy'), ('refund-policy', 'Refund policy'), ('faq', 'Frequently asked questions'), ('cookie-policy', 'Cookie policy')], unique=True),
        ),
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
