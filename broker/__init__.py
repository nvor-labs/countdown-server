"""countdown-server: a Flask app that pairs screens with their owners, keeps their settings and serves their frames.

The package itself imports nothing: the providers (broker/providers) run from it without the app, its database or its
routes, which create_app (broker/app.py) loads.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from flask import Flask


def create_app() -> Flask:
    """Build the app (app.create_app): logging, config, database, throttles, blueprints and the CLI."""
    from broker.app import create_app as create  # noqa: PLC0415 -- not for the providers, which import the package

    return create()
