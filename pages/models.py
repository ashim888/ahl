import re
from html import unescape

from django.conf import settings
from django.core.cache import cache
from django.db import models
from django.urls import reverse

from articles.sanitize import sanitize_page_html


# Something a reader would see even with no text: a picture, video, embed or rule.
VISIBLE_TAG_RE = re.compile(r'<(img|iframe|video|audio|object|embed|svg|hr)\b', re.IGNORECASE)
TAG_RE = re.compile(r'<[^>]+>')


def is_blank_html(html: str) -> bool:
    """True for text the editor leaves behind when a box is emptied —
    '<p>&nbsp;</p>', '<p><br></p>', bare whitespace — which a reader would
    see as an empty page."""
    if not html:
        return True
    if VISIBLE_TAG_RE.search(html):
        return False
    return not unescape(TAG_RE.sub('', html)).replace('\xa0', ' ').strip()


class SitePage(models.Model):
    """The site's standing pages readers and payment providers expect —
    Terms, Privacy, Refund policy, Cookie policy — plus the FAQ. One row each (seeded by migration as
    unpublished drafts); senior staff edit them at /manage/pages/. A page
    that isn't published is a 404 to the public and isn't linked anywhere.
    """

    class Slug(models.TextChoices):
        TERMS = 'terms', 'Terms of use'
        PRIVACY = 'privacy', 'Privacy policy'
        REFUNDS = 'refund-policy', 'Refund policy'
        FAQ = 'faq', 'Frequently asked questions'
        COOKIES = 'cookie-policy', 'Cookie policy'

    slug = models.SlugField(max_length=50, unique=True, choices=Slug.choices)
    title = models.CharField(max_length=200)
    body = models.TextField(blank=True)
    is_published = models.BooleanField(
        default=False, help_text='Untick to take the page down. Unpublished pages are 404 to readers and not linked.',
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )

    class Meta:
        ordering = ['slug']

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse({
            self.Slug.TERMS: 'pages:terms', self.Slug.PRIVACY: 'pages:privacy', self.Slug.REFUNDS: 'pages:refunds',
            self.Slug.FAQ: 'pages:faq', self.Slug.COOKIES: 'pages:cookies',
        }[self.slug])

    def save(self, *args, **kwargs):
        # Article allow-list minus scripts — these pages never need code.
        for field in ('body', 'body_en', 'body_ne'):
            if getattr(self, field, None):
                setattr(self, field, sanitize_page_html(getattr(self, field)))
        # A translation that only *looks* empty ('<p>&nbsp;</p>' from the
        # editor) is stored as truly empty, so the page falls back to English
        # instead of showing readers a blank page.
        for field in ('body_ne', 'title_ne'):
            if getattr(self, field, None) and is_blank_html(getattr(self, field)):
                setattr(self, field, '')
        super().save(*args, **kwargs)
        cache.delete(PUBLISHED_CACHE_KEY)


PUBLISHED_CACHE_KEY = 'pages:published'


def published_pages():
    """Published pages in a fixed order, for the footer and checkout — on
    every page view, so cached (cleared by SitePage.save)."""
    def load():
        order = [choice for choice, _ in SitePage.Slug.choices]
        pages = {page.slug: page for page in SitePage.objects.filter(is_published=True)}
        return [pages[slug] for slug in order if slug in pages]

    return cache.get_or_set(PUBLISHED_CACHE_KEY, load, 600)
