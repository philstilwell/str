from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from openai import APIConnectionError, APITimeoutError, InternalServerError, RateLimitError

import str_workflow.critique_batch as critique_batch
from str_workflow.critique_batch import (
    RETRYABLE_OPENAI_ERRORS,
    build_parser,
    compact_source_label,
    missing_critique_episode_dirs,
    normalize_display_latex,
    normalize_evidence_test_text,
    quote_chunk,
    request_with_retries,
    retry_after_seconds,
)
from str_workflow.site import (
    build_parser as build_site_parser,
    episode_nav_for,
    episode_records,
    refresh_episode_navigation,
    refresh_homepage,
)


BUILD_SITE_SEO_SPEC = importlib.util.spec_from_file_location("build_site_seo", Path("tools/build_site_seo.py"))
assert BUILD_SITE_SEO_SPEC and BUILD_SITE_SEO_SPEC.loader
build_site_seo = importlib.util.module_from_spec(BUILD_SITE_SEO_SPEC)
BUILD_SITE_SEO_SPEC.loader.exec_module(build_site_seo)


def write_episode(
    root: Path,
    slug: str,
    status: str,
    pub_date: str,
    with_transcript: bool = True,
) -> Path:
    episode_dir = root / "show" / "episodes" / slug
    episode_dir.mkdir(parents=True)
    (episode_dir / "metadata.json").write_text(
        json.dumps(
            {
                "slug": slug,
                "title": slug.replace("-", " ").title(),
                "pub_date": pub_date,
                "transcript": {"status": status},
            }
        ),
        encoding="utf-8",
    )
    if with_transcript:
        (episode_dir / "transcript.md").write_text("A complete transcript.", encoding="utf-8")
    return episode_dir


def test_missing_critique_discovery_requires_ready_transcript_and_absent_page(tmp_path):
    corpus = tmp_path / "corpus"
    docs = tmp_path / "docs" / "episodes"
    older = write_episode(corpus, "2026-07-07-older", "generated_asr", "2026-07-07")
    write_episode(corpus, "2026-07-08-pending", "pending_asr", "2026-07-08")
    write_episode(corpus, "2026-07-09-no-file", "found_official", "2026-07-09", with_transcript=False)
    existing = write_episode(corpus, "2026-07-10-existing", "found_official", "2026-07-10")
    existing_page = docs / existing.name / "index.html"
    existing_page.parent.mkdir(parents=True)
    existing_page.write_text("already public", encoding="utf-8")

    assert missing_critique_episode_dirs(corpus, docs) == [older]


def test_quote_chunk_accepts_only_exact_contiguous_four_to_fifteen_word_quotes():
    chunks = [
        {
            "start_seconds": 0,
            "end_seconds": 60,
            "text": "Faith is not opposed to knowledge, although people often confuse the two.",
        }
    ]

    assert quote_chunk(chunks, "Faith is not opposed to knowledge") == chunks[0]
    assert quote_chunk(chunks, "Faith opposed to knowledge") is None
    assert quote_chunk(chunks, "opposed to knowledge") is None


def test_compact_source_label_removes_catalog_prefix_and_uses_word_boundary():
    title = "#46 ✓ Consider: Why can we not simply ascribe everything we cannot explain to a God or the supernatural?"

    assert compact_source_label(title, limit=60) == "Why can we not simply ascribe everything we cannot explain…"


def test_normalize_evidence_test_text_removes_banned_confidence_opener():
    normalized = normalize_evidence_test_text(
        "Confidence would rise if the episode supplied independently checkable evidence "
        "that the obligation claim follows from the transcript's moral premise rather than from assumed theology alone."
    )

    assert "Confidence would rise if" not in normalized
    assert normalized.startswith("The claim would earn stronger confidence only if")
    assert "independently checkable evidence" in normalized


def test_normalize_display_latex_wraps_common_model_output_variants():
    body = r"P \not\Rightarrow Q"
    variants = (
        body,
        f"${body}$",
        f"$${body}$$",
        f"\\({body}\\)",
        f"\\[{body}\\]",
        f"```latex\n{body}\n```",
    )

    for value in variants:
        assert normalize_display_latex(value) == f"\\[\n{body}\n\\]"


def test_openai_request_retries_transient_failure_and_honors_server_delay(monkeypatch):
    class RetryableError(Exception):
        body = {"retry_after": 60}

    outcomes = iter([RetryableError("temporary failure"), "success"])
    sleeps: list[float] = []
    monkeypatch.setattr(critique_batch, "RETRYABLE_OPENAI_ERRORS", (RetryableError,))

    def request():
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    result = request_with_retries(
        request,
        max_attempts=3,
        base_delay_seconds=5,
        sleep=sleeps.append,
        jitter=lambda _start, _end: 0,
    )

    assert result == "success"
    assert sleeps == [60]


