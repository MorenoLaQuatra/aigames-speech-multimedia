"""Per-game settings changed from the admin UI (Admin > Giochi): a game can
be switched off, and its placement points for 1st place changed. Defaults
come from configs/app.yaml; a GameSetting row overrides them.

A switched-off game disappears from the dashboard, its pages and APIs answer
"not available" (its content pages stay editable for admins), and it is left
out of the results and the final ranking. Its scores are kept: switching it
back on brings them back.
"""

from flask import current_app

from extensions import db
from models import GameSetting
from routes.games import GAMES

TOP_POINTS_MAX = 100


def game_settings():
    """{slug: {"enabled": bool, "top_points": int}} for every game."""
    config = current_app.games_config.games
    rows = {row.game: row for row in GameSetting.query}
    settings = {}
    for game in GAMES:
        slug = game["slug"]
        row = rows.get(slug)
        settings[slug] = {
            "enabled": row.enabled if row else True,
            "top_points": row.top_points if row else int(getattr(config, slug).top_points),
        }
    return settings


def enabled_games():
    """The GAMES entries that are switched on, in their usual order."""
    settings = game_settings()
    return [game for game in GAMES if settings[game["slug"]]["enabled"]]


def is_enabled(slug):
    return game_settings()[slug]["enabled"]


def save_game_settings(values, user):
    """values: {slug: {"enabled": bool, "top_points": int}}; already validated."""
    for slug, value in values.items():
        row = db.session.get(GameSetting, slug)
        if row is None:
            row = GameSetting(game=slug)
            db.session.add(row)
        row.enabled = value["enabled"]
        row.top_points = value["top_points"]
        row.updated_by_id = user.id
    db.session.commit()
