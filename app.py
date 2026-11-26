"""AI Games: app factory, CLI commands, dev server.

The only thing to launch is the webapp (./start.sh, or `python app.py` for
development). Model processes are started and stopped by the webapp itself
(services/model_manager.py).

    python app.py                                    # dev server (accepts --dotted.config overrides)
    ./start.sh                                       # production (gunicorn), see README.md
    ./add-user.sh <username> [instructor|admin]      # add an account (asks the password)
    flask --app "app:build" create-admin             # bootstrap the first admin
    flask --app "app:build" seed-content             # load the default game content

build() passes args=[] to load_config: under flask/gunicorn, sys.argv
belongs to those tools, not to us.
"""

import atexit
import logging
import os
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

import click  # noqa: E402
from flask import Flask, flash, jsonify, redirect, render_template, request, url_for  # noqa: E402
from flask_login import current_user  # noqa: E402
from yaml_config_manager import load_config  # noqa: E402

from extensions import csrf, db, login_manager  # noqa: E402
from i18n import get_locale, localized, t  # noqa: E402
from services.scoring import GameFinishedError, clean_points, finished_games  # noqa: E402
from models import ROLE_ADMIN, ROLE_INSTRUCTOR, ROLES, User  # noqa: E402
from routes.games import GAMES, GAMES_BY_SLUG  # noqa: E402
from services.context import get_current_match  # noqa: E402
from services.game_settings import enabled_games, is_enabled  # noqa: E402
from services.model_manager import ModelManager  # noqa: E402

APP_ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(APP_ROOT, "configs", "app.yaml")


def create_app(config, config_path):
    app = Flask(__name__, static_folder="static", template_folder="templates")
    app.games_config = config

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    app.config["SECRET_KEY"] = _require_env("SECRET_KEY")
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{os.path.join(APP_ROOT, config.database.path)}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=config.app.session_lifetime_hours)
    # CSRF tokens live as long as the login session. Flask-WTF's default (1 h)
    # broke game pages left open longer: every POST from them (e.g. starting a
    # model) failed with "The CSRF token has expired".
    app.config["WTF_CSRF_TIME_LIMIT"] = config.app.session_lifetime_hours * 3600
    app.config["MAX_CONTENT_LENGTH"] = config.app.max_upload_mb * 1024 * 1024
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

    os.makedirs(os.path.dirname(os.path.join(APP_ROOT, config.database.path)), exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)

    with app.app_context():
        db.create_all()
        _upgrade_schema(app)

    app.models = ModelManager(config, APP_ROOT, config_path)
    atexit.register(app.models.stop_all)

    _register_blueprints(app)
    _register_cli_commands(app)
    _register_game_gate(app)
    _register_error_handlers(app)
    _register_template_globals(app)

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, int(user_id))

    return app


def _require_env(name):
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Missing environment variable {name!r}. Copy .env.example to .env and set it.")
    return value


def _register_blueprints(app):
    from routes.admin import admin_bp
    from routes.auth import auth_bp
    from routes.games.drawing import drawing_bp
    from routes.games.noise import noise_bp
    from routes.games.runner import runner_bp
    from routes.games.voices import voices_bp
    from routes.home import home_bp
    from routes.language import language_bp
    from routes.matches import matches_bp
    from routes.models_api import models_bp

    for blueprint in (home_bp, auth_bp, language_bp, matches_bp, admin_bp, models_bp,
                      noise_bp, voices_bp, drawing_bp, runner_bp):
        app.register_blueprint(blueprint)


def _register_template_globals(app):
    local_zone = ZoneInfo(app.games_config.app.timezone)

    @app.url_defaults
    def static_version(endpoint, values):
        """Every static URL carries the file's modification time (?v=...).
        Cloudflare tells browsers to cache JS/CSS for hours; with the version
        in the URL an updated file is a new URL, so a page never runs with a
        stale script."""
        if endpoint == "static" and "filename" in values:
            path = os.path.join(app.static_folder, values["filename"])
            values["v"] = int(os.stat(path).st_mtime)

    @app.template_filter("localdt")
    def localdt(value, fmt="%d/%m/%Y %H:%M"):
        """DB datetimes are naive UTC (SQLite drops the tzinfo); show local time."""
        return value.replace(tzinfo=timezone.utc).astimezone(local_zone).strftime(fmt)

    @app.template_filter("pts")
    def pts(value, sign=False):
        """Points in the UI language: 5, 2,5 (it) / 2.5 (en); sign=True adds +."""
        value = clean_points(value)
        text = str(abs(value) if sign else value)
        if get_locale() == "it":
            text = text.replace(".", ",")
        if sign:
            text = ("-" if value < 0 else "+") + text
        return text

    @app.context_processor
    def inject_globals():
        match = get_current_match() if current_user.is_authenticated else None
        return {
            "app_name": app.games_config.app.name,
            "t": t,
            "localized": localized,
            "locale": get_locale(),
            # Games switched on in Admin > Giochi (dashboard, results...);
            # all_games for admin pages that list every game.
            "games": enabled_games() if current_user.is_authenticated else [],
            "all_games": GAMES,
            "current_match": match,
            # Games finished in the current match (game bar: finish / reopen).
            "current_finished_games": finished_games(match) if match is not None else set(),
        }


