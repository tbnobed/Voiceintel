"""
Insights service — runs on an hourly schedule and stores the latest AI-generated
analytics summary in the `analytics_insights` table.

The route layer just reads the most recent row; no model calls happen on a
user request, so the page loads instantly regardless of Ollama state.
"""
import os
import re
import time
import logging
from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import func, desc

from app import db
from app.models.voicemail import (
    Voicemail, Transcript, Insight, Category, AnalyticsInsight,
)

logger = logging.getLogger(__name__)

# Words filtered from "top keywords" — kept in sync with routes/main.py.
# Imported lazily inside _build_prompt() to avoid a circular import.


_SOURCE_NOUNS = {
    "all":   "voicemails and call recordings",
    "email": "voicemails",
    "sftp":  "call recordings",
}


def _build_prompt(time_range: str = "7d", source: str = "all") -> tuple[str | None, str | None]:
    """
    Aggregate analytics data for ONE Analytics filter (time range + source)
    and build the Phi-3 prompt. Every number and excerpt the model sees comes
    from that period only, so the narrative matches the page around it.
    Returns (prompt, no_data_message).
    """
    from app.routes.main import (  # local import to avoid cycle
        _filter_keywords, _parse_time_range, _source_filter, _apply_time_range,
    )

    _key, _label, period_desc, cutoff_utc = _parse_time_range(time_range)
    noun = _SOURCE_NOUNS.get(source, _SOURCE_NOUNS["all"])

    # Exclude soft-deleted voicemails from every aggregate the AI summarises.
    def scoped(q):
        q = q.filter(Voicemail.deleted_at.is_(None))
        return _apply_time_range(_source_filter(q, source), cutoff_utc)

    total = scoped(Voicemail.query).count()
    if total == 0:
        return None, f"No {noun} in this period ({period_desc.lower()})."

    urgent_count = scoped(Voicemail.query.filter(Voicemail.is_urgent == True)).count()

    sentiment_rows = scoped(
        db.session.query(Insight.sentiment, func.count(Insight.id))
        .join(Voicemail, Voicemail.id == Insight.voicemail_id)
    ).group_by(Insight.sentiment).all()
    sentiment_dist = {s or "neutral": c for s, c in sentiment_rows}

    cat_rows = scoped(
        db.session.query(Category.name, func.count(Voicemail.id))
        .join(Voicemail, Voicemail.category_id == Category.id)
    ).group_by(Category.name).order_by(func.count(Voicemail.id).desc()).limit(5).all()

    all_kw: list = []
    kw_q = scoped(
        db.session.query(Insight)
        .join(Voicemail, Voicemail.id == Insight.voicemail_id)
        .filter(Insight.keywords.isnot(None))
    ).order_by(desc(Voicemail.received_at)).limit(200)
    for ins in kw_q.all():
        if ins.keywords:
            all_kw.extend(_filter_keywords(ins.keywords))
    top_kw = [w for w, _ in Counter(all_kw).most_common(15)]

    recent_vms = scoped(
        Voicemail.query
        .join(Transcript, Voicemail.id == Transcript.voicemail_id)
        .filter(Transcript.text.isnot(None))
    ).order_by(desc(Voicemail.received_at)).limit(12).all()
    snippets = [
        f'- "{vm.transcript.text[:250]}"'
        for vm in recent_vms
        if vm.transcript and vm.transcript.text
    ]

    data_block = (
        f"Period: {period_desc}\n"
        f"Total {noun} in this period: {total}\n"
        f"Urgent: {urgent_count} ({round(urgent_count / total * 100)}%)\n"
        f"Sentiment breakdown: {dict(sentiment_dist)}\n"
        f"Top categories: {[f'{n} ({c})' for n, c in cat_rows]}\n"
        f"Top keywords: {top_kw}\n\n"
        f"Recent transcript excerpts (themes only — do not quote):\n"
        + "\n".join(snippets)
    )

    prompt = (
        "<|user|>\n"
        f"You are a call-center analyst. The data below covers ONLY {noun} "
        f"from this period: {period_desc.lower()}. Describe only this period; "
        "do not mention or guess about any other time span, and use the "
        "numbers exactly as given. Write a concise analysis in exactly 4 short "
        "paragraphs with these headings:\n\n"
        "**Volume & Trends** — summarise volume and any notable patterns in this period.\n"
        "**Caller Sentiment & Urgency** — describe the emotional tone and urgency level.\n"
        "**Key Themes** — identify the most common topics callers raise.\n"
        "**Recommendations** — give 2-3 concrete, actionable suggestions.\n\n"
        "Be specific and data-driven. Keep each paragraph to 2-3 sentences.\n\n"
        f"{data_block}\n<|end|>\n<|assistant|>"
    )
    return prompt, None


# Headings the model is instructed to use, in order. Used by _trim_repeats()
# below to detect when the model has restarted the analysis and looped.
_SECTION_HEADINGS = (
    "Volume & Trends",
    "Caller Sentiment & Urgency",
    "Key Themes",
    "Recommendations",
)


