"""A provider CLI has positively identified an exhausted subscription window."""


class QuotaExhausted(RuntimeError):
    """Only terminal provider events may trigger a cross-provider handoff."""

    def __init__(self, provider, window=None, resets_at=None):
        self.provider = provider
        self.window = window
        self.resets_at = resets_at
        detail = f" ({window})" if window else ""
        reset = f", resets {resets_at}" if resets_at else ""
        super().__init__(f"{provider} usage quota exhausted{detail}{reset}")
