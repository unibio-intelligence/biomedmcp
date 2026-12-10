"""Defense-in-depth redaction before standard or structured log rendering."""

import logging
import os
import re
import traceback
from urllib.parse import quote, quote_plus

_QUERY_SECRET = re.compile(r"(?i)((?:api[_-]?key|access_token|token|client_secret|password)=)[^&\s\"'<>]+")
_CALLBACK_SECRET = re.compile(r"(?i)([?&](?:code|state|code_verifier)=)[^&\s\"'<>]+")
_ENV_SECRET = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|DSN|REDIS_URL)$")
_EVIDENCE_GRANT = re.compile(
    r"(?:public_[a-f0-9]{32}_[a-f0-9]{64}|(?:scoped|public)_[a-f0-9]{32}_[1-9][0-9]{0,12}_[a-f0-9]{64})"
)


def redactor():
    """Prepare current secrets once for one synchronous traversal.

    Keep this snapshot local: the next traversal must see environment rotation
    and its own provider credential context, without a global secret cache.
    """
    from .provider_credentials import redaction_forms

    forms = set(redaction_forms())
    for name, secret in os.environ.items():
        if secret and _ENV_SECRET.search(name):
            forms.update((secret, quote(secret, safe=""), quote_plus(secret)))
    forms = tuple(sorted(forms, key=len, reverse=True))

    def clean(value: str) -> str:
        value = _QUERY_SECRET.sub(r"\1[REDACTED]", value)
        value = _CALLBACK_SECRET.sub(r"\1[REDACTED]", value)
        for form in forms:
            value = value.replace(form, "[REDACTED]")
        return value

    return clean


def redact(value: str) -> str:
    return redactor()(value)


def redact_event(logger, method, event):
    redact_value = redactor()
    from .public_release import active, protected_input

    if active() and protected_input(event):
        return {"event": "protected_input_log_suppressed"}

    def clean(value):
        if isinstance(value, str):
            return _EVIDENCE_GRANT.sub("[EVIDENCE_GRANT]", redact_value(value))
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]
        return value

    return clean(event)


def install_log_redaction():
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_ubi_redacts", False):
        return

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        redact_value = redactor()
        from .public_release import active, protected_input

        def clean(value):
            if active() and protected_input(value):
                return "[PROTECTED_INPUT_SUPPRESSED]"
            return _EVIDENCE_GRANT.sub("[EVIDENCE_GRANT]", redact_value(value))

        # AccessFormatter unpacks five structured fields; keep their types and
        # sanitize strings before both standard and access-specific formatting.
        if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
            record.msg = clean(str(record.msg))
            record.args = tuple(clean(value) if isinstance(value, str) else value for value in record.args)
        else:
            record.msg, record.args = clean(record.getMessage()), ()
        if record.exc_info:
            record.exc_text = clean("".join(traceback.format_exception(*record.exc_info)))
            record.exc_info = None
        if record.stack_info:
            record.stack_info = clean(record.stack_info)
        return record

    factory._ubi_redacts = True
    logging.setLogRecordFactory(factory)
