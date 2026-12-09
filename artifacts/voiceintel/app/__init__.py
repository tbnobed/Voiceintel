import os
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_login import LoginManager

db = SQLAlchemy()
migrate = Migrate()
login_manager = LoginManager()


def create_app():
    app = Flask(__name__)

    app.config["SECRET_KEY"] = os.environ.get("SESSION_SECRET", "dev-secret-key-change-me")
    app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get("DATABASE_URL", "sqlite:///voiceintel.db")
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    # Connection-pool hardening. Without these, idle Postgres connections
    # silently die after a few hours (Docker/firewall TCP idle timeouts) and
    # SQLAlchemy hands the dead socket to the next caller, who then blocks on
    # the OS read until kernel TCP keepalive fires (~2 hours). pool_pre_ping
    # validates the connection with a cheap SELECT 1 before reuse, and
    # pool_recycle proactively reopens connections older than 30 minutes.
    # Skip for SQLite — these options aren't applicable.
    if not app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite"):
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
            "pool_pre_ping": True,
            "pool_recycle": 1800,
        }
    app.config["WHISPER_MODEL"] = os.environ.get("WHISPER_MODEL", "base")
    # Five9 stereo recordings use deterministic channel roles. Change this to
    # "right" if the Five9 tenant emits agent speech on the right channel.
    app.config["FIVE9_AGENT_CHANNEL"] = os.environ.get("FIVE9_AGENT_CHANNEL", "left").lower()
    app.config["STORAGE_DIR"] = os.environ.get("STORAGE_DIR", "storage")
    storage_dir = app.config["STORAGE_DIR"]
    os.makedirs(os.path.join(storage_dir, "voicemails"), exist_ok=True)
    os.makedirs(os.path.join(storage_dir, "processed"), exist_ok=True)

    db.init_app(app)
    migrate.init_app(app, db)

    _register_jinja_filters(app)

    # Flask-Login
    login_manager.init_app(app)
    login_manager.login_view = "auth.login"
    login_manager.login_message = "Please sign in to access VoiceIntel."
    login_manager.login_message_category = "info"

    @login_manager.user_loader
    def load_user(user_id):
        from app.models.user import User
        return User.query.get(int(user_id))

    from app.routes.main import main_bp
    from app.routes.tasks import tasks_bp
    from app.routes.api import api_bp
    from app.routes.auth import auth_bp
    from app.routes.admin import admin_bp
    from app.routes.teams_admin import teams_admin_bp
    from app.routes.invites import invites_bp

    app.register_blueprint(main_bp)
    app.register_blueprint(tasks_bp)
    app.register_blueprint(api_bp, url_prefix="/api")
    app.register_blueprint(auth_bp)
    app.register_blueprint(admin_bp, url_prefix="/admin")
    app.register_blueprint(teams_admin_bp, url_prefix="/admin/teams")
    # Invites blueprint mounts both /admin/invites/* and the public /invite/<token>
    # at the app root, so no url_prefix.
    app.register_blueprint(invites_bp)

    # Expose open-callback count + pending-invite count for sidebar badges
    # on every authenticated page.
    @app.context_processor
    def _inject_sidebar_counts():
        from flask_login import current_user
        if not current_user.is_authenticated:
            return {}
        ctx = {}
        try:
            from app.models.voicemail import Callback, Voicemail
            from app.utils.team_scope import scope_voicemails
            # Join Voicemail so the sidebar badge always agrees with the
            # /tasks page: soft-deleted voicemails' callbacks must NOT
            # count, and non-admins are still team-scoped.
            badge_q = (
                db.session.query(Callback)
                .join(Voicemail, Voicemail.id == Callback.voicemail_id)
                .filter(
                    Callback.assignee_id == current_user.id,
                    Callback.status.in_(("pending", "in_progress")),
                )
            )
            badge_q = scope_voicemails(badge_q, current_user)
            ctx["open_task_count"] = badge_q.count()
        except Exception:
            ctx["open_task_count"] = 0
        # Pending-invite badge is only relevant to user managers.
        if getattr(current_user, "can_manage_users", False):
            try:
                from app.models.invite import UserInvite
                from datetime import datetime as _dt
                q = UserInvite.query.filter(
                    UserInvite.accepted_at.is_(None),
                    UserInvite.revoked_at.is_(None),
                    UserInvite.expires_at > _dt.utcnow(),
                )
                if not getattr(current_user, "is_admin", False):
                    # Supervisors only see badges for invites they sent.
                    q = q.filter(UserInvite.invited_by_id == current_user.id)
                ctx["pending_invite_count"] = q.count()
            except Exception:
                ctx["pending_invite_count"] = 0
        return ctx

    with app.app_context():
        db.create_all()
        _ensure_voicemails_columns()
        _ensure_insights_columns()
        _ensure_analytics_insights_columns()
        _ensure_transcript_columns()
        _seed_categories()
        _seed_five9_teams()
        _seed_admin_user()
        _backfill_five9_recordings()
        _clear_ungrounded_ai_caller_names()

    _start_insights_scheduler(app)
    _start_sftp_server(app)
    _start_sftp_watcher(app)

    return app


