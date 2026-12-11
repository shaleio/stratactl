"""Stream CodeBuild runner logs to the local terminal — the 'remote terminal' feel.

Polls the build status and tails its CloudWatch log stream until the build
reaches a terminal state.
"""

from __future__ import annotations

import sys
import time
from typing import Optional


def stream_build(session, build_id: str, poll_seconds: int = 3, shown: Optional[list[str]] = None) -> str:
    """Tail a CodeBuild build's logs to stdout. Returns the final build status.

    CloudWatch can deliver lines late, behind the point already read, and those are never shown: what must reach the
    operator is in the job record too. `shown` collects what was printed, so the caller can tell."""
    cb = session.client("codebuild")
    logs = session.client("logs")

    group: Optional[str] = None
    stream: Optional[str] = None
    next_token: Optional[str] = None
    terminal = {"SUCCEEDED", "FAILED", "FAULT", "TIMED_OUT", "STOPPED"}

    while True:
        builds = cb.batch_get_builds(ids=[build_id]).get("builds", [])
        if not builds:
            return "UNKNOWN"
        build = builds[0]
        status = build.get("buildStatus", "IN_PROGRESS")

        log_info = build.get("logs", {})
        group = group or log_info.get("groupName")
        stream = stream or log_info.get("streamName")

        if group and stream:
            next_token = _drain(logs, group, stream, next_token, shown)

        if status in terminal:
            if group and stream:
                _drain(logs, group, stream, next_token, shown)   # the last lines
            return status

        time.sleep(poll_seconds)


def _drain(logs, group: str, stream: str, token: Optional[str], shown: Optional[list[str]] = None) -> Optional[str]:
    """Print everything from `token` on. An answer holds at most 1 MB, and the same token back means the end."""
    while True:
        kwargs = {"logGroupName": group, "logStreamName": stream, "startFromHead": True}
        if token:
            kwargs["nextToken"] = token
        try:
            resp = logs.get_log_events(**kwargs)
        except logs.exceptions.ResourceNotFoundException:
            return token
        for event in resp.get("events", []):
            sys.stdout.write(event["message"])
            if not event["message"].endswith("\n"):
                sys.stdout.write("\n")
            if shown is not None:
                shown.append(event["message"])
        sys.stdout.flush()
        after = resp.get("nextForwardToken", token)
        if after == token:
            return token
        token = after


def replay(session, group: str, stream: str) -> None:
    """Replay an archived log stream (used by `stratactl logs <job-id>`)."""
    _drain(session.client("logs"), group, stream, None)
