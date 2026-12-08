"""Shared setup of the console server's tests.

#633: a Console the tests start listens on a port the system picks (0), never the default 8747,
which the dev Compose stack's `loopback` holds while it runs; so are its metrics (8748). A test
reaches a started console by `console._http.bound_port`, and `public_url` stays a plain string
the tests compare against, whatever port the console listens on.
"""
from __future__ import annotations

import dataclasses

import pytest

from console_server import app, config


@pytest.fixture(autouse=True)
def _free_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    real_init = app.Console.__init__

    def init(self, settings: config.Settings, *args, **kwargs):  # type: ignore[no-untyped-def]
        ports = {}
        if settings.listen_port == config.Settings.listen_port:
            ports["listen_port"] = 0
        if settings.metrics_listen_port == config.Settings.metrics_listen_port:
            ports["metrics_listen_port"] = 0
        real_init(self, dataclasses.replace(settings, **ports) if ports else settings, *args, **kwargs)

    monkeypatch.setattr(app.Console, "__init__", init)