def test_openai_request_stops_after_bounded_attempts(monkeypatch):
    class RetryableError(Exception):
        pass

    attempts = 0
    sleeps: list[float] = []
    monkeypatch.setattr(critique_batch, "RETRYABLE_OPENAI_ERRORS", (RetryableError,))

    def always_fails():
        nonlocal attempts
        attempts += 1
        raise RetryableError("still unavailable")

    with pytest.raises(RetryableError):
        request_with_retries(
            always_fails,
            max_attempts=3,
            base_delay_seconds=2,
            sleep=sleeps.append,
            jitter=lambda _start, _end: 0,
        )

    assert attempts == 3
    assert sleeps == [2, 4]


def test_openai_retry_policy_covers_observed_transient_sdk_errors():
    assert critique_batch.DEFAULT_REQUEST_MAX_ATTEMPTS == 5
    assert APIConnectionError in RETRYABLE_OPENAI_ERRORS
    assert APITimeoutError in RETRYABLE_OPENAI_ERRORS
    assert InternalServerError in RETRYABLE_OPENAI_ERRORS
    assert RateLimitError in RETRYABLE_OPENAI_ERRORS
    assert retry_after_seconds(Exception("no metadata")) is None


def test_episode_navigation_links_older_and_newer_critiques():
    records = [
        {"slug": "older", "title": "Older"},
        {"slug": "current", "title": "Current"},
        {"slug": "newer", "title": "Newer"},
    ]

    assert episode_nav_for("current", records) == {
        "previous": {"title": "Older", "url": "../older/"},
        "next": {"title": "Newer", "url": "../newer/"},
    }
    assert episode_nav_for("newer", records)["next"] is None


def test_refresh_episode_navigation_accepts_compacted_attribute_order(tmp_path):
    docs = tmp_path / "docs" / "episodes"
    records = [
        {"slug": "older", "title": "Older", "pub_date": "2026-07-01"},
        {"slug": "current", "title": "Current", "pub_date": "2026-07-08"},
        {"slug": "newer", "title": "Newer", "pub_date": "2026-07-15"},
    ]
    for item in records:
        page = docs / item["slug"] / "index.html"
        page.parent.mkdir(parents=True)
        page.write_text(
            '<article><nav aria-label="Adjacent episode critiques" class="episode-nav-band">'
            '<span aria-disabled="true">Previous</span>'
            '</nav><header class="article-header"><h1>Current</h1></header></article>',
            encoding="utf-8",
        )

    assert refresh_episode_navigation({"stand-to-reason": records}, docs) == 3
    updated = (docs / "current" / "index.html").read_text(encoding="utf-8")
    assert 'href="../older/"' in updated
    assert 'href="../newer/"' in updated


def test_seo_head_replacement_accepts_compacted_methodology_head():
    compact = (
        '<!doctype html><html><head><meta charset="utf-8"><title>Methodology | OnReason</title>'
        '<meta name="description" content="old"><script type="application/ld+json">{}</script>'
        '<link rel="icon" href="../assets/favicon.svg" type="image/svg+xml"></head></html>'
    )

    updated, replacements = build_site_seo.SEO_HEAD_RE.subn("SEO\n    ", compact, count=1)

    assert replacements == 1
    assert 'meta name="description" content="old"' not in updated
    assert '<link rel="icon" href="../assets/favicon.svg"' in updated


def test_episode_records_preserve_public_pages_without_retained_metadata(tmp_path):
    corpus = tmp_path / "corpus"
    docs = tmp_path / "docs" / "episodes"
    page = docs / "2026-05-01-legacy" / "index.html"
    page.parent.mkdir(parents=True)
    page.write_text(
        '''<header class="article-header"><h1>Legacy Episode</h1></header>
        <dl class="meta-list"><div><dt>Episode source</dt><dd>
        <a href="https://strweekly.podbean.com/e/legacy/">Stand to Reason Weekly Podcast / Podbean</a>
        </dd></div></dl>''',
        encoding="utf-8",
    )

    records = episode_records(corpus, docs)

    assert records["stand-to-reason"][0]["slug"] == "2026-05-01-legacy"
    assert records["stand-to-reason"][0]["title"] == "Legacy Episode"


