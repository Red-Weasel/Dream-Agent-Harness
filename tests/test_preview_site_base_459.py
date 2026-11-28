"""DREAM-459: a saved copy of a live page renders in the preview from its own site.

The owner, 2026-11-15, saw a saved web page open in the preview as a bare logo under a yellow banner
("could not be inlined: site.css (missing) ..."): [feedback]. The page kept
its CSS, scripts and images on its own site as RELATIVE URLs, and -- having no <base> -- they had nothing
to resolve against, so they showed as missing local files. When the page declares its own public-https
origin (a <base>, a canonical link, or og:url), the frame is given that base and loads them from the site,
as a real browser does. Internet is on (https only); the sandbox is unchanged.
"""
from __future__ import annotations

from pathlib import Path

from dream.gui import bundle as assets

MISSING = Path("/tmp/dream-459-not-a-real-dir")      # no files on disk: the saved page's assets live on its site


def prepare(html: str) -> str:
    return assets.prepare_studio_media(MISSING / "page.html", html)


def test_canonical_gives_the_frame_the_pages_own_origin():
    html = ('<!doctype html><html><head>'
            '<link rel="canonical" href="https://example.com/">'
            '<meta property="og:url" content="https://example.com/">'
            '<link rel="stylesheet" href="assets/site/site.css?v=1">'
            '</head><body><img src="assets/brand-64.png"><script src="assets/api.js"></script></body></html>')
    out = prepare(html)
    # The frame is told where the page came from, so its relative assets resolve to the live site.
    assert '<base href="https://example.com/"' in out
    # Those assets are left as the URLs the page wrote -- the frame fetches them, they are not inlined.
    assert 'href="assets/site/site.css?v=1"' in out
    assert 'src="assets/brand-64.png"' in out
    assert 'src="assets/api.js"' in out
    # And no "missing / could not be inlined" banner: they are not missing, they are on the site.
    assert "could not be inlined" not in out
    assert assets.NOTICE_ID not in out


def test_explicit_https_base_is_honoured_without_a_second_one():
    html = ('<!doctype html><html><head><base href="https://site.example/app/">'
            '<link rel="stylesheet" href="s.css"></head><body><img src="a.png"></body></html>')
    out = prepare(html)
    assert out.count("<base") == 1 and 'href="https://site.example/app/"' in out
    assert 'href="s.css"' in out and 'src="a.png"' in out
    assert "could not be inlined" not in out


def test_no_origin_declared_keeps_the_old_missing_notice():
    # A page with no <base>, canonical or og:url: a missing relative asset is still reported, as before.
    html = '<!doctype html><html><head><link rel="stylesheet" href="assets/x.css"></head><body>hi</body></html>'
    out = prepare(html)
    assert "<base" not in out
    assert "could not be inlined" in out and "x.css" in out


def test_http_or_relative_base_is_left_alone():
    # An http base is the page's own choice (and the frame has no http anyway): do not override from canonical.
    html = ('<!doctype html><html><head><base href="http://localhost:8000/">'
            '<link rel="canonical" href="https://elsewhere.example/">'
            '<link rel="stylesheet" href="assets/x.css"></head><body>hi</body></html>')
    out = prepare(html)
    # The explicit http base stands; canonical did not become a second (https) base, and remote mode
    # was not entered, so the local asset is still reported missing as before.
    assert out.count("<base") == 1 and 'href="http://localhost:8000/"' in out
    assert 'href="https://elsewhere.example/" rel="canonical"' in out or 'rel="canonical" href="https://elsewhere.example/"' in out
    assert "could not be inlined" in out and "x.css" in out


def test_a_normal_local_page_is_unchanged(tmp_path):
    # No origin tags, real local files: they inline exactly as before; the fix is inert here.
    folder = tmp_path / "site"
    folder.mkdir()
    (folder / "style.css").write_text("body{color:red}")
    page = folder / "index.html"
    page.write_text('<!doctype html><html><head><link rel="stylesheet" href="style.css"></head><body>x</body></html>')
    out = assets.prepare_studio_media(page, page.read_text())
    assert "<base" not in out
    assert "<style>body{color:red}</style>" in out      # inlined, not left as a URL
