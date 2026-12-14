"""Errors that may be safely explained by the command-line interface."""


class ChaosError(Exception):
    """Base application error; messages must never contain credentials."""


class ConfigError(ChaosError):
    """Invalid or missing application configuration."""