def test_homepage_refresh_preserves_existing_card_copy(tmp_path):
    docs = tmp_path / "docs" / "episodes"
    homepage = docs.parent / "index.html"
    existing_slug = "2026-07-01-existing"
    new_slug = "2026-07-08-new"
    for slug, lede in ((existing_slug, "Existing lede."), (new_slug, "New lede.")):
        page = docs / slug / "index.html"
        page.parent.mkdir(parents=True)
        page.write_text(f'<header class="article-header"><p class="lede">{lede}</p></header>', encoding="utf-8")
    homepage.write_text(
        f'''<section class="episode-list compact-list" aria-label="Greg Koukl episode critiques">
            <article class="episode-card">
              <p>Hand-curated existing summary.</p>
              <a href="./episodes/{existing_slug}/">Read critique</a>
            </article>
          </section>''',
        encoding="utf-8",
    )
    records = {
        "stand-to-reason": [
            {"slug": existing_slug, "title": "Existing", "pub_date": "2026-07-01"},
            {"slug": new_slug, "title": "New", "pub_date": "2026-07-08"},
        ]
    }

    assert refresh_homepage(records, docs)
    updated = homepage.read_text(encoding="utf-8")
    assert "Hand-curated existing summary." in updated
    assert "New lede." in updated


def test_homepage_refresh_adds_calendar_period_archive(tmp_path):
    docs = tmp_path / "docs" / "episodes"
    homepage = docs.parent / "index.html"
    records = {"stand-to-reason": []}
    dates = [
        "2026-03-01",
        "2026-03-15",
        "2026-04-01",
        "2026-05-01",
        "2026-06-01",
        "2026-07-01",
        "2026-07-15",
        "2026-08-01",
        "2026-09-01",
        "2026-09-02",
        "2026-09-03",
        "2026-09-04",
        "2026-09-05",
    ]
    for index, pub_date in enumerate(dates, start=1):
        slug = f"{pub_date}-episode"
        page = docs / slug / "index.html"
        page.parent.mkdir(parents=True)
        page.write_text(
            f'<header class="article-header"><p class="lede">Episode {index} lede.</p></header>',
            encoding="utf-8",
        )
        records["stand-to-reason"].append(
            {
                "slug": slug,
                "title": f"Episode {index}",
                "pub_date": pub_date,
                "podcast": {"id": "stand-to-reason"},
            }
        )
    homepage.write_text(
        '''<main>
          <section class="episode-list compact-list" aria-label="Greg Koukl episode critiques">
          </section>
          <!-- archive:start -->
          <!-- archive:end -->
        </main>''',
        encoding="utf-8",
    )

    assert refresh_homepage(records, docs)
    soup = BeautifulSoup(homepage.read_text(encoding="utf-8"), "html.parser")
    archive = soup.select_one(".archive-section")
    pages = archive.select("[data-archive-page]")

    assert archive.select_one("details.archive-accordion")
    assert len(archive.select(".archive-item")) == 8
    assert len(pages) == 3
    assert [len(page.select(".archive-item")) for page in pages] == [3, 2, 3]
    assert pages[1].has_attr("hidden")
    assert pages[2].has_attr("hidden")
    assert [button.get_text(" ", strip=True) for button in archive.select("[data-archive-target]")] == [
        "Jul-Aug 2026",
        "May-Jun 2026",
        "Mar-Apr 2026",
    ]


def test_critique_workflow_follows_successful_ingest_with_scheduled_recovery_sweep():
    ingest = Path(".github/workflows/ingest.yml").read_text(encoding="utf-8")
    critiques = Path(".github/workflows/critiques.yml").read_text(encoding="utf-8")
    recovery = Path(".github/workflows/recover-startup-failures.yml").read_text(encoding="utf-8")
    ingest_name = ingest.splitlines()[0].removeprefix("name: ")
    critique_name = critiques.splitlines()[0].removeprefix("name: ")

    assert 'cron: "15 14 * * *"' in ingest
    assert "9:15 EST / 10:15 EDT" in ingest
    assert f'workflows: ["{ingest_name}"]' in critiques
    assert f"      - {critique_name}" in recovery.splitlines()
    assert "types: [completed]" in critiques
    assert "branches: [main]" in critiques
    assert "github.event.workflow_run.conclusion == 'success'" in critiques
    assert 'cron: "15 16 * * *"' in critiques
    assert "11:15 EST / 12:15 EDT" in critiques
    assert "python -m str_workflow.critique_batch" in critiques
    assert "--skip-site-refresh" in critiques
    assert "actions/upload-artifact@v7" in critiques
    assert "actions/upload-artifact@v4" not in critiques
    assert "actions/setup-python@v6" not in critiques
    assert "critique-generation-recovery-${{ github.run_id }}" in critiques
    assert "python -m str_workflow.site" in critiques
    assert "python tools/build_site_seo.py" in critiques
    assert "run: pytest" in critiques
    assert "git add docs" in critiques


def test_critique_batch_can_render_pages_without_site_refresh():
    args = build_parser().parse_args(["--skip-site-refresh"])

    assert args.skip_site_refresh is True


def test_site_refresh_has_cli_arguments():
    args = build_site_parser().parse_args(["--corpus-dir", "corpus/podcasts", "--docs-dir", "docs/episodes"])

    assert args.corpus_dir == Path("corpus/podcasts")
    assert args.docs_dir == Path("docs/episodes")
