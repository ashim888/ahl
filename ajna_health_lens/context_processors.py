from django.conf import settings
from django.db import models
from django.db.models import F
from django.templatetags.static import static
from django.urls import reverse


def _legal_pages() -> dict:
    from pages.models import SitePage, published_pages

    pages = published_pages()
    by_slug = {page.slug: page for page in pages}
    return {
        'legal_pages': [page for page in pages if page.slug != SitePage.Slug.FAQ],
        'faq_page': by_slug.get(SitePage.Slug.FAQ),
        'terms_page': by_slug.get(SitePage.Slug.TERMS),
        'refund_page': by_slug.get(SitePage.Slug.REFUNDS),
        'privacy_page': by_slug.get(SitePage.Slug.PRIVACY),
        'cookie_page': by_slug.get(SitePage.Slug.COOKIES),
    }


def _wants_subscribe_bar(request) -> bool:
    """The sticky "Subscribe" bar on phones: for readers without a
    subscription (or organization access); never for staff."""
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return True
    if user.is_editorial_staff:
        return False
    from billing.access import user_has_active_subscription

    return not user_has_active_subscription(user)


def _newsletter_subscribed(request) -> bool:
    """A signed-in reader whose newsletter subscription is confirmed — the
    footer sign-up form is replaced by a short note for them."""
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return False
    from newsletter.models import Subscriber

    return Subscriber.objects.filter(user=user, status=Subscriber.Status.CONFIRMED).exists()


def journal_settings(request):
    from issues.models import Issue  # local import: avoids a project->app import at module load time

    from articles.breaking import current_breaking
    from articles.seo import sitewide_structured_data
    from sections.models import Section

    default_og_image_url = request.build_absolute_uri(static('images/og-default.png'))

    from django.utils.translation import get_language

    nepali = (get_language() or '').startswith('ne')
    return {
        # The name in the reader's language; JOURNAL_NAME_EN wherever the
        # registered English name must appear (copyright line, receipts).
        'JOURNAL_NAME': settings.JOURNAL_NAME_NE if nepali and settings.JOURNAL_NAME_NE else settings.JOURNAL_NAME,
        'JOURNAL_NAME_EN': settings.JOURNAL_NAME,
        'JOURNAL_TAGLINE': settings.JOURNAL_TAGLINE,
        'JOURNAL_ISSN': settings.JOURNAL_ISSN,
        'JOURNAL_PUBLISHER': settings.JOURNAL_PUBLISHER,
        'JOURNAL_CONTACT_EMAIL': settings.JOURNAL_CONTACT_EMAIL,
        # Published Terms/Privacy/Refund pages, for the footer and checkout.
        **_legal_pages(),
        # Called by the template only where the phone subscribe bar can show.
        'show_subscribe_bar': lambda: _wants_subscribe_bar(request),
        # The newsletter form in the footer (the site's only sign-up form):
        # only queried when the footer asks.
        'newsletter_subscribed': lambda: _newsletter_subscribed(request),
        # Cookie consent (templates/includes/cookie_consent.html): analytics
        # only render once the reader has accepted them.
        'GOOGLE_ANALYTICS_ID': settings.GOOGLE_ANALYTICS_ID,
        # Who runs the site, in the footer (consumer-protection basics).
        'BUSINESS_LEGAL_NAME': settings.BUSINESS_LEGAL_NAME,
        'BUSINESS_PAN': settings.BUSINESS_PAN,
        'BUSINESS_ADDRESS': settings.BUSINESS_ADDRESS,
        'PRESS_REGISTRATION_NUMBER': settings.PRESS_REGISTRATION_NUMBER,
        'analytics_consent': request.COOKIES.get(settings.COOKIE_CONSENT_COOKIE, '').endswith(':analytics'),
        'cookie_choice_made': bool(request.COOKIES.get(settings.COOKIE_CONSENT_COOKIE)),
        # -created_at, not -publication_date — an issue's publication_date
        # is optional (unlike Article.publication_date, nothing stamps it
        # automatically), so it's not a reliable "latest" ordering on its own.
        'latest_issue': Issue.objects.filter(is_published=True).order_by(
            F('publication_date').desc(nulls_last=True), '-created_at',
        ).first(),
        # Fallback og:image/twitter:image for pages that don't set their own
        # meta_image_url (see templates/base.html) — Open Graph requires an
        # absolute URL, not a relative /static/ path.
        'default_og_image_url': default_og_image_url,
        # True once checkout goes through a real gateway (settings.PAYMENT_GATEWAY) —
        # hides the "test mode" notes on checkout pages.
        'PAYMENTS_LIVE': settings.PAYMENT_GATEWAY == 'fonepay',
        # Site-wide breaking-news banner (templates/base.html) — see articles/breaking.py.
        'breaking_news': current_breaking(),
        # Fallback canonical URL for any page that doesn't set its own
        # canonical_url — request.path only, deliberately dropping the
        # querystring. Without this, base.html's old fallback
        # (request.build_absolute_uri with no args) self-canonicalized every
        # filtered/paginated/searched URL variant (?page=2, ?type=x, ?q=y)
        # as its own indexable page, splitting ranking signal across
        # near-duplicate URLs instead of consolidating it on the clean one.
        'default_canonical_url': request.build_absolute_uri(request.path),
        # NewsMediaOrganization + WebSite/SearchAction JSON-LD, sitewide (see
        # templates/base.html) — was only emitted per-article (NewsArticle);
        # nothing told Google this site *is* a publication with a search box.
        'sitewide_structured_data_json': sitewide_structured_data(
            journal_name=settings.JOURNAL_NAME, logo_url=default_og_image_url,
            site_url=request.build_absolute_uri('/'), search_url=request.build_absolute_uri(reverse('articles:search')),
        ),
        # Primary public nav — top-level sections (Journal, Policy & Economy,
        # etc., plus Training/Issues as link-override entries) with their
        # children prefetched, so templates/base.html's nav loop never
        # issues a query per section. Unused on /manage/ pages (they extend
        # admin_dashboard/base.html instead) but this context processor
        # already runs unconditionally on every request (see `latest_issue`
        # above) — same existing tradeoff, not a new one.
        'nav_sections': Section.objects.filter(parent__isnull=True, is_active=True).order_by('order', 'name').prefetch_related(
            models.Prefetch('children', queryset=Section.objects.filter(is_active=True).order_by('order', 'name')),
        ),
    }
