"""Shared fixtures for the SDK test suite."""

import logging

import pytest

from kbm_ledsas_sdk.transport import _build_direct


@pytest.fixture(autouse=True)
def _restore_sdk_logger_state():
    """Restore the shared "kbm_ledsas_sdk" logger after every test.

    ``setup_logging()`` (called directly by the logging tests and indirectly
    by every ``ServiceApp(...)``) clears the logger's handlers, installs a
    StreamHandler bound to the current ``sys.stderr`` (under pytest: the
    per-test capture stream, which is closed when the test ends) and sets
    ``propagate=False``. Left unrestored, later tests' ``caplog`` assertions
    on SDK loggers see nothing and the dead handler reports "I/O operation
    on closed file".
    """
    logger = logging.getLogger("kbm_ledsas_sdk")
    saved_handlers = list(logger.handlers)
    saved_level = logger.level
    saved_propagate = logger.propagate
    saved_filters = list(logger.filters)
    yield
    logger.handlers[:] = saved_handlers
    logger.setLevel(saved_level)
    logger.propagate = saved_propagate
    logger.filters[:] = saved_filters


@pytest.fixture(autouse=True)
def _reset_process_wide_log_state():
    """Reset the process-wide state some SDK records depend on: the service
    name json_log_formatter() stamps, the once-per-process WARNING guards
    (integer form, AMQP reply_to property, backslash in the broker URL, a
    configured secret too short to be masked, the 0.3.7 WARNINGs for values a
    future release refuses) and the excepthook a refused handler registration
    installs."""
    import sys

    from kbm_ledsas_sdk import app as _app
    from kbm_ledsas_sdk.amqp import consumer as _consumer
    from kbm_ledsas_sdk.runtime import config as _config
    from kbm_ledsas_sdk.runtime import security as _security
    from kbm_ledsas_sdk.utils import logging as _sdk_logging

    saved_hook = sys.excepthook
    yield
    sys.excepthook = saved_hook
    _app._uncaught_registration = None
    _app._installed_hook = None
    _sdk_logging._process_service_name = None
    _sdk_logging.reset_url_fragments()
    _config._integer_form_warned.clear()
    _security._backslash_warned = False
    # 0.3.7: an ambiguous broker URL, unsafe characters in its user info, the
    # cleartext acknowledgment of an ambiguous URL, a progress_callback that is
    # not callable, a BlobRef URI given as bytes
    _security._ambiguous_url_warned = False
    _security._userinfo_unsafe_warned = False
    _security._ambiguous_cleartext_acknowledged = False
    from kbm_ledsas_sdk.blob import operations as _operations
    from kbm_ledsas_sdk.models import blob as _blob_model

    _operations._PROGRESS_CALLBACK_WARNED.clear()
    _blob_model._bytes_uri_warned = False
    _sdk_logging._SHORT_SECRET_REPORTED.clear()
    _consumer._amqp_reply_to_warned = False


@pytest.fixture(autouse=True)
def _no_container_memory_limit(monkeypatch):
    """The transport warns at start when the command bodies it may hold
    parsed can exceed the container's memory limit, which it reads from the
    cgroup. A test run inside a container with a memory limit would otherwise
    get that WARNING in every test that builds the transport. Tests of the
    warning patch the reader themselves."""
    monkeypatch.setattr(_build_direct, "_CGROUP_MEMORY_LIMIT_FILES", ())
    yield