def _register_jinja_filters(app):
    """
    Display-only timezone conversion. The database always stores UTC
    (`datetime.utcnow()` everywhere); these filters convert to the operator's
    local zone at render time. Set `DISPLAY_TZ` env var (default
    `America/Chicago`) to change the displayed zone — no schema change needed.

    Filters:
      {{ dt | localtime }}                       → "Apr 29, 2026 11:20 PM"
      {{ dt | localtime('%b %d, %Y %H:%M %Z') }} → "Apr 29, 2026 23:20 CDT"
      {{ dt | tz_abbr }}                         → "CDT" / "CST" for that moment
    """
    import logging as _logging
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    log = _logging.getLogger(__name__)

    tz_name = os.environ.get("DISPLAY_TZ", "America/Chicago")
    try:
        zone = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        log.warning(f"DISPLAY_TZ={tz_name!r} not found in tz database; falling back to UTC")
        zone = ZoneInfo("UTC")
        tz_name = "UTC"
    log.info(f"Display timezone: {tz_name}")

    _UTC = ZoneInfo("UTC")

    def _to_local(dt):
        """Coerce a datetime (assumed UTC if naive) into the display zone."""
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_UTC)
        return dt.astimezone(zone)

    def localtime_filter(dt, fmt="%b %d, %Y %I:%M %p"):
        local = _to_local(dt)
        if local is None:
            return ""
        return local.strftime(fmt)

    def tz_abbr_filter(dt=None):
        if dt is None:
            local = datetime.now(zone)
        else:
            local = _to_local(dt)
            if local is None:
                return ""
        return local.strftime("%Z")

    app.jinja_env.filters["localtime"] = localtime_filter
    app.jinja_env.filters["tz_abbr"]   = tz_abbr_filter
    # Expose the configured zone name as a global so templates / JS data attrs
    # can reference it (e.g. for the analytics "X mins ago" widget).
    app.jinja_env.globals["DISPLAY_TZ_NAME"] = tz_name


