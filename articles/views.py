import datetime
import hashlib
import json
import re

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import IntegrityError
from django.db.models import Case, Count, F, ProtectedError, Q, When, prefetch_related_objects
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse, reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DeleteView, DetailView, ListView, TemplateView, UpdateView
from django.utils.translation import gettext as _
from django_ratelimit.decorators import ratelimit

from ajna_health_lens.comments_views import pop_comment_flash
from ajna_health_lens.mail import send_templated_email
from ajna_health_lens.visitor import is_crawler
from billing.models import SubscriptionPlan
from billing.access import (
    FREE_SAMPLE_LIMIT_PER_MONTH, GIFTABLE_ACCESS_TYPES, METERED_ACCESS_TYPES, article_is_accessible,
    consume_free_sample, create_or_get_article_gift, free_sample_reads_used, get_existing_article_gift,
    get_valid_article_gift, gift_articles_remaining,
)
from editorial_board.models import EditorialBoardMember
from issues.models import Issue
from sections.models import SectionFollow
from training.models import TrainingCourse
from users.decorators import role_required
from users.models import User

from . import bylines as byline_utils
from .citations import linkify_citations, source_warnings
from .content_ads import build_content_blocks
from .content_templates import ARTICLE_TYPE_CONTENT_TEMPLATES
from .toc import MIN_HEADINGS_FOR_TOC, extract_toc, summary_repeated_in_body
from .forms import (
    ArticleCorrectionForm, ArticleForm, ArticleNoteForm, DraftArticleForm, LenientArticleForm,
    PublishArticleForm, ScheduleArticleForm, edit_token_for,
)
from .models import (
    HOME_SECTIONS_CACHE_KEY, RESEARCH_TYPES, Article, ArticleCorrection, ArticleNote, ArticleRevision, ArticleView, Author, Bookmark,
    Keyword, KeywordEvent, KeywordFollow,
)
from .revisions import compare, record_revision, restore_revision
from .share_card import share_card_url

# A keyword used on this many articles or fewer has nothing meaningful to
# "follow" yet — a keyword used exactly once is structurally guaranteed to
# never surface a second article. Only gates whether the Follow *button*
# shows (keyword_follow_toggle, ArticleListView below) — an existing follow
# on a keyword that later drops back to/below this count is left alone
# (see KeywordFollow's own docstring), so this constant is deliberately not
# consulted by ForYouView or send_topic_digests.
KEYWORD_FOLLOW_MIN_ARTICLES = 1
from .seo import breadcrumb_list_structured_data, news_article_structured_data, person_structured_data
from .similarity import similar_articles

OPINION_TYPES = [Article.ArticleType.EDITORIAL, Article.ArticleType.LETTER_TO_EDITOR]
# Fill the homepage's Latest News on their own: news and the newsroom's other
# everyday formats. (Opinion, research and video have rows of their own.)
LATEST_NEWS_TYPES = [Article.ArticleType.NEWS_COMMENTARY, Article.ArticleType.FACT_CHECK, Article.ArticleType.PODCAST,
                     Article.ArticleType.INFOGRAPHIC, Article.ArticleType.SURVEY]

# What an article page answers for: archived articles stay reachable (behind
# archive access), so their cite and save links have to work too.
READABLE_STATUSES = [Article.Status.PUBLISHED, Article.Status.ARCHIVED]

# Article CRUD (manage/ views below) is an editorial capability — ARCHITECTURE.md
# §6.3 grants "Access admin: Yes" to Editor/EiC/Admin only. Single source of
# truth is User.EDITORIAL_ROLES (see users/models.py) — not redefined here.
EDITORIAL_ROLES = User.EDITORIAL_ROLES


VIEW_DEDUP_WINDOW_MINUTES = 30


def _record_article_view(request, article) -> bool:
    """Powers the homepage's Trending section (HomeView._build_sections) —
    skips editorial staff (so QA/editing an article doesn't inflate its own
    numbers) and de-duplicates repeat views from the same session within a
    short window (a page refresh isn't a new "view"). Falls back to always
    recording if no session key is available, rather than risking
    conflating two different sessionless visitors under the same empty key.

    Returns whether a view was actually counted — ArticleDetailView uses it
    to count keyword impressions under exactly the same rules.
    """
    if request.user.is_authenticated and request.user.is_editorial_staff:
        return False
    if is_crawler(request):  # also spares a session row per crawled page
        return False
    if not request.session.session_key:
        request.session.save()
    session_key = request.session.session_key
    if not session_key:
        ArticleView.objects.create(article=article)
        return True
    cutoff = timezone.now() - datetime.timedelta(minutes=VIEW_DEDUP_WINDOW_MINUTES)
    recent_duplicate = ArticleView.objects.filter(
        article=article, session_key=session_key, viewed_at__gte=cutoff,
    ).exists()
    if recent_duplicate:
        return False
    ArticleView.objects.create(article=article, session_key=session_key)
    return True


def _record_keyword_impressions(request, article, keywords) -> None:
    """One KeywordEvent impression per keyword shown on a counted article
    view — the denominator of the Keyword Analytics page's click-through
    rate. Only called when _record_article_view counted the view, so staff
    and refreshes are excluded from impressions the same way they are from
    clicks (keyword_click below).
    """
    if not keywords:
        return
    session_key = request.session.session_key or ''
    KeywordEvent.objects.bulk_create([
        KeywordEvent(
            keyword=keyword, article=article, event_type=KeywordEvent.EventType.IMPRESSION,
            session_key=session_key,
        )
        for keyword in keywords
    ])


@require_POST
@ratelimit(key='ip', rate='60/m', method='POST', block=True)
def keyword_click(request, pk):
    """Records a keyword-pill click, sent by navigator.sendBeacon from
    article_detail.html as the reader follows the pill's normal link — a
    beacon rather than a tracked redirect so the pill's href stays the real
    /articles/?keyword=<slug> URL (crawlers keep following it as ordinary
    internal linking, and bots that don't run JS don't inflate clicks).
    Always 204: the browser ignores a beacon's response, and a skipped
    (staff/duplicate) click isn't an error.
    """
    keyword = get_object_or_404(Keyword, pk=pk)
    if request.user.is_authenticated and request.user.is_editorial_staff:
        return HttpResponse(status=204)

    article = None
    article_id = request.POST.get('article')
    if article_id and article_id.isdigit():
        article = Article.objects.filter(pk=int(article_id)).first()
    placement = request.POST.get('placement', '')
    if placement not in KeywordEvent.Placement.values:
        placement = ''

    if not request.session.session_key:
        request.session.save()
    session_key = request.session.session_key or ''
    if session_key:
        cutoff = timezone.now() - datetime.timedelta(minutes=VIEW_DEDUP_WINDOW_MINUTES)
        if KeywordEvent.objects.filter(
            keyword=keyword, article=article, session_key=session_key,
            event_type=KeywordEvent.EventType.CLICK, occurred_at__gte=cutoff,
        ).exists():
            return HttpResponse(status=204)

    KeywordEvent.objects.create(
        keyword=keyword, article=article, event_type=KeywordEvent.EventType.CLICK,
        placement=placement, session_key=session_key,
    )
    return HttpResponse(status=204)


RELATED_ARTICLES_LIMIT = 3


def related_articles_for(article, limit: int = RELATED_ARTICLES_LIMIT) -> list:
    """"Related reading" for an article page: the editor's hand-picked
    Article.related_articles when there are any (published ones only,
    newest first), otherwise the most text-similar published articles
    (articles/similarity.py — TF-IDF cosine similarity over title,
    keywords, abstract and body). Returns fewer than `limit`, or none,
    rather than padding with articles that aren't actually related.
    """
    curated = list(
        article.related_articles.filter(status=Article.Status.PUBLISHED)
        .exclude(pk=article.pk).order_by('-published_at', '-created_at')[:limit],
    )
    if curated:
        return curated
    return [related for related, _score in similar_articles(article, limit=limit)]


def _trending_articles(limit=5, exclude=()):
    """Published articles ranked by page views in the last 7 days (not an
    all-time count), so this reflects what's hot *now*, not what was hot
    once. Shared by HomeView's Trending section and ArticleDetailView's
    sidebar — see ArticleView in models.py for where these rows get
    recorded (and _record_article_view above for the dedup rules).
    """
    # Cached for a few minutes: it was recomputed on every article page, over the
    # whole view log (400 days of rows). Trending doesn't need to be to-the-second.
    key = f"trending:{limit}:{','.join(map(str, sorted(exclude)))}"
    articles = cache.get(key)
    if articles is None:
        articles = _rank_trending(limit, exclude)
        cache.set(key, articles, 300)
    return articles


def _rank_trending(limit, exclude):
    trending_cutoff = timezone.now() - datetime.timedelta(days=7)
    trending_counts = (
        ArticleView.objects.filter(viewed_at__gte=trending_cutoff, article__status=Article.Status.PUBLISHED)
        .exclude(article__in=exclude)
        .values('article').annotate(view_count=Count('id')).order_by('-view_count')[:limit]
    )
    view_counts_by_pk = {row['article']: row['view_count'] for row in trending_counts}
    articles = list(
        Article.objects.filter(pk__in=view_counts_by_pk).prefetch_related('articleauthor_set__author__user', 'keyword_tags'),
    )
    articles.sort(key=lambda article: -view_counts_by_pk[article.pk])
    for article in articles:
        article.week_view_count = view_counts_by_pk[article.pk]
    return articles