def _trim_repeats(text: str) -> str:
    """
    Phi-3 mini sometimes ignores its 4-paragraph instruction and just keeps
    writing — repeating the entire analysis 2-3 times until it hits max_tokens.
    Detect that by finding the SECOND occurrence of the first heading
    ("Volume & Trends") and chopping everything from there onward.

    Matches the heading whether the model renders it as **Volume & Trends**,
    Volume & Trends:, or plain Volume & Trends.
    """
    if not text:
        return text

    # Find every occurrence of the first heading. Use a tolerant regex so we
    # catch optional bold markers and trailing punctuation/colons.
    first_heading = re.escape(_SECTION_HEADINGS[0])
    pattern = re.compile(
        r"(?:\*\*\s*)?" + first_heading + r"\s*(?:\*\*)?\s*[:\-—]?",
        re.IGNORECASE,
    )
    matches = list(pattern.finditer(text))
    if len(matches) < 2:
        return text.strip()

    # Cut just before the second occurrence and strip trailing whitespace.
    cutoff = matches[1].start()
    return text[:cutoff].rstrip()


def _trim_history(keep_per_filter: int = 3) -> None:
    """
    Keep only the newest few rows for each (time_range, source) filter, and
    drop legacy rows generated before insights were per-filter.
    """
    AnalyticsInsight.query.filter(
        AnalyticsInsight.time_range.is_(None) | AnalyticsInsight.source.is_(None)
    ).delete(synchronize_session=False)
    keep_ids = []
    for time_range, source in INSIGHT_FILTERS:
        keep_ids.extend(
            r.id for r in
            AnalyticsInsight.query
            .filter_by(time_range=time_range, source=source)
            .order_by(AnalyticsInsight.generated_at.desc())
            .limit(keep_per_filter)
            .all()
        )
    if keep_ids:
        AnalyticsInsight.query.filter(~AnalyticsInsight.id.in_(keep_ids)).delete(
            synchronize_session=False
        )
    db.session.commit()


# Every Analytics filter combination gets its own insight. The default view
# (7 days, all sources) is generated first so it is ready soonest after boot.
_TIME_RANGES = ("7d", "24h", "30d", "90d", "all")
_SOURCES = ("all", "email", "sftp")
INSIGHT_FILTERS = [(r, s) for s in _SOURCES for r in _TIME_RANGES]


def generate_all_insights() -> None:
    """Hourly job: regenerate the insight for every Analytics filter."""
    for time_range, source in INSIGHT_FILTERS:
        try:
            generate_and_store_insight(time_range, source, trim=False)
        except Exception as e:
            db.session.rollback()
            logger.error(f"AI insights for {time_range}/{source} crashed: {e}", exc_info=True)
    _trim_history()


def generate_and_store_insight(
    time_range: str = "7d", source: str = "all", trim: bool = True
) -> AnalyticsInsight:
    """
    Build the prompt, call Ollama, and persist the result.
    Always inserts a row (success or error) so the UI can show what happened.
    """
    started_ms = int(time.time() * 1000)

    prompt, no_data_msg = _build_prompt(time_range, source)
    if no_data_msg:
        row = AnalyticsInsight(
            time_range=time_range,
            source=source,
            text=None,
            status="empty",
            error_message=no_data_msg,
            duration_ms=int(time.time() * 1000) - started_ms,
            generated_at=datetime.utcnow(),
        )
        db.session.add(row)
        db.session.commit()
        if trim:
            _trim_history()
        return row

    ollama_url = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1")

    try:
        from openai import OpenAI
        # 60s is plenty for Phi-3 Mini on the configured prompt and keeps a
        # stuck Ollama from blocking the hourly scheduler thread for 10 min
        # (which previously also held a DB session the whole time).
        client = OpenAI(base_url=ollama_url, api_key="ollama", timeout=60.0)

        # Non-streaming — we're a background job, latency doesn't matter.
        resp = client.chat.completions.create(
            model="phi3:mini",
            max_tokens=600,
            temperature=0.4,
            messages=[{"role": "user", "content": prompt}],
            extra_body={"keep_alive": -1},
        )
        text = (resp.choices[0].message.content or "").strip()
        if not text:
            raise RuntimeError("Empty response from model")

        # Defensive: drop any duplicated re-runs the model appended.
        text = _trim_repeats(text)

        row = AnalyticsInsight(
            time_range=time_range,
            source=source,
            text=text,
            status="success",
            duration_ms=int(time.time() * 1000) - started_ms,
            generated_at=datetime.utcnow(),
        )
        db.session.add(row)
        db.session.commit()
        if trim:
            _trim_history()
        logger.info(
            f"AI insights for {time_range}/{source} generated in {row.duration_ms} ms"
        )
        return row

    except Exception as e:
        err_type = type(e).__name__
        err_msg  = str(e).splitlines()[0][:500] if str(e) else "unknown"
        logger.error(f"AI insights generation failed: {err_type}: {err_msg}", exc_info=True)
        row = AnalyticsInsight(
            time_range=time_range,
            source=source,
            text=None,
            status="error",
            error_message=f"{err_type}: {err_msg}",
            duration_ms=int(time.time() * 1000) - started_ms,
            generated_at=datetime.utcnow(),
        )
        db.session.add(row)
        db.session.commit()
        if trim:
            _trim_history()
        return row


def get_latest_insight(time_range: str = "7d", source: str = "all") -> AnalyticsInsight | None:
    """Return the most recent insight for this Analytics filter, or None."""
    return (
        AnalyticsInsight.query
        .filter_by(time_range=time_range, source=source)
        .order_by(AnalyticsInsight.generated_at.desc())
        .first()
    )