def _start_insights_scheduler(app):
    """
    Run the AI analytics generator once an hour in the background. Single
    gunicorn worker (see Dockerfile) means exactly one scheduler instance.
    """
    import os
    import threading
    import logging
    from apscheduler.schedulers.background import BackgroundScheduler

    log = logging.getLogger(__name__)

    # Guard against the Werkzeug auto-reloader spawning the scheduler in BOTH
    # the parent and child processes. When the reloader is active, only the
    # child process has WERKZEUG_RUN_MAIN=true; we skip the parent. Also skip
    # if another process in this app has already started the scheduler.
    if os.environ.get("WERKZEUG_RUN_MAIN") == "false":
        return
    if app.config.get("DEBUG") and not os.environ.get("WERKZEUG_RUN_MAIN"):
        log.info("Skipping scheduler in reloader parent process")
        return
    if getattr(app, "_insights_scheduler_started", False):
        return
    app._insights_scheduler_started = True

    def _job():
        with app.app_context():
            try:
                from app.services.insights_service import generate_all_insights
                generate_all_insights()
            except Exception as e:
                log.error(f"Hourly insights job crashed: {e}", exc_info=True)

    scheduler = BackgroundScheduler(daemon=True, timezone="UTC")
    scheduler.add_job(
        _job,
        trigger="interval",
        hours=1,
        id="hourly_ai_insights",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    scheduler.start()
    log.info("AI insights scheduler started — runs every 1 hour")

    # Kick off an initial run shortly after boot so the page has fresh data.
    # Delayed 60s so the model warmer container has time to load Phi-3 first.
    # Marked daemon so a worker shutdown during the 60s window doesn't block.
    boot_kick = threading.Timer(60.0, _job)
    boot_kick.daemon = True
    boot_kick.start()


def _start_sftp_server(app) -> None:
    """Start the embedded asyncssh SFTP server (when SFTP_ENABLED=true)."""
    from app.services.sftp_server import start_sftp_server
    start_sftp_server(app)


def _start_sftp_watcher(app) -> None:
    """
    Register a 30-second APScheduler job that scans sftp_incoming/ and feeds
    any ready audio files into the transcription pipeline.  The job is always
    registered (it is a no-op when the directory is empty), but it only does
    real work after the SFTP server has deposited at least one file.
    """
    import logging
    import os
    from apscheduler.schedulers.background import BackgroundScheduler

    log = logging.getLogger(__name__)

    # Same reloader guard as the insights scheduler.
    if os.environ.get("WERKZEUG_RUN_MAIN") == "false":
        return
    if app.config.get("DEBUG") and not os.environ.get("WERKZEUG_RUN_MAIN"):
        return
    if getattr(app, "_sftp_watcher_started", False):
        return
    app._sftp_watcher_started = True

    def _job():
        try:
            from app.services.sftp_watcher import process_sftp_incoming
            process_sftp_incoming(app)
        except Exception as exc:
            log.error("SFTP watcher job crashed: %s", exc, exc_info=True)

    scheduler = BackgroundScheduler(daemon=True, timezone="UTC")
    scheduler.add_job(
        _job,
        trigger="interval",
        seconds=30,
        id="sftp_incoming_watcher",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )
    scheduler.start()
    log.info("SFTP watcher scheduler started — scans sftp_incoming/ every 30 s")


def _ensure_voicemails_columns():
    """
    Idempotent boot guard — `db.create_all()` only creates missing tables;
    it doesn't add columns to existing ones. The Teams feature added three
    new columns to `voicemails` (recipient, team_id, team_locked). This
    function adds them on first boot after the upgrade and is a no-op
    afterwards. Safe on both Postgres and SQLite.
    """
    import logging as _logging
    from sqlalchemy import inspect, text
    log = _logging.getLogger(__name__)

    try:
        insp = inspect(db.engine)
        if "voicemails" not in insp.get_table_names():
            return  # First boot — db.create_all() already made the columns.
        cols = {c["name"] for c in insp.get_columns("voicemails")}
    except Exception as e:
        log.warning(f"Schema guard: could not inspect voicemails table: {e}")
        return

    statements = []
    if "recipient" not in cols:
        statements.append("ALTER TABLE voicemails ADD COLUMN recipient VARCHAR(512)")
    if "team_id" not in cols:
        statements.append("ALTER TABLE voicemails ADD COLUMN team_id INTEGER")
    if "team_locked" not in cols:
        statements.append(
            "ALTER TABLE voicemails ADD COLUMN team_locked BOOLEAN NOT NULL DEFAULT FALSE"
        )
    # Soft-delete columns for the admin Deleted folder.
    if "deleted_at" not in cols:
        statements.append("ALTER TABLE voicemails ADD COLUMN deleted_at TIMESTAMP")
        statements.append(
            "CREATE INDEX IF NOT EXISTS ix_voicemails_deleted_at ON voicemails (deleted_at)"
        )
    if "deleted_by_id" not in cols:
        statements.append("ALTER TABLE voicemails ADD COLUMN deleted_by_id INTEGER")
    # Source + agent columns for Five9 SFTP call-recording ingestion.
    if "source" not in cols:
        statements.append("ALTER TABLE voicemails ADD COLUMN source VARCHAR(50) DEFAULT 'email'")
    if "agent" not in cols:
        statements.append("ALTER TABLE voicemails ADD COLUMN agent VARCHAR(255)")

    if not statements:
        return

    with db.engine.begin() as conn:
        for stmt in statements:
            try:
                conn.execute(text(stmt))
                log.info(f"Schema guard: applied '{stmt}'")
            except Exception as e:
                log.warning(f"Schema guard: '{stmt}' failed: {e}")


def _ensure_analytics_insights_columns():
    """
    Idempotent boot guard: add the `time_range` / `source` filter columns to
    `analytics_insights` so the AI Insights card can be generated per
    Analytics filter. Safe on Postgres and SQLite.
    """
    import logging as _logging
    from sqlalchemy import inspect, text
    log = _logging.getLogger(__name__)

    try:
        insp = inspect(db.engine)
        if "analytics_insights" not in insp.get_table_names():
            return
        cols = {c["name"] for c in insp.get_columns("analytics_insights")}
    except Exception as e:
        log.warning(f"Schema guard: could not inspect analytics_insights table: {e}")
        return

    statements = []
    if "time_range" not in cols:
        statements.append("ALTER TABLE analytics_insights ADD COLUMN time_range VARCHAR(10)")
    if "source" not in cols:
        statements.append("ALTER TABLE analytics_insights ADD COLUMN source VARCHAR(10)")
    if not statements:
        return
    with db.engine.begin() as conn:
        for stmt in statements:
            try:
                conn.execute(text(stmt))
                log.info(f"Schema guard: applied '{stmt}'")
            except Exception as e:
                log.warning(f"Schema guard: '{stmt}' failed: {e}")


def _ensure_insights_columns():
    """
    Idempotent boot guard for the per-voicemail AI summary feature.
    Adds the `ai_*` columns to the existing `insights` table if they are
    missing. No-op once the columns exist. Safe on Postgres and SQLite.
    """
    import logging as _logging
    from sqlalchemy import inspect, text
    log = _logging.getLogger(__name__)

    try:
        insp = inspect(db.engine)
        if "insights" not in insp.get_table_names():
            return  # First boot — db.create_all() already made the columns.
        cols = {c["name"] for c in insp.get_columns("insights")}
    except Exception as e:
        log.warning(f"Schema guard: could not inspect insights table: {e}")
        return

    statements = []
    if "ai_summary" not in cols:
        statements.append("ALTER TABLE insights ADD COLUMN ai_summary TEXT")
    if "ai_intent" not in cols:
        statements.append("ALTER TABLE insights ADD COLUMN ai_intent TEXT")
    else:
        # Existing deployments created ai_intent as VARCHAR(300); widen it to
        # TEXT so longer Phi-3 outputs don't crash the pipeline. Postgres
        # accepts ALTER COLUMN TYPE; SQLite ignores VARCHAR length anyway so
        # we just skip the failure on that backend.
        statements.append("ALTER TABLE insights ALTER COLUMN ai_intent TYPE TEXT")
    if "ai_action_items" not in cols:
        # JSON on Postgres, TEXT-with-JSON on SQLite — both accept this DDL.
        statements.append("ALTER TABLE insights ADD COLUMN ai_action_items JSON")
    if "ai_suggested_response" not in cols:
        statements.append("ALTER TABLE insights ADD COLUMN ai_suggested_response TEXT")
    if "ai_caller_name" not in cols:
        # Caller's spoken name extracted by Phi-3 from the transcript when
        # the carrier-supplied caller-ID is generic ("Wireless Caller", a
        # city/state, "Anonymous", etc.). 120 chars comfortably covers
        # full names plus business names.
        statements.append("ALTER TABLE insights ADD COLUMN ai_caller_name VARCHAR(120)")
    if "ai_status" not in cols:
        statements.append("ALTER TABLE insights ADD COLUMN ai_status VARCHAR(20)")
    if "ai_error" not in cols:
        statements.append("ALTER TABLE insights ADD COLUMN ai_error TEXT")
    if "ai_duration_ms" not in cols:
        statements.append("ALTER TABLE insights ADD COLUMN ai_duration_ms INTEGER")
    if "ai_generated_at" not in cols:
        statements.append("ALTER TABLE insights ADD COLUMN ai_generated_at TIMESTAMP")

    if not statements:
        return

    with db.engine.begin() as conn:
        for stmt in statements:
            try:
                conn.execute(text(stmt))
                log.info(f"Schema guard: applied '{stmt}'")
            except Exception as e:
                log.warning(f"Schema guard: '{stmt}' failed: {e}")


def _ensure_transcript_columns():
    """
    Add optional stereo-speaker columns for deployments which already have a
    transcripts table. No historical data is populated; new Five9 recordings
    receive labels as they are ingested.
    """
    import logging as _logging
    from sqlalchemy import inspect, text
    log = _logging.getLogger(__name__)

    try:
        insp = inspect(db.engine)
        if "transcripts" not in insp.get_table_names():
            return
        cols = {c["name"] for c in insp.get_columns("transcripts")}
    except Exception as exc:
        log.warning(f"Schema guard: could not inspect transcripts table: {exc}")
        return

    statements = []
    if "speaker_segments" not in cols:
        statements.append("ALTER TABLE transcripts ADD COLUMN speaker_segments JSON")
    if "speaker_label_error" not in cols:
        statements.append("ALTER TABLE transcripts ADD COLUMN speaker_label_error TEXT")

    if not statements:
        return

    with db.engine.begin() as conn:
        for stmt in statements:
            try:
                conn.execute(text(stmt))
                log.info(f"Schema guard: applied '{stmt}'")
            except Exception as exc:
                log.warning(f"Schema guard: '{stmt}' failed: {exc}")


def _seed_categories():
    from app.models.voicemail import Category
    default_categories = [
        ("Prayer Request", "Calls related to prayer or spiritual support"),
        ("Donation Issue", "Issues or questions about donations"),
        ("Technical Issue", "Technical problems or support requests"),
        ("Complaint", "Complaints or dissatisfaction"),
        ("Product Inquiry", "Calls about offers, products, promotions, or sign-ups"),
        ("General Inquiry", "General questions or information requests"),
        ("Urgent", "Time-sensitive or emergency matters"),
    ]
    for name, desc in default_categories:
        if not Category.query.filter_by(name=name).first():
            cat = Category(name=name, description=desc)
            db.session.add(cat)
    db.session.commit()


def _seed_five9_teams():
    """
    Idempotent boot guard — creates one VoiceIntel Team for each of the 15
    Five9 campaigns seen in VCC.  Teams are created with distinct colors and
    a description noting their Five9 origin; existing teams are never touched.

    Set SEED_FIVE9_TEAMS=false in the environment to skip this (useful for
    non-OBTV deployments that don't use the Five9 integration).
    """
    import logging as _logging
    log = _logging.getLogger(__name__)

    if os.environ.get("SEED_FIVE9_TEAMS", "true").lower() in ("false", "0", "no"):
        return

    from app.models.team import Team

    campaigns = [
        ("Donation Center",        "donation-center",        "#4CAF50",
         "Five9 inbound campaign — Donation Center calls"),
        ("Donor Services",         "donor-services",         "#2196F3",
         "Five9 inbound campaign — Donor Services calls"),
        ("FCC",                    "fcc",                    "#9C27B0",
         "Five9 inbound campaign — FCC calls"),
        ("Help Desk",              "help-desk",              "#FF9800",
         "Five9 inbound campaign — Help Desk calls"),
        ("Living Legacy",          "living-legacy",          "#795548",
         "Five9 inbound campaign — Living Legacy calls"),
        ("My Story",               "my-story",               "#E91E63",
         "Five9 inbound campaign — My Story calls"),
        ("Operator",               "operator",               "#607D8B",
         "Five9 inbound campaign — Operator queue calls"),
        ("Outbound",               "outbound",               "#F44336",
         "Five9 outbound campaign — general outbound calls"),
        ("Outbound - Donor Care",  "outbound-donor-care",    "#FF5722",
         "Five9 outbound campaign — Donor Care follow-up calls"),
        ("Outbound - Winning Walk","outbound-winning-walk",  "#FF7043",
         "Five9 outbound campaign — Winning Walk follow-up calls"),
        ("Prayer",                 "prayer",                 "#3F51B5",
         "Five9 inbound campaign — Prayer calls"),
        ("TBN Ambassador",         "tbn-ambassador",         "#009688",
         "Five9 inbound campaign — TBN Ambassador calls"),
        ("TBN Plus",               "tbn-plus",               "#00BCD4",
         "Five9 inbound campaign — TBN Plus calls"),
        ("Trilogy Publishing VM",  "trilogy-publishing-vm",  "#8BC34A",
         "Five9 inbound campaign — Trilogy Publishing voicemail"),
        ("Winning Walk",           "winning-walk",           "#FFC107",
         "Five9 inbound campaign — Winning Walk calls"),
    ]

    created = 0
    for name, slug, color, description in campaigns:
        if not Team.query.filter_by(slug=slug).first():
            team = Team(name=name, slug=slug, color=color, description=description)
            db.session.add(team)
            created += 1

    if created:
        db.session.commit()
        log.info("Five9 team seed: created %d team(s)", created)
    else:
        log.debug("Five9 team seed: all teams already exist — nothing to do")


def _backfill_five9_recordings():
    """
    Repair historical Five9 rows that were ingested before campaign/agent
    parsing was available. This is safe to run on every boot: it fills only a
    missing agent and an unlocked, missing team assignment. Historical call
    timestamps are never rewritten automatically.

    Five9 files are flattened into storage paths before pipeline processing, so
    the filename parser accepts both current raw upload names and the older
    ``recordings_<date>_<filename>`` form stored in the database.
    """
    import logging as _logging

    from sqlalchemy import func as _func
    from app.models.team import Team
    from app.models.voicemail import Voicemail
    from app.services.sftp_watcher import _parse_five9_filename

    log = _logging.getLogger(__name__)
    normalized_sources = 0
    repaired_agents = 0
    repaired_teams = 0

    recordings_to_repair = (
        Voicemail.query
        .filter(
            (Voicemail.source == "sftp")
            | Voicemail.message_id.like("sftp-%")
        )
        .all()
    )

    for voicemail in recordings_to_repair:
        parsed = _parse_five9_filename(voicemail.filename or "")

        if voicemail.source != "sftp":
            voicemail.source = "sftp"
            normalized_sources += 1

        if not (voicemail.agent or "").strip() and parsed["agent"]:
            voicemail.agent = parsed["agent"]
            repaired_agents += 1

        if (
            voicemail.team_id is None
            and not voicemail.team_locked
            and parsed["campaign"]
        ):
            team = (
                Team.query
                .filter(_func.lower(Team.name) == parsed["campaign"].lower())
                .first()
            )
            if team:
                voicemail.team_id = team.id
                repaired_teams += 1

    if normalized_sources or repaired_agents or repaired_teams:
        db.session.commit()
        log.info(
            "Five9 recording backfill: normalized source=%d, repaired agent=%d, team=%d",
            normalized_sources,
            repaired_agents,
            repaired_teams,
        )
    else:
        log.debug("Five9 recording backfill: nothing to repair")


def _clear_ungrounded_ai_caller_names():
    """
    Remove stored AI caller names that the caller never actually said.

    Older summaries could invent a surname (copied from a prompt example) or
    take the agent's greeting as the caller's name on Five9 calls. The same
    check that now guards new summaries is applied to existing rows, so bad
    names disappear without regenerating every summary. Safe on every boot.
    """
    import logging as _logging

    from app.models.voicemail import Insight, Transcript
    from app.services.ai_summary_service import build_model_transcript, name_is_grounded

    log = _logging.getLogger(__name__)
    rows = (
        db.session.query(Insight, Transcript)
        .join(Transcript, Transcript.voicemail_id == Insight.voicemail_id)
        .filter(Insight.ai_caller_name.isnot(None))
        .all()
    )
    cleared = 0
    for insight, transcript in rows:
        _model_text, name_source = build_model_transcript(
            transcript.text or "", transcript.speaker_segments
        )
        if not name_is_grounded(insight.ai_caller_name, name_source):
            insight.ai_caller_name = None
            cleared += 1
    if cleared:
        db.session.commit()
        log.info("Cleared %d AI caller name(s) not spoken by the caller", cleared)


def _seed_admin_user():
    from app.models.user import User
    if not User.query.filter_by(email="admin@voiceintel.local").first():
        admin = User(
            email="admin@voiceintel.local",
            name="Admin",
            role="admin",
            is_active=True,
        )
        admin.set_password("changeme123")
        db.session.add(admin)
        db.session.commit()
