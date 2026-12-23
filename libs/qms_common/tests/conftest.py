import pytest

from qms_common import commit_hooks


@pytest.fixture
def commit_hook():
    """Set the commit hook for one test. It is a context variable, so it would otherwise outlive the test."""
    yield commit_hooks.set_commit_hook
    commit_hooks.set_commit_hook(None)
