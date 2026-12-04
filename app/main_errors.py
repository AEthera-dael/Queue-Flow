"""Shared error types used across routers and registered in app.main."""


class LoginRequiredError(Exception):
    """Redirect to /login (or to a role's home) when access is missing."""

    def __init__(self, target: str = "/login"):
        self.target = target
