"""Low-level HTTP request helpers used by the scraper layer."""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Sequence

import requests

from linkedin_web_scraper.config.constants import USER_AGENT_HEADERS
from linkedin_web_scraper.infra.http.policy import HttpRequestPolicy
from linkedin_web_scraper.infra.logging import resolve_logger


def get_random_header(headers: Sequence[dict[str, str]] | None = None) -> dict[str, str]:
    """Return a random user-agent header from the configured list."""
    return random.choice(list(headers or USER_AGENT_HEADERS))


def _retry_after_seconds(header_value: str | None) -> float:
    """Return the Retry-After delay in seconds, or 0 when absent or unparseable.

    Only the delay-seconds form is handled. The HTTP-date form is rare here and a
    bad parse would be worse than falling back to the caller's own backoff.
    """
    if not header_value:
        return 0.0
    try:
        return max(0.0, float(str(header_value).strip()))
    except ValueError:
        return 0.0


def fetch_until_success(
    url: str,
    logger=None,
    max_retries: int | None = None,
    backoff_time: float | None = None,
    *,
    session: requests.Session | None = None,
    timeout: float | None = None,
    policy: HttpRequestPolicy | None = None,
    sleep: Callable[[float], None] | None = None,
):
    """Attempt to fetch a URL until success or the retry budget is exhausted.

    Returns the response on HTTP 200. Returns ``None`` for non-retryable
    responses, terminal request failures, or when the retry budget is exhausted.
    """
    active_logger = resolve_logger(logger, name=__name__)
    request_policy = policy or HttpRequestPolicy()
    request_policy = request_policy.with_overrides(
        timeout=timeout,
        max_retries=max_retries,
        initial_backoff=backoff_time,
    )
    request_get = session.get if session is not None else requests.get
    sleep_fn = sleep or time.sleep

    current_backoff = request_policy.initial_backoff
    last_status: int | str = "no response"
    for attempt in range(1, request_policy.max_retries + 1):
        retry_after = None
        try:
            active_logger.debug(
                "Attempting to fetch data from %s (Attempt %s/%s)",
                url,
                attempt,
                request_policy.max_retries,
            )
            response = request_get(
                url,
                headers=get_random_header(request_policy.user_agent_headers),
                timeout=request_policy.timeout,
            )

            if response.status_code == 200:
                active_logger.debug("Successfully fetched data from %s", url)
                return response

            last_status = response.status_code
            retry_after = response.headers.get("Retry-After") if response.headers else None
            active_logger.debug("Received status code %s from %s", response.status_code, url)
            if response.status_code not in request_policy.retryable_status_codes:
                # Terminal: a non-retryable status is why a job silently disappears
                # from a run, so it is reported rather than hidden at DEBUG.
                active_logger.warning(
                    "Giving up on %s: status %s is not retryable.",
                    url,
                    response.status_code,
                )
                return None
            if retry_after:
                active_logger.warning(
                    "Status %s from %s with Retry-After: %s", response.status_code, url, retry_after
                )

        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as error:
            last_status = type(error).__name__
            active_logger.debug(
                "Request error: %s. Retrying... (Attempt %s/%s)",
                error,
                attempt,
                request_policy.max_retries,
            )
        except requests.exceptions.RequestException as error:
            active_logger.warning(
                "Giving up on %s: %s (attempt %s/%s).",
                url,
                type(error).__name__,
                attempt,
                request_policy.max_retries,
            )
            return None

        if attempt == request_policy.max_retries:
            break

        # Honour Retry-After when the server sends one: guessing a shorter backoff
        # than the server asked for is what keeps a rate limit alive.
        wait = max(current_backoff, _retry_after_seconds(retry_after))
        sleep_fn(min(wait, request_policy.max_backoff))
        current_backoff = min(
            max(current_backoff * 2, current_backoff),
            request_policy.max_backoff,
        )

    active_logger.warning(
        "Giving up on %s after %s attempts; last outcome: %s.",
        url,
        request_policy.max_retries,
        last_status,
    )
    return None
