"""`agentsandbox fix`: from a GitHub issue to a draft pull request (M12, ADR 0015)."""


class FixError(RuntimeError):
    """The run can't go on. The message is the reason the report gives."""