class HomeView(TemplateView):
    """Journal homepage: hero story, latest news, opinion, research
    highlights, special issues, and an editorial board preview.

    Hero, Opinion & Editorial, Research Highlights and Videos are
    editor-curated first (Article.homepage_section), then filled with the
    newest stories of their kind. Latest News is automatic: the newest news
    (and fact checks, podcasts, infographics, surveys: LATEST_NEWS_TYPES), plus any editor pick that didn't fit its own spot (a second Hero, a
    fourth Opinion…) — so nothing published vanishes from the homepage.
    Top stories: every pinned Hero rotates in a slider (up to HERO_SLIDES);
    with none pinned, the newest Hero; with no Hero at all, the newest story
    without a spot. No article appears in two sections.
    """

    HERO_SLIDES = 5
    LATEST_NEWS_COUNT = 6
    OPINION_COUNT = 3
    RESEARCH_COUNT = 2
    VIDEO_COUNT = 8

    template_name = 'home.html'

    # Short TTL — cheap insurance against a publish/unpublish looking stale
    # for more than a few minutes, while still saving the ~8 queries below
    # on every anonymous homepage hit. Bumped whenever the section-building
    # logic changes shape, so a deploy doesn't unpickle a stale-shaped dict.
    CACHE_KEY = HOME_SECTIONS_CACHE_KEY
    CACHE_TTL = 300

    def _build_sections(self):
        """Every homepage section — identical for every visitor (no
        per-user data), so this whole dict is cache-safe and cached as one
        unit — nothing in it may depend on who's visiting.
        """
        # -created_at as a tiebreaker: articles that share a publication_date
        # (or have none) still sort newest-first instead of by arbitrary DB order.
        published = Article.objects.filter(status=Article.Status.PUBLISHED).order_by(
            '-is_pinned', '-published_at', '-created_at',
        )
        HomepageSection = Article.HomepageSection
        used_pks = set()

        def take(queryset, limit):
            picks = list(queryset.exclude(pk__in=used_pks)[:limit])
            used_pks.update(a.pk for a in picks)
            return picks

        # 1. Editor picks for each spot, newest (or pinned) first. A pick that
        #    doesn't fit — e.g. an unpinned Hero — isn't lost: it flows on
        #    into Latest News below.
        #    Top stories: every *pinned* Hero rotates in the slider (newest
        #    first, up to HERO_SLIDES); with none pinned, the newest Hero.
        heroes = published.filter(homepage_section=HomepageSection.HERO)
        hero_slides = take(heroes.filter(is_pinned=True), self.HERO_SLIDES) or take(heroes, 1)
        opinion_pieces = take(published.filter(homepage_section=HomepageSection.OPINION), self.OPINION_COUNT)
        research_highlights = take(published.filter(homepage_section=HomepageSection.RESEARCH), self.RESEARCH_COUNT)
        videos = take(published.filter(homepage_section=HomepageSection.VIDEOS), self.VIDEO_COUNT)

        # 2. No Hero picked: the newest story with no spot of its own.
        if not hero_slides:
            hero_slides = take(published.filter(homepage_section=''), 1)
        hero_article = hero_slides[0] if hero_slides else None

        # 3. Latest News is automatic: the newest news stories, plus any
        #    editor pick that didn't fit its own spot. Nothing published
        #    disappears from the homepage just because its spot was full.
        latest_news = take(
            published.filter(Q(article_type__in=LATEST_NEWS_TYPES) | ~Q(homepage_section='')),
            self.LATEST_NEWS_COUNT,
        )

        # 4. Fill the rest of each spot with the newest of its kind.
        opinion_pieces += take(published.filter(homepage_section='', article_type__in=OPINION_TYPES),
                               self.OPINION_COUNT - len(opinion_pieces))
        research_highlights += take(published.filter(homepage_section='', article_type__in=RESEARCH_TYPES),
                                    self.RESEARCH_COUNT - len(research_highlights))
        # Any story with a YouTube link, not just type "Video" — a news story
        # with a clip belongs in the video row too.
        videos += take(published.filter(homepage_section='').exclude(video_url=''), self.VIDEO_COUNT - len(videos))

        sections = {}
        prefetch_related_objects(hero_slides, 'articleauthor_set__author__user', 'keyword_tags')
        sections['hero_slides'] = hero_slides
        sections['hero_article'] = hero_article
        sections['hero_authors'] = (
            list(hero_article.articleauthor_set.select_related('author__user').order_by('order')) if hero_article else []
        )

        # Sections are built as plain lists (picks + autofill concatenated),
        # not querysets, so prefetching happens post-hoc via
        # prefetch_related_objects instead of queryset.prefetch_related().
        prefetch_related_objects(latest_news, 'articleauthor_set__author__user', 'keyword_tags')
        prefetch_related_objects(opinion_pieces, 'articleauthor_set__author__user', 'keyword_tags')
        prefetch_related_objects(research_highlights, 'articleauthor_set__author__user', 'issue', 'keyword_tags')

        sections['latest_news'] = latest_news
        sections['opinion_pieces'] = opinion_pieces
        sections['research_highlights'] = research_highlights
        prefetch_related_objects(videos, 'section')
        sections['home_videos'] = videos

        sections['special_issues'] = list(Issue.objects.filter(is_special=True)[:3])
        sections['board_preview'] = list(EditorialBoardMember.objects.filter(is_active=True)[:6])

        # Trending — the one section that's purely algorithm-driven, not
        # editor-curated (no HomepageSection value for it). It sits between
        # the hero and Latest News, and skips every story the homepage already
        # shows anywhere (opinion, research, video too): one page, no repeats.
        # With little traffic it may list fewer than five, which is fine.
        sections['trending_articles'] = _trending_articles(limit=5, exclude=used_pks)
        from .topics import trending_topics

        # A topic on a single story isn't a trend: keep the ones covered more
        # than once, at most five, and drop the band rather than show one or two.
        covered = [topic for topic in trending_topics(10) if topic.story_count > 1][:5]
        sections['trending_topics'] = covered if len(covered) >= 3 else []
        return sections

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        sections = cache.get(self.CACHE_KEY)
        if sections is None:
            sections = self._build_sections()
            cache.set(self.CACHE_KEY, sections, self.CACHE_TTL)
        context.update(sections)

        # Training row — outside the cached dict above, since HOME_SECTIONS_CACHE_KEY
        # is only invalidated by Article.save(), not by course edits.
        context['home_courses'] = list(
            TrainingCourse.objects.filter(is_active=True).annotate(
                active_enrollment_count=Count('enrollments', filter=~Q(enrollments__status='cancelled')),
            ).order_by('-is_featured', 'start_date', 'title')[:3],
        )

        context['meta_description'] = _(
            '%(site)s: evidence-based health news, research explained in plain language, '
            'and papers from our peer-reviewed journal, in Nepali and English.') % {'site': settings.JOURNAL_NAME}
        return context


class CorrectionListView(ListView):
    """/corrections/ — every correction, clarification and update on a
    published story, newest first: the public record of what we got wrong
    and fixed (built from ArticleCorrection, the notes editors add)."""

    template_name = 'articles/correction_list.html'
    context_object_name = 'corrections'
    paginate_by = 30

    def get_queryset(self):
        queryset = ArticleCorrection.objects.filter(article__status=Article.Status.PUBLISHED).select_related(
            'article', 'article__section',
        ).order_by('-created_at')
        kind = self.request.GET.get('kind')
        if kind in ArticleCorrection.Kind.values:
            queryset = queryset.filter(kind=kind)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['kinds'] = ArticleCorrection.Kind.choices
        context['selected_kind'] = self.request.GET.get('kind', '')
        context['meta_title'] = f'{_("Corrections")} — {settings.JOURNAL_NAME}'
        context['meta_description'] = _(
            'Every correction, clarification and update %(site)s has made to a published story.') % {'site': settings.JOURNAL_NAME}
        return context


