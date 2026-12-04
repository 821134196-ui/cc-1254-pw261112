"""Compatibility alias for tooling that imports ``tests.fixtures``.

The canonical helpers live in :mod:`tests.helpers`; the demo-era fixture
module only exposes a connection factory.
"""

from .helpers import SCHEMA, connect as make_connection  # noqa: F401
