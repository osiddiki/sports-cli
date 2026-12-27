"""WSGI entry for a function host. The terminal app does not import this."""
from __future__ import annotations

import logging

from . import web

_app = None
_LOG = logging.getLogger(__name__)


def app(environ, start_response):
    global _app
    if _app is None:
        try:
            _app = web.hosted_wsgi()
        except Exception:
            _LOG.exception('hosted web page failed to start')
            start_response('503 Service Unavailable', [
                ('Content-Type', 'text/plain; charset=utf-8'),
                ('Cache-Control', 'no-store'),
            ])
            return [b'Web page is not configured.\n']
    return _app(environ, start_response)