class VideoListView(ListView):
    """/videos/ — every published story with a YouTube video (the "Videos"
    menu entry), newest first; the newest is shown large at the top."""

    template_name = 'articles/video_list.html'
    context_object_name = 'videos'
    paginate_by = 13

    def get_queryset(self):
        return (
            Article.objects.filter(status=Article.Status.PUBLISHED).exclude(video_url='')
            .select_related('section').prefetch_related('articleauthor_set__author__user', 'keyword_tags')
            .order_by('-is_pinned', '-published_at', '-created_at')
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['meta_description'] = _('Health videos from %(site)s: explainers, interviews and reports.') % {'site': settings.JOURNAL_NAME}
        return context


class PodcastListView(ListView):
    """/podcasts/ — every published podcast episode, newest first, with the
    feed address for podcast apps (articles/feeds.py PodcastFeed)."""

    template_name = 'articles/podcast_list.html'
    context_object_name = 'episodes'
    paginate_by = 12

    def get_queryset(self):
        from .feeds import podcast_episodes

        return podcast_episodes().prefetch_related('articleauthor_set__author__user')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['feed_url'] = self.request.build_absolute_uri(reverse('articles:podcast_feed'))
        context['podcast_title'] = settings.PODCAST_TITLE
        context['apple_url'] = settings.PODCAST_APPLE_URL
        context['spotify_url'] = settings.PODCAST_SPOTIFY_URL
        context['meta_title'] = f'{_("Podcasts")} — {settings.JOURNAL_NAME}'
        context['meta_description'] = _('Health evidence explained in plain language: podcast episodes from %(site)s.') % {
            'site': settings.JOURNAL_NAME}
        return context


class FactCheckListView(ListView):
    """/fact-checks/ — every published fact check, newest first, filterable
    by verdict (?verdict=false). A menu destination like /videos/."""

    template_name = 'articles/fact_check_list.html'
    context_object_name = 'fact_checks'
    paginate_by = 12

    def get_queryset(self):
        queryset = (Article.objects.filter(status=Article.Status.PUBLISHED, article_type=Article.ArticleType.FACT_CHECK)
                    .exclude(fact_check_verdict='').prefetch_related('articleauthor_set__author__user', 'keyword_tags'))
        self.verdict = self.request.GET.get('verdict', '')
        if self.verdict in Article.Verdict.values:
            queryset = queryset.filter(fact_check_verdict=self.verdict)
        else:
            self.verdict = ''
        return queryset.order_by('-is_pinned', '-published_at', '-created_at')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        counts = dict(Article.objects.filter(status=Article.Status.PUBLISHED, article_type=Article.ArticleType.FACT_CHECK)
                      .exclude(fact_check_verdict='').values_list('fact_check_verdict').annotate(n=Count('pk')))
        context['verdict_choices'] = [(v, label, counts[v]) for v, label in Article.Verdict.choices if counts.get(v)]
        context['selected_verdict'] = self.verdict
        context['total_count'] = sum(counts.values())
        context['meta_title'] = f'{_("Fact checks")} — {settings.JOURNAL_NAME}'
        context['meta_description'] = _('Health claims spreading in Nepal, checked against the evidence by '
                                       '%(site)s: what is true, false or misleading, and why.') % {'site': settings.JOURNAL_NAME}
        return context


class ArticleListView(ListView):
    """All published articles, paginated by 10, optionally filtered by
    ?type=<article_type> (this also serves as the "News" section — pass
    type=news_commentary — per ROADMAP.md Phase 3 rather than a separate view)
    and/or ?keyword=<slug> — an exact match against Keyword.slug via the
    Article.keyword_tags M2M (August 2026: was an icontains substring match
    against a flat comma-separated CharField; see Keyword's docstring in
    articles/models.py for why that changed).
    """

    model = Article
    template_name = 'articles/article_list.html'
    context_object_name = 'articles'
    paginate_by = 10

    def get_queryset(self):
        queryset = Article.objects.filter(status=Article.Status.PUBLISHED).order_by(
            '-is_pinned', '-published_at', '-created_at',
        ).prefetch_related('articleauthor_set__author__user', 'keyword_tags')
        article_type = self.request.GET.get('type')
        if article_type:
            queryset = queryset.filter(article_type=article_type)
        keyword = self.request.GET.get('keyword')
        if keyword:
            queryset = queryset.filter(keyword_tags__slug=keyword)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['article_types'] = Article.ArticleType.choices
        context['selected_type'] = self.request.GET.get('type', '')
        selected_keyword_slug = self.request.GET.get('keyword', '')
        context['selected_keyword'] = selected_keyword_slug
        selected_keyword_label = (
            Keyword.objects.filter(slug=selected_keyword_slug).values_list('name', flat=True).first() or ''
            if selected_keyword_slug else ''
        )
        context['selected_keyword_label'] = selected_keyword_label
        context['keyword_follow_eligible'] = False
        context['is_following_keyword'] = False
        if selected_keyword_slug:
            keyword = Keyword.objects.filter(slug=selected_keyword_slug).annotate(
                article_count=Count('articles'),
            ).first()
            if keyword and keyword.article_count > KEYWORD_FOLLOW_MIN_ARTICLES:
                context['keyword_follow_eligible'] = True
                context['is_following_keyword'] = (
                    self.request.user.is_authenticated
                    and KeywordFollow.objects.filter(user=self.request.user, keyword=keyword).exists()
                )
        # Pre-fills the Tagify keyword-search box (article_list.html) in its
        # expected format — same {"value", "slug"} shape keyword_autocomplete
        # returns, so the same JS "add" handler that reads .data.slug works
        # whether the tag came from a fresh autocomplete pick or this initial
        # server-rendered state.
        context['selected_keyword_json'] = (
            json.dumps([{'value': selected_keyword_label, 'slug': selected_keyword_slug}])
            if selected_keyword_label else '[]'
        )
        if selected_keyword_label:
            # The topic page is the one address search engines should index.
            context['canonical_url'] = self.request.build_absolute_uri(
                reverse('articles:topic_detail', args=[selected_keyword_slug]))
            context['meta_title'] = _('Articles tagged "%(keyword)s"') % {'keyword': selected_keyword_label} + f' — {settings.JOURNAL_NAME}'
            context['meta_description'] = _('Articles about %(topic)s from %(site)s.') % {'topic': selected_keyword_label, 'site': settings.JOURNAL_NAME}
        elif context['selected_type']:
            type_label = dict(Article.ArticleType.choices).get(context['selected_type'], '')
            context['meta_title'] = f'{type_label} — {settings.JOURNAL_NAME}'
            context['meta_description'] = _('%(type)s articles from %(site)s.') % {'type': type_label, 'site': settings.JOURNAL_NAME}
        else:
            context['meta_title'] = f'{_("All Articles")} — {settings.JOURNAL_NAME}'
            context['meta_description'] = _('Browse all published articles from %(site)s.') % {'site': settings.JOURNAL_NAME}
        return context


class ArchiveListView(ListView):
    """Public browsing of archived articles (ROADMAP.md Phase 10 Session 7)
    — titles/abstracts always visible, matching this app's existing
    "abstract always public" convention for every other gated tier; full
    text stays gated on the detail page (billing.access.article_is_accessible's
    ARCHIVED branch), not hidden from this list. No login required just to
    browse what exists, same as the main article list.
    """

    model = Article
    template_name = 'articles/archive_list.html'
    context_object_name = 'articles'
    paginate_by = 10

    def get_queryset(self):
        return Article.objects.filter(
            status=Article.Status.ARCHIVED,
        ).order_by('-published_at', '-created_at').prefetch_related('articleauthor_set__author__user', 'keyword_tags')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['meta_title'] = f'{_("Archive")} — {settings.JOURNAL_NAME}'
        context['meta_description'] = _('Archived articles from %(site)s.') % {'site': settings.JOURNAL_NAME}
        return context


@method_decorator(login_required, name='dispatch')
class ForYouView(ListView):
    """A reader's personalized feed — published articles from every Section
    or Keyword they follow (see sections.models.SectionFollow,
    articles.models.KeywordFollow, ROADMAP.md Phase 10 Sessions 3 & 5),
    combined into one de-duplicated feed (an article matching both a
    followed section and a followed keyword appears once, not twice), most
    recent first. login_required rather than hiding the nav link for an
    anonymous visitor — there's no feed to build without an account to key
    follows off of, so the page itself explains that instead of 404ing or
    silently redirecting.
    """

    model = Article
    template_name = 'articles/for_you.html'
    context_object_name = 'articles'
    paginate_by = 10

    def get_queryset(self):
        followed_section_ids = SectionFollow.objects.filter(
            user=self.request.user,
        ).values_list('section_id', flat=True)
        followed_keyword_ids = KeywordFollow.objects.filter(
            user=self.request.user,
        ).values_list('keyword_id', flat=True)
        return Article.objects.filter(
            Q(section_id__in=followed_section_ids) | Q(keyword_tags__in=followed_keyword_ids),
            status=Article.Status.PUBLISHED,
        ).distinct().order_by(
            '-is_pinned', '-published_at', '-created_at',
        ).prefetch_related('articleauthor_set__author__user', 'keyword_tags')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['has_follows'] = (
            SectionFollow.objects.filter(user=self.request.user).exists()
            or KeywordFollow.objects.filter(user=self.request.user).exists()
        )
        context['meta_title'] = f'{_("For You")} — {settings.JOURNAL_NAME}'
        context['meta_robots'] = 'noindex, follow'  # personalized, not a page worth indexing
        return context


class ArticleDetailView(DetailView):
    """Abstract and metadata are always public. Full-text body (html_content)
    is gated by the real paywall — billing.access.article_is_accessible — which
    checks access_type against the viewer's active subscription/purchase, not
    just the tier the article is set to.
    """

    model = Article
    template_name = 'articles/article_detail.html'
    context_object_name = 'article'

    def get_queryset(self):
        # ARCHIVED is included so an archived article stays reachable at
        # its own permalink — full-text access is still gated (see
        # article_is_accessible's grants_full_archive check), just not a
        # blanket 404 the way it was before Session 7.
        return Article.objects.filter(status__in=READABLE_STATUSES)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        view_counted = _record_article_view(self.request, self.object)

        article_authors = list(self.object.articleauthor_set.select_related('author__user').order_by('order'))
        context['article_authors'] = article_authors
        context['featured_author'] = next(
            (aa for aa in article_authors if aa.is_corresponding), article_authors[0] if article_authors else None,
        )
        show_full_text = article_is_accessible(self.request.user, self.object)
        context['free_sample_notice'] = None
        context['gift_banner'] = None
        # /articles/<slug>/gift/<gift_token>/ (articles:article_gift_view)
        # routes to this same view with an extra URL kwarg, rather than a
        # separate view duplicating all the context-building below — an
        # expired/unknown token isn't an error, it just falls through to
        # the normal access rules (real entitlement, then metering) as if
        # no gift link were involved.
        has_locked_content = bool(self.object.html_content or self.object.has_video or self.object.pdf_file
                                  or self.object.audio_file)
        context['has_locked_content'] = has_locked_content
        gift_token = self.kwargs.get('gift_token')
        gift = get_valid_article_gift(self.object, gift_token) if gift_token else None
        if gift:
            show_full_text = True
            context['gift_banner'] = gift.gifter
        # Nothing behind the paywall yet (no text, video or PDF): don't spend one of the reader's free reads on it.
        elif not show_full_text and self.object.access_type in METERED_ACCESS_TYPES and has_locked_content:
            # Metering is a separate, stateful concern from the real
            # entitlement check above — see billing.access.consume_free_sample's
            # own docstring for why the two aren't merged into one function.
            if consume_free_sample(self.request, self.object):
                show_full_text = True
                context['free_sample_notice'] = {
                    'used': free_sample_reads_used(self.request),
                    'limit': FREE_SAMPLE_LIMIT_PER_MONTH,
                }
        context['show_full_text'] = show_full_text
        # The body opens with its own abstract that already holds the summary
        # word for word: show it once, there (only when the body is shown).
        context['summary_in_body'] = show_full_text and summary_repeated_in_body(
            self.object.html_content, self.object.abstract,
        )
        if not show_full_text:
            # The paywall says what reading costs: the cheapest monthly plan.
            context['cheapest_monthly_plan'] = SubscriptionPlan.objects.filter(
                is_active=True, plan_type=SubscriptionPlan.PlanType.INDIVIDUAL_MONTHLY,
            ).order_by('price').first()
            context['cancel_days'] = settings.SUBSCRIPTION_CANCEL_DAYS
        user = self.request.user
        if show_full_text and user.is_authenticated and not user.is_editorial_staff \
                and self.object.status == Article.Status.PUBLISHED and not self.kwargs.get('preview'):
            # Organization usage reports (billing/org_reports.py): a member's read counts once a day.
            from billing.institutions import organization_for, record_read

            organization = organization_for(user)
            if organization:
                record_read(user, self.object, organization)
        if not show_full_text and self.request.user.is_authenticated:
            # Their organization subscribes, they just haven't confirmed their
            # email yet — the paywall offers that instead of a checkout.
            from billing.institutions import pending_organization_for

            context['pending_organization'] = pending_organization_for(self.request.user)
        context['is_bookmarked'] = (
            self.request.user.is_authenticated
            and Bookmark.objects.filter(user=self.request.user, article=self.object).exists()
        )
        context['gift_link'] = None
        context['gift_remaining'] = None
        # Only offered to a *real* subscriber (show_full_text via a genuine
        # entitlement, not a free sample) — a reader who only got in on the
        # metered allowance has nothing of their own to give away.
        if (
            self.object.access_type in GIFTABLE_ACCESS_TYPES
            and self.object.status == Article.Status.PUBLISHED  # archived ones aren't giftable (article_gift_create)
            and self.request.user.is_authenticated
            and article_is_accessible(self.request.user, self.object)
        ):
            existing_gift = get_existing_article_gift(self.request.user, self.object)
            remaining = gift_articles_remaining(self.request.user)
            if existing_gift or remaining > 0:
                context['gift_remaining'] = remaining
                if existing_gift:
                    context['gift_link'] = self.request.build_absolute_uri(
                        reverse('articles:article_gift_view', args=[self.object.slug, existing_gift.token]),
                    )
        # One-shot "comment posted / check your email / now live" notice
        # from ajna_health_lens/comments_views.py, shown in the comments section.
        context['comment_flash'] = pop_comment_flash(self.request, self.request.path)
        context['keyword_list'] = list(self.object.keyword_tags.all())
        context['corrections'] = list(self.object.corrections.all())
        if view_counted:
            _record_keyword_impressions(self.request, self.object, context['keyword_list'])
        html_with_ids, toc_entries = extract_toc(linkify_citations(self.object.html_content))
        context['toc_entries'] = toc_entries if len(toc_entries) > MIN_HEADINGS_FOR_TOC else []
        html_with_ids, context['glossary_definitions'] = _mark_glossary_terms(
            html_with_ids, enabled=self.object.glossary_marking and show_full_text)  # locked text: nothing to explain
        context['content_blocks'] = build_content_blocks(html_with_ids)
        if self.object.references:
            context['references_list'] = [
                line.strip() for line in self.object.references.strip().splitlines() if line.strip()
            ]
        context['related_articles'] = related_articles_for(self.object)
        prefetch_related_objects(context['related_articles'], 'articleauthor_set__author__user', 'keyword_tags')
        # Health library documents an editor linked to this story (library app).
        from library.queries import for_article as library_for_article

        context['library_resources'] = library_for_article(self.object)
        # The same story in the other language: a link for readers, hreflang for search engines.
        partner = self.object.published_translation
        if partner:
            from .templatetags.text_filters import content_lang

            context['translation'] = {
                'article': partner, 'lang': content_lang(partner.title),
                'url': self.request.build_absolute_uri(partner.get_absolute_url()),
                'own_lang': content_lang(self.object.title),
            }

        # Fetch one extra and trim, so excluding the article being viewed
        # (it'd be a strange thing to see "trending" on its own page) still
        # leaves a full 5 whenever it would otherwise have placed in the top 5.
        context['trending_articles'] = [
            a for a in _trending_articles(limit=6) if a.pk != self.object.pk
        ][:5]

        # Social-share preview (Open Graph/Twitter Card, templates/base.html)
        # and search-engine structured data — the article page is the one
        # place on the site actually shared/linked out, so it's the one that
        # gets real per-page metadata rather than the sitewide default.
        # Search & social overrides (editor's "Search & social" card) win when set.
        context['meta_title'] = self.object.meta_title
        context['meta_description'] = self.object.meta_description
        context['og_type'] = 'article'
        context['canonical_url'] = self.request.build_absolute_uri(self.request.path)
        context['short_url'] = self.request.build_absolute_uri(
            reverse('articles:article_short_link', kwargs={'code': self.object.short_code}),
        )
        # card_image_url: the featured image, else a video story's YouTube
        # thumbnail (already absolute), so a video shares with a picture too.
        image_url = self.request.build_absolute_uri(self.object.card_image_url) if self.object.card_image_url else None
        # Share picture: an uploaded Share image, else the automatic 1200×630
        # card of the featured image (articles/share_card.py), else the plain
        # card image (a video's thumbnail, or the featured image if the card
        # couldn't be made).
        share_image = (self.object.social_image.url if self.object.social_image
                       else share_card_url(self.object) or self.object.card_image_url)
        context['meta_image_url'] = self.request.build_absolute_uri(share_image) if share_image else None
        context['structured_data_json'] = news_article_structured_data(
            self.object, journal_name=settings.JOURNAL_NAME, canonical_url=context['canonical_url'],
            image_url=image_url, publisher_logo_url=self.request.build_absolute_uri(static('images/logo.png')),
            authors=article_authors, keywords=context['keyword_list'], corrections=context['corrections'],
        )
        if self.object.is_fact_check:
            from .seo import claim_review_structured_data

            context['claim_review_json'] = claim_review_structured_data(
                self.object, settings.JOURNAL_NAME, context['canonical_url'],
                self.request.build_absolute_uri(static('images/logo.png')))
        context['breadcrumb_json'] = breadcrumb_list_structured_data([
            ('Home', self.request.build_absolute_uri(reverse('articles:home'))),
            ('Articles', self.request.build_absolute_uri(reverse('articles:article_list'))),
            (self.object.title, None),
        ])
        return context


def article_short_link(request, code):
    """/articles/<code>/ — a short, shareable alternative to the full
    title-slug URL (e.g. /articles/3f2a4/ instead of
    /articles/tuberculosis-screening-update-3f2a4/). Redirects (301) to the
    canonical slug URL rather than rendering the page directly at this path,
    so there's exactly one indexable URL per article — the usual reason
    short-link services redirect instead of serving duplicate content.

    `code` is only guaranteed to *look like* a short_code (the URL converter
    enforces the shape, not uniqueness against real slugs) — an editor can
    still manually type a real slug that happens to be the same shape (e.g.
    "abcde"). Falls through to rendering the detail page directly for that
    case instead of 404ing; redirecting to the same URL string it's already
    on would loop.
    """
    article = Article.objects.filter(short_code=code, status=Article.Status.PUBLISHED).first()
    if article:
        return redirect('articles:article_detail', slug=article.slug, permanent=True)
    return ArticleDetailView.as_view()(request, slug=code)


class AuthorDetailView(DetailView):
    """Public byline page for an Author profile (/authors/<slug>/) — with or
    without a site account. Only active authors with at least one published
    byline, or whose linked account has an active editorial-board listing,
    have a page; anyone else 404s, so an author profile an editor is still
    setting up is never public by accident.
    """

    model = Author
    template_name = 'articles/author_detail.html'
    context_object_name = 'author'

    def get_queryset(self):
        return Author.objects.filter(is_active=True).filter(
            Q(articles__status=Article.Status.PUBLISHED) | Q(user__board_memberships__is_active=True),
        ).select_related('user').distinct()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        author = self.object
        context['author_articles'] = author.articles.filter(
            status=Article.Status.PUBLISHED,
        ).order_by('-published_at', '-created_at').prefetch_related('articleauthor_set__author__user', 'keyword_tags')
        context['board_membership'] = (
            author.user.board_memberships.filter(is_active=True).first() if author.user_id else None
        )
        context['meta_title'] = f'{author.name} — {settings.JOURNAL_NAME}'
        byline = author.name
        if author.display_affiliation:
            byline += f', {author.display_affiliation}'
        context['meta_description'] = author.display_bio[:200] or _('%(byline)s — articles on %(site)s.') % {'byline': byline, 'site': settings.JOURNAL_NAME}
        photo = author.display_photo
        image_url = self.request.build_absolute_uri(photo.url) if photo else None
        if image_url:
            context['meta_image_url'] = image_url
        context['structured_data_json'] = person_structured_data(author, image_url=image_url)
        return context


def legacy_author_redirect(request, pk):
    """/authors/<int>/ was keyed by *user* id before author pages moved to
    Author profiles (/authors/<slug>/). Old links and bookmarks still land:
    the account's author profile, permanently redirected, or a 404.
    """
    author = get_object_or_404(Author, user_id=pk, is_active=True)
    return redirect(author, permanent=True)


CITATION_FORMATS = ('bibtex', 'ris', 'text')


def article_citation(request, slug, citation_format):
    if citation_format not in CITATION_FORMATS:
        raise Http404

    # Archived articles stay citable: ArticleDetailView still shows them, with this link.
    article = get_object_or_404(Article, slug=slug, status__in=READABLE_STATUSES)
    authors = [aa.display_name for aa in article.articleauthor_set.select_related('author__user').order_by('order')]
    year = article.publication_date.year if article.publication_date else ''

    if citation_format == 'bibtex':
        content = (
            f'@article{{{article.slug},\n'
            f'  title = {{{article.title}}},\n'
            f'  author = {{{" and ".join(authors)}}},\n'
            f'  year = {{{year}}},\n'
            f'  journal = {{Ajna Health Lens}},\n'
            f'  doi = {{{article.doi or ""}}}\n'
            f'}}\n'
        )
        content_type = 'application/x-bibtex'
    elif citation_format == 'ris':
        lines = ['TY  - JOUR', f'TI  - {article.title}']
        lines += [f'AU  - {a}' for a in authors]
        lines += [f'PY  - {year}', 'JO  - Ajna Health Lens', f'DO  - {article.doi or ""}', 'ER  - ']
        content = '\n'.join(lines) + '\n'
        content_type = 'application/x-research-info-systems'
    else:
        content = f'{", ".join(authors)} ({year}). {article.title}. Ajna Health Lens.\n'
        content_type = 'text/plain'

    # citation_count was a migrated-but-never-incremented field (August 2026
    # gap audit) — an F() update avoids a read-modify-write race between
    # concurrent citation requests for the same article.
    Article.objects.filter(pk=article.pk).update(citation_count=F('citation_count') + 1)

    response = HttpResponse(content, content_type=content_type)
    response['Content-Disposition'] = f'attachment; filename="{article.slug}.{citation_format}"'
    return response


def article_download(request, slug):
    """Counts a PDF download, then redirects to the real file — the PDF
    itself is served directly (by Django in dev, nginx in production per
    ARCHITECTURE.md §9.2), so this small indirection is the only hook point
    for download_count (previously migrated but never incremented — August
    2026 gap audit). Same paywall gate as the article page itself.
    """
    article = get_object_or_404(Article, slug=slug, status=Article.Status.PUBLISHED)
    if not article.pdf_file or not pdf_is_accessible(request, article):
        raise Http404
    Article.objects.filter(pk=article.pk).update(download_count=F('download_count') + 1)
    # pdf_file.url is /protected-media/..., which runs the same check again
    # (ajna_health_lens/media_views.py) — so the URL is useless if shared.
    return redirect(article.pdf_file.url)


def pdf_is_accessible(request, article) -> bool:
    """Who may fetch an article's PDF: editorial staff (any status, to
    check it), otherwise only for a published article the reader can read.
    Same combined check as ArticleDetailView — a reader who got in via a
    consumed free sample may download it too. Re-consuming is a no-op:
    consume_free_sample treats a re-read of the same article within the
    same period as free, not a second charge."""
    user = request.user
    if user.is_authenticated and user.role in EDITORIAL_ROLES:
        return True
    if article.status != Article.Status.PUBLISHED:
        return False
    return article_is_accessible(user, article) or (
        article.access_type in METERED_ACCESS_TYPES and consume_free_sample(request, article)
    )


@login_required
@require_POST
def article_bookmark_toggle(request, slug):
    """Save/unsave, in one endpoint — same shape as
    sections:section_follow_toggle (the template only needs the current
    state to decide which label to show). Deliberately not paywall-gated —
    an abstract-only, subscription-required article can still be saved for
    later; a reader shouldn't have to pass the paywall just to bookmark
    something they intend to subscribe and come back to. Archived articles
    can be saved too: their page still offers the button.
    """
    article = get_object_or_404(Article, slug=slug, status__in=READABLE_STATUSES)
    bookmark, created = Bookmark.objects.get_or_create(user=request.user, article=article)
    if not created:
        bookmark.delete()
        messages.success(request, _('Removed from your reading list.'))
    else:
        messages.success(request, _('Saved to your reading list.'))
    return redirect('articles:article_detail', slug=article.slug)


@login_required
@require_POST
def article_gift_create(request, slug):
    """Creates (or finds this period's existing) shareable gift link for a
    subscription-tier article — quota-gated by billing.access.
    create_or_get_article_gift, which also enforces that only a real
    subscriber with an active plan/allowance reaches this at all. Redirects
    back to the article page, where the link is now shown (ArticleDetailView's
    gift_link context) — no separate "your gift link" page.
    """
    article = get_object_or_404(Article, slug=slug, status=Article.Status.PUBLISHED)
    gift = create_or_get_article_gift(request.user, article)
    if gift is None:
        messages.error(request, _("You don't have a gift available for this article right now."))
    else:
        messages.success(request, _('Your gift link is ready — copy it below to share.'))
    return redirect('articles:article_detail', slug=article.slug)


@method_decorator(login_required, name='dispatch')
class ReadingListView(ListView):
    """A reader's saved articles (Bookmark, see above), most recently saved
    first. login_required rather than hiding the nav link — there's no list
    to build without an account to key bookmarks off of.
    """

    model = Article
    template_name = 'articles/reading_list.html'
    context_object_name = 'articles'
    paginate_by = 10

    def get_queryset(self):
        bookmarked_article_ids = Bookmark.objects.filter(
            user=self.request.user,
        ).order_by('-bookmarked_at').values_list('article_id', flat=True)
        # Bookmark.Meta.ordering (-bookmarked_at) is lost once articles are
        # pulled through a separate Article queryset — Case/When preserves
        # the original save order instead of falling back to Article's own
        # default ordering (-is_pinned, -publication_date, ...), which would
        # otherwise silently reorder a reader's own reading list out from
        # under them every time a newly-pinned article jumped to the top.
        preserved_order = Case(*[When(pk=pk, then=pos) for pos, pk in enumerate(bookmarked_article_ids)])
        return Article.objects.filter(
            pk__in=bookmarked_article_ids, status=Article.Status.PUBLISHED,
        ).order_by(preserved_order).prefetch_related('articleauthor_set__author__user', 'keyword_tags')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['meta_title'] = f'{_("Reading List")} — {settings.JOURNAL_NAME}'
        context['meta_robots'] = 'noindex, follow'  # personal, not a page worth indexing
        return context


def _mark_glossary_terms(html, *, enabled=True):
    """Health-glossary terms in the article text become tappable
    (library/glossary_marking.py, static/js/citations.js). Returns the marked
    HTML and the definitions the popovers need. `enabled` is the article's
    own switch (Article.glossary_marking)."""
    if not enabled:
        return html, {}
    from django.utils.translation import get_language

    from library.glossary_marking import definitions_for, mark_terms

    marked, slugs = mark_terms(html)
    return marked, definitions_for(slugs, get_language() or 'ne')


SEARCH_WHEN = {'week': 7, 'month': 31, 'year': 366}


@method_decorator(ratelimit(key='ip', rate='30/m', method='GET', block=True), name='dispatch')
class SearchView(ListView):
    """Public search (articles/search.py): every word of the query must
    appear somewhere in an article — title, summary, text, keywords,
    authors or section, in English or Nepali — with title matches first.
    Filters: section, story type, date range; sort by relevance or newest.
    Result ids are cached for a few minutes; only the shown page is loaded.
    """

    template_name = 'articles/search_results.html'
    context_object_name = 'result_ids'
    paginate_by = 10

    def get_queryset(self):
        from . import search

        params = self.request.GET
        self.query = params.get('q', '').strip()[:200]
        self.filters = {
            'section': params.get('section', ''), 'type': params.get('type', ''),
            'when': params.get('when', ''), 'sort': params.get('sort', ''),
        }
        if not self.query:
            return []

        def compute():
            # ARCHIVED included — searching old articles is part of what
            # grants_full_archive is for.
            queryset = Article.objects.filter(status__in=[Article.Status.PUBLISHED, Article.Status.ARCHIVED])
            if self.filters['section']:
                queryset = queryset.filter(Q(section__slug=self.filters['section']) | Q(section__parent__slug=self.filters['section']))
            if self.filters['type'] in Article.ArticleType.values:
                queryset = queryset.filter(article_type=self.filters['type'])
            if self.filters['when'] in SEARCH_WHEN:
                queryset = queryset.filter(published_at__gte=timezone.now() - datetime.timedelta(days=SEARCH_WHEN[self.filters['when']]))
            return search.search_ids(queryset, self.query, newest=self.filters['sort'] == 'newest')

        return search.cached_ids((self.query.lower(), tuple(sorted(self.filters.items()))), compute)

    def get_context_data(self, **kwargs):
        from sections.models import Section

        from . import search

        context = super().get_context_data(**kwargs)
        ids = list(context['result_ids'])
        by_id = Article.objects.filter(pk__in=ids).select_related('section').prefetch_related('articleauthor_set__author', 'keyword_tags')
        by_id = {article.pk: article for article in by_id}
        articles = [by_id[pk] for pk in ids if pk in by_id]
        for article in articles:
            article.search_snippet = search.snippet(article, self.query)
        context['articles'] = articles
        context['query'] = self.query
        context['filters'] = self.filters
        context['result_count'] = context['paginator'].count if context.get('paginator') else 0
        if self.query and not context['result_count']:
            context['did_you_mean'] = search.did_you_mean(self.query)
        if self.query and len(self.query.strip()) >= 2 and not self.request.GET.get('page'):
            from .topics import public_topics

            context['matching_topics'] = list(
                public_topics().filter(name__icontains=self.query.strip()).order_by('-article_count')[:6])
            # Health library matches (library app), shown above the article results.
            from library.queries import glossary_for_search, search as library_search

            context['library_results'], context['library_total'] = library_search(self.query)
            # Glossary terms whose name matches: what the word means, before the articles.
            context['glossary_terms'] = glossary_for_search(self.query)
            from django.utils.translation import get_language

            language = get_language() or 'ne'
            for term in context['glossary_terms']:
                term.shown_definition = term.definition_for(language)
        context['sections'] = Section.objects.filter(parent__isnull=True).order_by('order')
        context['types'] = Article.ArticleType.choices
        context['meta_title'] = (
            f'Search results for "{self.query}" — {settings.JOURNAL_NAME}' if self.query
            else f'Search — {settings.JOURNAL_NAME}'
        )
        context['meta_description'] = _('Search %(site)s for articles by title, text, author, or keyword.') % {'site': settings.JOURNAL_NAME}
        # Internal search-result pages are thin/near-duplicate content that
        # shouldn't compete with the real article/list pages they surface.
        context['meta_robots'] = 'noindex, follow'
        return context


@ratelimit(key='ip', rate='120/m', block=True)
def search_suggest(request):
    """Type-ahead for the header search box: up to 6 titles as JSON."""
    from django.core.cache import cache

    from . import search

    query = request.GET.get('q', '').strip()[:100]
    if len(query) < 2:
        return JsonResponse({'results': []})
    # md5, not hash(): hash() differs per worker process, so each worker kept its own copies.
    key = f'search:suggest:{cache.get(search.GENERATION_KEY) or 0}:{hashlib.md5(query.lower().encode()).hexdigest()}'
    results = cache.get(key)
    if results is None:
        results = [
            {'title': article.title, 'url': article.get_absolute_url(), 'section': article.section.name if article.section else ''}
            for article in search.suggestions(query)
        ]
        cache.set(key, results, 60)
    return JsonResponse({'results': results})


@ratelimit(key='ip', rate='30/m', method='GET', block=True)
def keyword_autocomplete(request):
    """Suggests existing Keyword names for a Tagify input to autocomplete
    from — shared by the editorial article form (ArticleForm's keywords
    field) and the public keyword search box (templates/articles/article_list.html).
    Public/unauthenticated on purpose: a reader typing into the public
    keyword search needs the same suggestions an editor gets, and the
    response is read-only (existing keyword names only, never creates one —
    that only happens on an actual article save, see TagifyKeywordsField).
    """
    query = request.GET.get('q', '').strip()
    keywords = Keyword.objects.filter(name__icontains=query)[:20] if query else Keyword.objects.all()[:20]
    return JsonResponse([{'value': kw.name, 'slug': kw.slug} for kw in keywords], safe=False)


RELATED_SUGGESTION_LIMIT = 8


@role_required(*EDITORIAL_ROLES)
def related_article_autocomplete(request):
    """Tagify suggestions for the article form's "Related articles" picker —
    published articles whose title matches `q`, excluding the article being
    edited (`exclude`). Editorial-only, unlike keyword_autocomplete: it's
    only ever used from the editorial form.
    """
    query = request.GET.get('q', '').strip()
    articles = Article.objects.filter(status=Article.Status.PUBLISHED)
    if query:
        articles = articles.filter(title__icontains=query)
    exclude = request.GET.get('exclude', '')
    if exclude.isdigit():
        articles = articles.exclude(pk=int(exclude))
    articles = articles.order_by('-published_at', '-created_at')[:20]
    return JsonResponse(
        [{'value': a.title, 'id': a.pk, 'type': a.get_article_type_display()} for a in articles], safe=False,
    )


@role_required(*EDITORIAL_ROLES)
@require_POST
@ratelimit(key='user', rate='60/m', block=True)
def summary_suggestions(request):
    """One/two-line standfirst options for the article form, from the
    unsaved title, text and topics (articles/summarize.py — built in, no AI)."""
    from .summarize import suggest

    keywords = [k.strip() for k in request.POST.get('keywords', '').split(',') if k.strip()]
    suggestions = suggest(request.POST.get('title', ''), request.POST.get('html', '')[:200_000], keywords)
    return JsonResponse({'suggestions': suggestions})


@role_required(*EDITORIAL_ROLES)
@require_POST
@ratelimit(key='user', rate='60/m', block=True)
def keyword_suggestions(request):
    """Keyword options for the article form, from the unsaved headline,
    summary and text (articles/keyword_suggest.py — built in, no AI).
    Existing site keywords come first; ones already on the article are
    left out (`current`, comma-separated names)."""
    from .keyword_suggest import suggest_keywords

    current = [k.strip() for k in request.POST.get('current', '').split(',') if k.strip()]
    suggestions = suggest_keywords(
        request.POST.get('title', ''), request.POST.get('html', '')[:200_000],
        summary=request.POST.get('summary', '')[:2_000], current=current,
    )
    return JsonResponse({'suggestions': suggestions})


@role_required(*EDITORIAL_ROLES)
def related_article_suggestions(request):
    """Most text-similar published articles for the article form's
    "Related" tab (see articles/similarity.py), with the cosine similarity
    as a 0–100 score. Works on drafts: the article's saved text (autosave
    keeps it current) is compared against the published corpus.
    """
    article_id = request.GET.get('article', '')
    if not article_id.isdigit():
        return JsonResponse({'suggestions': [], 'reason': 'unsaved'})
    article = get_object_or_404(Article, pk=int(article_id))
    suggestions = similar_articles(article, limit=RELATED_SUGGESTION_LIMIT)
    return JsonResponse({'suggestions': [
        {
            'id': related.pk, 'value': related.title, 'type': related.get_article_type_display(),
            'score': round(score * 100, 1),
            'url': reverse('articles:article_detail', args=[related.slug]),
        }
        for related, score in suggestions
    ]})


@login_required
@require_POST
def keyword_follow_toggle(request, slug):
    """Follow/unfollow, in one endpoint — same shape as
    sections:section_follow_toggle and articles:article_bookmark_toggle.

    The KEYWORD_FOLLOW_MIN_ARTICLES eligibility check only gates *creating*
    a new follow — removing an existing one always works regardless of the
    keyword's current usage count. Otherwise a keyword that later drops
    back to/below the threshold (e.g. an article unpublished or retagged)
    would leave an existing follower with no way to unfollow it from here,
    contradicting KeywordFollow's own docstring, which promises exactly
    that an existing follow is left alone by a usage change.
    """
    keyword = get_object_or_404(Keyword, slug=slug)
    existing = KeywordFollow.objects.filter(user=request.user, keyword=keyword).first()
    if existing:
        existing.delete()
        messages.success(request, _('Unfollowed "%(name)s".') % {'name': keyword.name})
    else:
        if keyword.articles.count() <= KEYWORD_FOLLOW_MIN_ARTICLES:
            raise Http404
        KeywordFollow.objects.create(user=request.user, keyword=keyword)
        messages.success(request, _('Following "%(name)s" — new articles will appear in your feed and weekly digest.') % {'name': keyword.name})
    target = request.POST.get('next', '')
    if target.startswith('/') and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
        return redirect(target)
    return redirect(keyword.get_absolute_url())


# -- Editorial article management (CRUD, not public browsing) --------------

@method_decorator(role_required(*EDITORIAL_ROLES), name='dispatch')
class ArticleManageListView(ListView):
    """All articles regardless of status, for editorial management —
    distinct from ArticleListView above, which only shows published ones.
    """

    model = Article
    template_name = 'articles/manage/article_list.html'
    context_object_name = 'articles'
    paginate_by = 20

    def get_queryset(self):
        queryset = Article.objects.select_related('issue', 'assigned_to').order_by('-updated_at')
        status = self.request.GET.get('status')
        article_type = self.request.GET.get('type')
        homepage_section = self.request.GET.get('homepage_section')
        q = self.request.GET.get('q')
        if status:
            queryset = queryset.filter(status=status)
        if self.request.GET.get('assigned') == 'me':
            queryset = queryset.filter(assigned_to=self.request.user)
        if article_type:
            queryset = queryset.filter(article_type=article_type)
        if homepage_section:
            queryset = queryset.filter(homepage_section=homepage_section)
        if q:
            queryset = queryset.filter(title__icontains=q)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['article_types'] = Article.ArticleType.choices
        context['statuses'] = Article.Status.choices
        # A scheduled article still waiting 3+ minutes past its time means the
        # every-minute publish job isn't running (qcluster down) — flagged in the list.
        context['overdue_before'] = timezone.now() - datetime.timedelta(minutes=3)
        context['homepage_sections'] = Article.HomepageSection.choices
        context['selected_type'] = self.request.GET.get('type', '')
        context['selected_status'] = self.request.GET.get('status', '')
        context['selected_assigned'] = self.request.GET.get('assigned', '')
        context['selected_homepage_section'] = self.request.GET.get('homepage_section', '')
        context['selected_q'] = self.request.GET.get('q', '')
        return context


@role_required(*EDITORIAL_ROLES)
@require_POST
def article_quick_publish(request, slug):
    """One-click publish/unpublish from the manage list — a concrete action
    for "how do I actually publish this", instead of only a status dropdown
    buried in the edit form's Publishing tab. Publishing stamps
    publication_date via Article.save(), same as saving the full edit form.
    """
    article = get_object_or_404(Article, slug=slug)
    if not request.user.can_publish:
        messages.error(request, NOT_A_PUBLISHER)
        return redirect('articles:manage_article_list')
    if article.status == Article.Status.PUBLISHED:
        article.status = Article.Status.DRAFT
        messages.success(request, f'"{article.title}" moved back to draft.')
    else:
        # Same rule as the editor's Publish button (PublishArticleForm):
        # nothing goes live without something to read, watch or listen to.
        if not article.has_publishable_content:
            messages.error(request, f'"{article.title}" has no article text yet — open it and add the text before publishing.')
            return redirect('articles:manage_article_list')
        # Same rule as the form (ArticleForm.clean): autosave keeps a fact
        # check without its verdict as a draft, but it can't go live like that.
        if article.article_type == Article.ArticleType.FACT_CHECK and not (
                article.fact_check_claim.strip() and article.fact_check_verdict
                and article.fact_check_verdict_summary.strip()):
            messages.error(request, f'"{article.title}" is a fact check without its claim, verdict or reason — '
                                    'open it and fill in the Fact check box before publishing.')
            return redirect('articles:manage_article_list')
        # A Scheduled article published from here goes live now — save()
        # pulls its future published_at back to the current time.
        article.status = Article.Status.PUBLISHED
        messages.success(request, f'"{article.title}" published.')
        for warning in source_warnings(article):
            messages.warning(request, f'"{article.title}": {warning}')
    article.save()
    record_revision(
        article, request.user,
        ArticleRevision.Action.PUBLISHED if article.status == Article.Status.PUBLISHED else ArticleRevision.Action.UNPUBLISHED,
    )
    return redirect('articles:manage_article_list')


@role_required(*EDITORIAL_ROLES)
@require_POST
def article_correction_add(request, slug):
    """Appends a correction/clarification/update note to an article and
    stamps its last_updated_at — readers see "Updated" plus the note."""
    article = get_object_or_404(Article, slug=slug)
    if article.status == Article.Status.PUBLISHED and not request.user.can_publish:
        raise PermissionDenied
    form = ArticleCorrectionForm(request.POST)
    if form.is_valid():
        correction = form.save(commit=False)
        correction.article = article
        correction.created_by = request.user
        correction.save()
        if article.status == Article.Status.PUBLISHED:
            Article.objects.filter(pk=article.pk).update(last_updated_at=correction.created_at)
        messages.success(request, f'{correction.get_kind_display()} added — it now shows on the article.')
    else:
        messages.error(request, 'Write the note before adding it.')
    return redirect(f"{reverse('articles:manage_article_update', args=[article.slug])}#corrections")


@role_required(*EDITORIAL_ROLES)
@require_POST
def article_correction_delete(request, pk):
    """Removes a note added by mistake (e.g. a typo in the note itself)."""
    correction = get_object_or_404(ArticleCorrection, pk=pk)
    if correction.article.status == Article.Status.PUBLISHED and not request.user.can_publish:
        raise PermissionDenied
    slug = correction.article.slug
    correction.delete()
    messages.success(request, 'Note removed.')
    return redirect(f"{reverse('articles:manage_article_update', args=[slug])}#corrections")


@role_required(*EDITORIAL_ROLES)
@require_POST
def article_note_add(request, slug):
    """Internal editorial note — for the team, never shown to readers."""
    article = get_object_or_404(Article, slug=slug)
    form = ArticleNoteForm(request.POST)
    if form.is_valid():
        note = form.save(commit=False)
        note.article = article
        note.author = request.user
        note.save()
        messages.success(request, 'Note added.')
    else:
        messages.error(request, 'Write the note before adding it.')
    return redirect(f"{reverse('articles:manage_article_update', args=[article.slug])}#notes")


@role_required(*EDITORIAL_ROLES)
@require_POST
def article_note_delete(request, pk):
    """Notes can be removed by whoever wrote them, or by senior staff."""
    note = get_object_or_404(ArticleNote, pk=pk)
    if note.author_id != request.user.pk and not request.user.is_senior_staff:
        raise PermissionDenied
    slug = note.article.slug
    note.delete()
    messages.success(request, 'Note removed.')
    return redirect(f"{reverse('articles:manage_article_update', args=[slug])}#notes")


@role_required(*EDITORIAL_ROLES)
def article_history(request, slug):
    """Revision history: every save, who made it and what they did, with a
    word-level comparison against the previous version (?compare=<pk>)."""
    article = get_object_or_404(Article, slug=slug)
    revisions = list(article.revisions.select_related('user'))
    selected = None
    changes = []
    compare_pk = request.GET.get('compare')
    if compare_pk:
        selected = next((r for r in revisions if str(r.pk) == compare_pk), None)
        if selected is None:
            raise Http404
    elif revisions:
        selected = revisions[0]
    if selected:
        index = revisions.index(selected)
        previous = revisions[index + 1] if index + 1 < len(revisions) else None
        changes = compare(previous, selected)
    return render(request, 'articles/manage/article_history.html', {
        'article': article, 'revisions': revisions, 'selected': selected, 'changes': changes,
    })


@role_required(*EDITORIAL_ROLES)
@require_POST
def article_revision_restore(request, pk):
    """Puts an earlier version's words back. On a live article this changes
    what readers see immediately (the button says so)."""
    revision = get_object_or_404(ArticleRevision, pk=pk)
    if revision.article.status in LIVE_OR_QUEUED and not request.user.can_publish:
        raise PermissionDenied
    article = restore_revision(revision, request.user)
    messages.success(request, f'Restored the version from {_format_local(revision.created_at)}.')
    return redirect('articles:manage_article_update', slug=article.slug)


@role_required(*EDITORIAL_ROLES)
@require_POST
def article_autosave(request):
    """Background autosave from the article editor (every ~20s while a draft
    has unsaved changes) — saves whatever's been filled in so far, using
    LenientArticleForm (nothing but a title needed). For a brand-new article this defaults status to
    Draft; for an article that already exists, status is left exactly as it
    was — autosaving edits to an already-published article must not
    silently unpublish it. Never *sets* Published — that only ever happens
    via the explicit Save & Publish button.
    """
    pk = request.POST.get('article_pk')
    instance = get_object_or_404(Article, pk=pk) if pk else None
    # Autosave only ever touches drafts: writing half-typed edits straight
    # into a live article would publish them. Published/archived articles
    # change only through the explicit Update button.
    if instance is not None and instance.status in LIVE_OR_QUEUED:
        return JsonResponse({'ok': False, 'errors': {'__all__': ['Autosave is off for published articles.']}}, status=409)
    # Same overwrite protection as a real save: a stale tab must not
    # silently replace someone else's newer changes in the background.
    token = request.POST.get('edit_token')
    if instance is not None and token and token != edit_token_for(instance):
        return JsonResponse({'ok': False, 'conflict': True, 'errors': {'__all__': [
            'Someone else saved this article after you opened it — autosave is paused. Reload to see their changes.',
        ]}}, status=409)
    if not request.POST.get('title', '').strip():
        return JsonResponse({'ok': False, 'errors': {'title': ['Add a title to start saving.']}}, status=400)

    form = LenientArticleForm(request.POST, request.FILES, instance=instance)
    if not form.is_valid():
        return JsonResponse({'ok': False, 'errors': form.errors}, status=400)

    article = form.save(commit=False)
    if instance is None:
        article.status = Article.Status.DRAFT
    # A blank slug is made from the headline by Article.save()
    # (articles/slugs.py) — no need to pre-fill it here.

    try:
        article.save()
        form.save_m2m()  # keyword_tags — see ArticleForm.save()'s commit=False contract
    except IntegrityError:
        return JsonResponse(
            {'ok': False, 'errors': {'__all__': ['Could not save — check the slug and DOI are unique.']}}, status=400,
        )

    record_revision(article, request.user, ArticleRevision.Action.AUTOSAVED)
    return JsonResponse({
        'ok': True, 'article_pk': article.pk, 'slug': article.slug, 'edit_token': edit_token_for(article),
        'created_authors': form.created_authors,
        'edit_url': reverse('articles:manage_article_update', kwargs={'slug': article.slug}),
    })


def _format_local(value) -> str:
    """"Sep 29, 2026 at 6:00 AM" in the site's time zone, for messages."""
    return date_format(timezone.localtime(value), 'M j, Y \\a\\t g:i A')


# action (the button's name="action" value) → (form class, new status).
# None keeps the current status. See ArticleFormMixin.
ARTICLE_ACTIONS = {
    'draft': ('DraftArticleForm', Article.Status.DRAFT),        # Save draft / Back to draft / Unpublish
    'save': ('DraftArticleForm', None),                         # Save (in review / ready — stays there)
    'review': ('DraftArticleForm', Article.Status.IN_REVIEW),   # Send for review
    'ready': ('PublishArticleForm', Article.Status.READY),      # Mark ready — must be publishable
    'schedule': ('ScheduleArticleForm', Article.Status.SCHEDULED),
    'publish': ('PublishArticleForm', Article.Status.PUBLISHED),  # Publish / Update live article
    'keep': ('PublishArticleForm', None),                       # Save an archived article
}
LIVE_OR_QUEUED = (Article.Status.PUBLISHED, Article.Status.SCHEDULED, Article.Status.ARCHIVED)
NOT_A_PUBLISHER = (
    'Only publishers can publish, schedule or change a live article. Send it for review or mark it ready — '
    'a publisher will take it from there.'
)


def _requires_publisher(action, previous) -> bool:
    """Actions that put something in front of readers (or take it away)."""
    if action in ('publish', 'schedule', 'keep'):
        return True
    return action == 'draft' and previous is not None and previous.status in LIVE_OR_QUEUED


def _revision_action(previous_status, action):
    """Which history entry a save produces, e.g. "publish" on an already
    live article is an Update, on anything else a first Publish."""
    Action = ArticleRevision.Action
    if action == 'publish':
        return Action.UPDATED if previous_status == Article.Status.PUBLISHED else Action.PUBLISHED
    if action == 'draft' and previous_status in LIVE_OR_QUEUED:
        return Action.UNPUBLISHED
    return {
        'review': Action.SUBMITTED, 'ready': Action.APPROVED, 'schedule': Action.SCHEDULED,
    }.get(action, Action.SAVED if previous_status else Action.CREATED)


class ArticleFormMixin:
    """Shared by create/update. The buttons (name="action") decide both the
    new status and how strictly the form is checked — there's no status
    dropdown that could disagree with the button the editor clicked (see
    ARTICLE_ACTIONS): a draft or a story in review needs only a title;
    "Mark ready", Publish and Schedule need everything a reader will see.

    Every save also records a revision (articles/revisions.py) and, when a
    story is assigned to or sent for review to another editor, emails them.
    Saves are refused if someone else saved the article since this editor
    opened it (the hidden edit_token), instead of silently overwriting.
    """

    def _action(self):
        action = self.request.POST.get('action')
        previous = getattr(self, '_previous', None)
        # "Save" never relaxes the checks on something live or queued.
        if action == 'save' and previous and previous.status in LIVE_OR_QUEUED:
            return 'keep'
        return action if action in ARTICLE_ACTIONS else None

    def get_form_class(self):
        action = self._action()
        if not action:
            return ArticleForm
        return {'DraftArticleForm': DraftArticleForm, 'PublishArticleForm': PublishArticleForm,
                'ScheduleArticleForm': ScheduleArticleForm}[ARTICLE_ACTIONS[action][0]]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['content_templates'] = {str(k): v for k, v in ARTICLE_TYPE_CONTENT_TEMPLATES.items()}
        my_author = Author.objects.filter(user=self.request.user, is_active=True).first()
        context['my_author_json'] = json.dumps(byline_utils.author_payload(my_author)) if my_author else ''
        context['author_search_url'] = reverse('articles:manage_author_search')
        context['correction_form'] = ArticleCorrectionForm()
        # Who holds the Hero now (HomeView picks the same way) — the form says
        # what choosing Hero for this story would do to it.
        current_hero = Article.objects.filter(
            status=Article.Status.PUBLISHED, homepage_section=Article.HomepageSection.HERO,
        ).order_by('-is_pinned', '-published_at', '-created_at')
        if getattr(self, 'object', None) is not None and self.object.pk:
            current_hero = current_hero.exclude(pk=self.object.pk)
        context['current_hero'] = current_hero.only('title', 'is_pinned', 'published_at').first()
        return context

    def get_success_url(self):
        return reverse('articles:manage_article_update', kwargs={'slug': self.object.slug})

    def form_valid(self, form):
        action = self._action()
        previous = getattr(self, '_previous', None)
        previous_status = previous.status if previous else None

        if _requires_publisher(action, previous) and not self.request.user.can_publish:
            form.add_error(None, NOT_A_PUBLISHER)
            return self.form_invalid(form)

        if previous is not None:
            token = form.cleaned_data.get('edit_token')
            if token and token != edit_token_for(previous):
                latest = previous.revisions.select_related('user').first()
                who = (latest.user.get_full_name() or latest.user.email) if latest and latest.user else 'Someone'
                when = _format_local(previous.updated_at)
                form.add_error(None, (
                    f'{who} saved changes to this article at {when}, after you opened it. '
                    'Your changes were NOT saved, to avoid overwriting theirs. Copy anything you need, then reload the page.'
                ))
                return self.form_invalid(form)

        new_status = ARTICLE_ACTIONS[action][1] if action else None
        if new_status:
            form.instance.status = new_status
        if action == 'publish' and previous_status == Article.Status.PUBLISHED:
            form.instance.last_updated_at = timezone.now()
        if action == 'schedule':
            form.instance.published_at = form.cleaned_data['schedule_at']
        breaking = form.cleaned_data.get('breaking_hours') if self.request.user.can_publish else ''
        if breaking == 'off':
            form.instance.breaking_until = None
        elif breaking:
            form.instance.breaking_until = timezone.now() + datetime.timedelta(hours=int(breaking))

        response = super().form_valid(form)
        record_revision(self.object, self.request.user, _revision_action(previous_status, action))
        self._notify_assignee(previous, action)
        if action == 'ready':
            self._notify_publishers_ready()
        messages.success(self.request, f'"{self.object.title}" {self._message(previous_status, action, form)}.')
        if action in ('publish', 'ready', 'schedule'):
            # Not a block: the story can still go out, but the editor sees
            # what stops a reader checking its sources (articles/citations.py).
            for warning in source_warnings(self.object):
                messages.warning(self.request, warning)
        return response

    def _message(self, previous_status, action, form):
        was_live = previous_status == Article.Status.PUBLISHED
        if action == 'publish':
            return 'updated — the live article now shows your changes' if was_live else 'published'
        if action == 'schedule':
            return f'scheduled for {_format_local(form.cleaned_data["schedule_at"])}'
        if action == 'review':
            assignee = self.object.assigned_to
            return f'sent for review{f" to {assignee.get_full_name() or assignee.email}" if assignee else ""}'
        if action == 'ready':
            return 'marked ready to publish'
        if action == 'draft':
            if was_live:
                return 'unpublished and moved back to draft'
            if previous_status == Article.Status.SCHEDULED:
                return 'unscheduled and moved back to draft'
            if previous_status in (Article.Status.IN_REVIEW, Article.Status.READY):
                return 'moved back to draft'
            return 'saved as a draft' if previous_status is None else 'draft saved'
        return 'saved'

    def _notify_assignee(self, previous, action):
        """Email the assigned editor when a story is newly assigned to them
        or sent to them for review — never for their own actions."""
        assignee = self.object.assigned_to
        if not assignee or assignee == self.request.user or not assignee.email:
            return
        newly_assigned = previous is None or previous.assigned_to_id != assignee.pk
        if not (newly_assigned or action == 'review'):
            return
        send_templated_email(
            subject=f'{"Review requested" if action == "review" else "Assigned to you"}: {self.object.title}',
            template='articles/email/assigned',
            context={
                'article': self.object, 'assignee': assignee, 'by': self.request.user,
                'for_review': action == 'review',
                'edit_url': f"{settings.SITE_BASE_URL}{reverse('articles:manage_article_update', args=[self.object.slug])}",
            },
            recipient_list=[assignee.email],
        )

    def _notify_publishers_ready(self):
        """A story marked ready is waiting on a publisher — tell them (except
        whoever marked it, who can publish it themselves if they're one)."""
        publishers = [
            user for user in User.objects.filter(is_active=True, role__in=User.EDITORIAL_ROLES).exclude(pk=self.request.user.pk)
            if user.can_publish and user.email
        ]
        if not publishers:
            return
        send_templated_email(
            subject=f'Ready to publish: {self.object.title}',
            template='articles/email/ready_to_publish',
            context={
                'article': self.object, 'by': self.request.user,
                'edit_url': f"{settings.SITE_BASE_URL}{reverse('articles:manage_article_update', args=[self.object.slug])}",
            },
            recipient_list=[user.email for user in publishers],
        )

    def form_invalid(self, form):
        action = self._action()
        if not form.non_field_errors():
            if action in ('draft', 'save', 'review'):
                messages.error(self.request, 'Not saved — a title is required.')
            else:
                messages.error(self.request, 'Not saved yet — fix the highlighted fields below.')
        return super().form_invalid(form)


@method_decorator(role_required(*EDITORIAL_ROLES), name='dispatch')
class ArticleCreateView(ArticleFormMixin, CreateView):
    model = Article
    form_class = ArticleForm
    template_name = 'articles/manage/article_form.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['is_create'] = True
        return context


@method_decorator(role_required(*EDITORIAL_ROLES), name='dispatch')
class ArticleUpdateView(ArticleFormMixin, UpdateView):
    model = Article
    form_class = ArticleForm
    template_name = 'articles/manage/article_form.html'
    slug_field = 'slug'
    slug_url_kwarg = 'slug'

    def post(self, request, *args, **kwargs):
        # The article as saved before this request — for the status the
        # buttons move it from, the conflict check, and assignee changes.
        self._previous = self.get_object()
        return super().post(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['is_create'] = False
        # The slug as saved — the form's instance may hold a half-edited or
        # blank one when the form is shown again with errors.
        context['saved_slug'] = (getattr(self, '_previous', None) or self.object).slug
        context['note_form'] = ArticleNoteForm()
        context['notes'] = self.object.notes.select_related('author')
        context['revision_count'] = self.object.revisions.count()
        # Shown beside the References field every time the article is open,
        # not just once after a save: older articles never saw it otherwise.
        context['source_warnings'] = source_warnings(getattr(self, '_previous', None) or self.object)
        return context


@role_required(*EDITORIAL_ROLES)
def article_manage_authors(request, slug):
    """Old separate byline page — authors are now edited in the article
    form's own Authors box (articles/bylines.py). Kept as a redirect so old
    links and bookmarks still land somewhere useful."""
    article = get_object_or_404(Article, slug=slug)
    return redirect(f"{reverse('articles:manage_article_update', args=[article.slug])}#authors")


@role_required(*EDITORIAL_ROLES)
def author_search(request):
    """Authors box lookup: active author profiles matching ?q=."""
    return JsonResponse({'results': byline_utils.search(request.GET.get('q', ''))})


@method_decorator(role_required(*EDITORIAL_ROLES), name='dispatch')
class ArticleDeleteView(DeleteView):
    model = Article
    template_name = 'articles/manage/article_confirm_delete.html'
    slug_field = 'slug'
    slug_url_kwarg = 'slug'
    success_url = reverse_lazy('articles:manage_article_list')

    def dispatch(self, request, *args, **kwargs):
        # Deleting a live or queued article takes it off the site — a publishing decision.
        article = self.get_object()
        if article.status in LIVE_OR_QUEUED and request.user.is_authenticated and not request.user.can_publish:
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        try:
            response = super().form_valid(form)
        except ProtectedError:  # Payment.article: receipts keep what was paid for
            messages.error(self.request, f'"{self.object.title}" has payments on record, so it can\'t be deleted. Archive it instead.')
            return redirect(self.success_url)
        messages.success(self.request, f'"{self.object.title}" deleted.')
        return response


@role_required(*EDITORIAL_ROLES)
@require_POST
def article_preview(request):
    """Render in-progress form data through the real article_detail.html
    template — without saving anything — so an editor sees exactly what the
    published page will look like, D3 charts and all.
    """
    # When previewing an edit, bind the form to its existing instance — otherwise
    # the slug/DOI uniqueness validators reject the article's own current values
    # as duplicates of themselves.
    source_pk = request.POST.get('preview_source_pk')
    source = Article.objects.filter(pk=source_pk).first() if source_pk else None

    form = ArticleForm(request.POST, request.FILES, instance=source)
    if not form.is_valid():
        return render(request, 'articles/manage/article_preview_error.html', {'form': form}, status=400)

    article = form.save(commit=False)

    # The Authors box's current (unsaved) list; nothing is created for a
    # preview. Without it in the POST, fall back to the saved bylines.
    article_authors = []
    if form.cleaned_data.get('bylines') is not None:
        article_authors = byline_utils.preview_bylines(form.cleaned_data['bylines'])
    elif source:
        article_authors = list(source.articleauthor_set.select_related('author__user').order_by('order'))

    context = {
        'article': article,
        'article_authors': article_authors,
        'featured_author': next(
            (aa for aa in article_authors if aa.is_corresponding), article_authors[0] if article_authors else None,
        ),
        # Previewing is already gated to editorial staff (role_required above),
        # so the preview always shows full text regardless of access_type.
        'show_full_text': True,
        'preview_mode': True,
        # Same rule as the live page (related_articles_for) — editor picks
        # first, else text similarity — but from the form's unsaved picks,
        # text and keywords, so the preview matches what saving would show.
        'related_articles': (
            [a for a in form.cleaned_data.get('related_articles', []) if a.pk != article.pk][:RELATED_ARTICLES_LIMIT]
            or [
                related for related, _score in similar_articles(
                    article, limit=RELATED_ARTICLES_LIMIT,
                    keyword_names=[kw.name for kw in form.cleaned_data.get('keywords', [])],
                )
            ]
        ),
        # article.keyword_tags can't be queried — this instance is never
        # saved (see the view's docstring), so it has no pk. Pulled straight
        # from cleaned_data instead of the unsaved instance's M2M.
        'keyword_list': form.cleaned_data.get('keywords', []),
    }
    _html_with_ids, _toc_entries = extract_toc(linkify_citations(article.html_content))
    context['toc_entries'] = _toc_entries if len(_toc_entries) > MIN_HEADINGS_FOR_TOC else []
    _html_with_ids, context['glossary_definitions'] = _mark_glossary_terms(
        _html_with_ids, enabled=article.glossary_marking)
    context['content_blocks'] = build_content_blocks(_html_with_ids)
    if article.references:
        context['references_list'] = [
            line.strip() for line in article.references.strip().splitlines() if line.strip()
        ]
    return render(request, 'articles/article_detail.html', context)
