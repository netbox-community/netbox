from contextlib import contextmanager
from unittest.mock import patch

from django.db import DEFAULT_DB_ALIAS, transaction

__all__ = (
    'simulate_autocommit',
)


@contextmanager
def simulate_autocommit(module, *aliases):
    """
    Make `module` report autocommit for the given connections (default: the default one), which TestCase cannot
    reach. Actual transaction handling is unchanged: use captureOnCommitCallbacks() to run deferred callbacks.
    """
    aliases = aliases or (DEFAULT_DB_ALIAS,)

    class AutocommitTransaction:
        def __getattr__(self, name):
            return getattr(transaction, name)

        def get_autocommit(self, using=None):
            return (using or DEFAULT_DB_ALIAS) in aliases or transaction.get_autocommit(using)

    with patch(f'{module}.transaction', AutocommitTransaction()):
        yield