def _register_game_gate(app):
    """A game switched off in Admin > Giochi can't be played: its page sends
    the instructor back to the dashboard, its APIs answer 404. Its content
    pages (<slug>.content*) stay open so admins can still prepare it."""

    @app.before_request
    def game_switched_off():
        slug = request.blueprint
        if slug not in GAMES_BY_SLUG or (request.endpoint or "").startswith(f"{slug}.content"):
            return None
        if is_enabled(slug):
            return None
        if "/api/" in request.path:
            return jsonify({"error": t("game.disabled", game=t(f"games.{slug}.title"))}), 404
        flash(t("game.disabled", game=t(f"games.{slug}.title")), "info")
        return redirect(url_for("home.index"))


def _register_error_handlers(app):
    # Game pages call JSON endpoints under /api/; an exception there must
    # come back as JSON, not an HTML error page the JS can't parse.
    def _is_api_request():
        return "/api/" in request.path

    @app.errorhandler(403)
    def forbidden(_error):
        if _is_api_request():
            return jsonify({"error": t("errors.forbidden")}), 403
        return render_template("errors/error.html", code=403, heading=t("errors.403_heading"),
                               body=t("errors.403_body")), 403

    @app.errorhandler(404)
    def not_found(_error):
        if _is_api_request():
            return jsonify({"error": t("errors.api_not_found")}), 404
        return render_template("errors/error.html", code=404, heading=t("errors.404_heading"),
                               body=t("errors.404_body")), 404

    @app.errorhandler(GameFinishedError)
    def game_finished(error):
        message = t("game.finished_locked", game=t(f"games.{error.game}.title"))
        if _is_api_request():
            return jsonify({"error": message}), 409
        flash(message, "error")
        next_path = request.form.get("next", "")
        if next_path.startswith("/") and not next_path.startswith("//"):
            return redirect(next_path)
        return redirect(url_for("home.index"))

    @app.errorhandler(413)
    def too_large(_error):
        return jsonify({"error": t("errors.too_large")}), 413

    @app.errorhandler(500)
    def server_error(error):
        app.logger.exception("Unhandled server error", exc_info=error)
        if _is_api_request():
            return jsonify({"error": t("errors.api_server_error")}), 500
        return render_template("errors/error.html", code=500, heading=t("errors.500_heading"),
                               body=t("errors.500_body")), 500


def _upgrade_schema(app):
    """Columns added after the first deploy (create_all only creates missing
    tables). Each step is idempotent."""
    from sqlalchemy import inspect, text

    columns = {column["name"] for column in inspect(db.engine).get_columns("noise_targets")}
    if "category" not in columns:
        from content.noise import backfill_categories

        db.session.execute(text("ALTER TABLE noise_targets ADD COLUMN category VARCHAR(20) NOT NULL DEFAULT 'other'"))
        db.session.commit()
        app.logger.info("Schema upgrade: noise_targets.category added, %d default sounds categorised",
                        backfill_categories())

    columns = {column["name"] for column in inspect(db.engine).get_columns("voice_volunteers")}
    if "in_game" not in columns:
        db.session.execute(text("ALTER TABLE voice_volunteers ADD COLUMN in_game BOOLEAN NOT NULL DEFAULT 0"))
        # Before this column, "in the game" meant "has clips".
        db.session.execute(text("UPDATE voice_volunteers SET in_game = 1 WHERE id IN "
                                "(SELECT DISTINCT volunteer_id FROM voice_clips)"))
        db.session.commit()
        app.logger.info("Schema upgrade: voice_volunteers.in_game added")


def _check_password(password):
    from routes.auth import MIN_PASSWORD_LENGTH

    if len(password) < MIN_PASSWORD_LENGTH:
        raise click.UsageError(f"Password too short (at least {MIN_PASSWORD_LENGTH} characters).")


def _register_cli_commands(app):
    @app.cli.command("create-user")
    @click.option("--username", prompt=True)
    @click.option("--role", type=click.Choice(ROLES), default=ROLE_INSTRUCTOR, show_default=True)
    @click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
    def create_user(username, role, password):
        """Add an account (used by ./add-user.sh). Fails if the username exists:
        passwords and roles of existing accounts are changed from the admin panel."""
        username = username.strip()
        if not username:
            raise click.UsageError("Empty username.")
        if User.find_by_username(username) is not None:
            raise click.UsageError(f"User {username!r} already exists (manage it from Amministrazione).")
        _check_password(password)
        user = User(username=username, role=role, enabled=True)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        click.echo(f"User {user.username!r} ({role}) created.")

    @app.cli.command("create-admin")
    @click.option("--username", prompt=True)
    @click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
    def create_admin(username, password):
        """Create the first admin (or reset an existing account to admin + new password)."""
        _check_password(password)
        user = User.find_by_username(username)
        if user is None:
            user = User(username=username.strip(), role=ROLE_ADMIN)
            db.session.add(user)
        user.role = ROLE_ADMIN
        user.enabled = True
        user.set_password(password)
        db.session.commit()
        click.echo(f"Admin {user.username!r} ready.")

    @app.cli.command("seed-content")
    def seed_content():
        """Load the default content of every game (skips games that already have content)."""
        from content import seed_all

        for line in seed_all():
            click.echo(line)


def build():
    config_path = os.environ.get("AI_GAMES_CONFIG_PATH", DEFAULT_CONFIG_PATH)
    return create_app(load_config(config_path=config_path, args=[]), config_path)


if __name__ == "__main__":
    _config_path = os.environ.get("AI_GAMES_CONFIG_PATH", DEFAULT_CONFIG_PATH)
    _config = load_config(config_path=_config_path)
    application = create_app(_config, _config_path)
    application.run(host=_config.server.host, port=_config.server.port, debug=_config.server.debug,
                    threaded=True, use_reloader=False)
