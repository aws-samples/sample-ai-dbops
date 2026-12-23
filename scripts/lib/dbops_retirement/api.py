"""Reusable local AWS deleted-target lifecycle API, with no console or web server."""
from __future__ import annotations
from .config import load


def run(command, *, deployment="", env=None, controller=None, **kwargs):
    """Return structured results; execution defaults to report-only in Config."""
    if controller is None:
        from .controller import make_controller
        controller = make_controller(load(env))
    ctl = controller
    if command == "candidates":
        return ctl.sweep(apply=False, reason=kwargs.get("reason", ""))
    if command == "plan":
        return ctl.retire(deployment, reason=kwargs.get("reason", ""), apply=False)
    if command == "sweep":
        return ctl.sweep(**kwargs)
    if command not in ("evaluate", "retire", "reactivate", "verify", "adopt", "gate"):
        raise ValueError("Unsupported lifecycle command")
    return getattr(ctl, command)(deployment, **kwargs)
