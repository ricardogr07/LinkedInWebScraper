from __future__ import annotations

from dataclasses import dataclass, field, replace

from linkedin_web_scraper.config.constants import USER_AGENT_HEADERS

DEFAULT_REQUEST_TIMEOUT = 10.0
DEFAULT_MAX_RETRIES = 5
DEFAULT_INITIAL_BACKOFF = 1.0
DEFAULT_MAX_BACKOFF = 60.0
DEFAULT_RETRYABLE_STATUS_CODES = (429, 500, 502, 503, 504)
# Pause between consecutive successful requests. Backoff only fires after a
# failure, so without this the scraper hits LinkedIn as fast as responses return.
# ponytail: fixed delay plus uniform jitter; upgrade to a token bucket if four
# titles still trip rate limiting.
DEFAULT_REQUEST_DELAY = 1.0


@dataclass(frozen=True, slots=True)
class HttpRequestPolicy:
    """Retry, timeout, and header policy for HTTP scraping requests."""

    timeout: float = DEFAULT_REQUEST_TIMEOUT
    max_retries: int = DEFAULT_MAX_RETRIES
    initial_backoff: float = DEFAULT_INITIAL_BACKOFF
    max_backoff: float = DEFAULT_MAX_BACKOFF
    retryable_status_codes: tuple[int, ...] = DEFAULT_RETRYABLE_STATUS_CODES
    request_delay: float = DEFAULT_REQUEST_DELAY
    user_agent_headers: tuple[dict[str, str], ...] = field(
        default_factory=lambda: tuple(dict(header) for header in USER_AGENT_HEADERS)
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "timeout", float(self.timeout))
        object.__setattr__(self, "max_retries", int(self.max_retries))
        object.__setattr__(self, "initial_backoff", float(self.initial_backoff))
        object.__setattr__(self, "max_backoff", float(self.max_backoff))
        object.__setattr__(self, "request_delay", float(self.request_delay))
        object.__setattr__(
            self,
            "retryable_status_codes",
            tuple(int(status_code) for status_code in self.retryable_status_codes),
        )
        object.__setattr__(
            self,
            "user_agent_headers",
            tuple(dict(header) for header in self.user_agent_headers),
        )

        if self.timeout <= 0:
            raise ValueError("timeout must be positive")
        if self.max_retries <= 0:
            raise ValueError("max_retries must be positive")
        if self.initial_backoff < 0:
            raise ValueError("initial_backoff cannot be negative")
        if self.max_backoff <= 0:
            raise ValueError("max_backoff must be positive")
        if self.request_delay < 0:
            raise ValueError("request_delay cannot be negative")
        if not self.user_agent_headers:
            raise ValueError("user_agent_headers must contain at least one header")

    def with_overrides(
        self,
        *,
        timeout: float | None = None,
        max_retries: int | None = None,
        initial_backoff: float | None = None,
        max_backoff: float | None = None,
        retryable_status_codes: tuple[int, ...] | None = None,
    ) -> HttpRequestPolicy:
        """Return a copy of the policy with selected fields replaced."""
        return replace(
            self,
            timeout=self.timeout if timeout is None else timeout,
            max_retries=self.max_retries if max_retries is None else max_retries,
            initial_backoff=(self.initial_backoff if initial_backoff is None else initial_backoff),
            max_backoff=self.max_backoff if max_backoff is None else max_backoff,
            retryable_status_codes=(
                self.retryable_status_codes
                if retryable_status_codes is None
                else retryable_status_codes
            ),
        )
