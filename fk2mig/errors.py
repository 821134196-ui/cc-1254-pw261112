"""Exceptions raised by the fk2mig executor."""


class MigrationError(Exception):
    """Base class. Message is always a single actionable sentence."""


class ConfigError(MigrationError):
    """The declaration or target database is unusable for migration."""


class GuardError(MigrationError):
    """A guard prohibited an operation (dirty rows, schema drift, mode, ...)."""


class WriteRefused(MigrationError):
    """A concurrent or legacy writer was refused by an enabled constraint."""


class RollbackError(MigrationError):
    """A stage could not be rolled back without ambiguity."""
