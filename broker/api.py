"""The broker's API for extensions. Import from here (`from api import check, provider, ...`):
these names are the contract, documented in EXTENSIONS.md, and API_VERSION changes when one of
them changes in a way that breaks an extension. Anything else in core is the broker's own.

An extension can check what it gets:

    import api
    if api.API_VERSION != 2:
        raise RuntimeError("written for the broker's extension API 2")
"""
from core import (  # noqa: F401 (re-exported)
    AGENT, ASK_TIMEOUT, BDIR, BODY_LIMIT, CONFIG_DIR, GIT_BODY_LIMIT, HARD_DENY, LOCK, POD_DIR, ROOT, RUNTIME, SHIM,
    BrokerError, Provider, Request,
    agent_refusal, allowed, check, evaluate, event_for, expand, level_actions, live_session, need_key, now, outcome, provider,
    pubkey_of, read_body,
    recently_allowed, rejected_msg, remote_target, run_quiet, scope_kind, send_text, unix_listen,
    waiting_msg,
)
from desktopnotify import available as can_notify, notify  # noqa: F401

API_VERSION = 2  # 2: levels per scope entry (scope_kind's levels, level_actions); no roles' lists

__all__ = [
    "API_VERSION",
    # registering
    "Provider", "provider", "scope_kind", "level_actions", "remote_target", "HARD_DENY",
    # requests
    "Request", "check", "evaluate", "allowed", "recently_allowed", "rejected_msg", "waiting_msg",
    # what happened after a request went ahead
    "outcome", "event_for", "agent_refusal",
    # the pod's HTTP requests
    "read_body", "send_text", "BODY_LIMIT", "GIT_BODY_LIMIT",
    # keys, sockets, files
    "need_key", "pubkey_of", "unix_listen", "live_session", "AGENT", "BDIR", "CONFIG_DIR", "POD_DIR", "ROOT", "RUNTIME",
    "SHIM",
    # sessions
    "LOCK",
    # desktop notifications on the host
    "notify", "can_notify",
    # utilities
    "BrokerError", "ASK_TIMEOUT", "expand", "now", "run_quiet",
]
