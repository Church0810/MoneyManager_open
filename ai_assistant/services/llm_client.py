"""Bounded, read-only LLM calls. No provider payloads enter errors or logs."""
import json
import logging
import math
import queue
import threading
import time
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation

from django.conf import settings
from jsonschema import ValidationError
from jsonschema.validators import validator_for
from openai import APIStatusError, APITimeoutError, DefaultHttpxClient, OpenAI


_action = threading.local()
_privacy = threading.local()
_original_record_factory = logging.getLogRecordFactory()


def _private_record_factory(*args, **kwargs):
    record = _original_record_factory(*args, **kwargs)
    if getattr(_privacy, 'active', False) and record.name.split('.')[0] in ('openai', 'httpx', 'httpcore'):
        record.msg = '[provider log suppressed]'
        record.args = ()
        record.exc_info = record.exc_text = record.stack_info = None
    return record


# A factory sees even child loggers created after the request starts, before
# their own handlers format a record. Parent logger filters alone cannot do so.
logging.setLogRecordFactory(_private_record_factory)


@contextmanager
def action_accounting(accounting):
    """Share a caller's cost limit across model calls in this action."""
    previous = getattr(_action, 'accounting', None)
    _action.accounting = accounting
    try:
        yield
    finally:
        _action.accounting = previous


@contextmanager
def action_deadline(seconds=15):
    previous = getattr(_action, 'deadline', None)
    deadline = time.monotonic() + min(float(seconds), 15)
    _action.deadline = min(previous, deadline) if previous else deadline
    try:
        yield
    finally:
        _action.deadline = previous


def check_action_deadline():
    deadline = getattr(_action, 'deadline', None)
    if deadline is not None and time.monotonic() >= deadline:
        raise LLMUnavailable('timeout')


class LLMUnavailable(Exception):
    """Safe public failure; never retain the provider exception or response."""

    ERROR_CLASSES = frozenset({'timeout', 'http_4xx', 'http_5xx', 'schema', 'transport',
                               'budget_refused', 'not_called'})

    PROVIDER_CODES = frozenset({
        'InvalidParameter', 'Model.AccessDenied', 'ModelNotFound', 'AccessDenied', 'Throttling',
        'InvalidApiKey', 'Unauthorized', 'ModelNotEnabled', 'BadRequest', 'InternalError',
        'ServiceUnavailable', 'RateLimitExceeded', 'Throttling.RateQuota',
        # DashScope also returns these exact variants via its compatible endpoint.
        'invalid_api_key', 'model_not_found', 'model_not_supported', 'Workspace.AccessDenied',
        'Endpoint.AccessDenied', 'AllocationQuota.FreeTierOnly',
    })

    def __init__(self, error_class='transport', *, permanent_http=False,
                 http_status=None, provider_code=None):
        super().__init__('AI 服务暂不可用，请稍后重试。')
        self.error_class = error_class if error_class in self.ERROR_CLASSES else 'transport'
        self.permanent_http = permanent_http
        self.http_status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None
        self.provider_code = None if self.http_status is None or 200 <= self.http_status < 300 else (
            provider_code if type(provider_code) is str and provider_code in self.PROVIDER_CODES else 'unknown'
        )


def _reject_constant(value):
    raise ValueError('Non-JSON constant')


class _ProviderLogFilter(logging.Filter):
    """SDK debug logs can contain request/exception bodies. Keep them private."""

    def __init__(self):
        super().__init__()
        self.thread_id = threading.get_ident()

    def filter(self, record):
        return record.thread != self.thread_id


class LLMClient:
    """Configuration is read from settings; the public object holds no key."""

    def chat_json(self, prompt, schema, *, accounting=None, **options):
        return self._call(prompt, schema, options, accounting)

    def vision_json(self, prompt, image_url, schema, *, image_size, accounting=None):
        return self._vision(prompt, image_url, schema, image_size, accounting)

    def diagnose_vision(self, prompt, image_url, schema, *, image_size, accounting):
        """One SDK attempt, no HTTP redirects, and only the successful HTTP status returned."""
        status, _ = self.vision_once(prompt, image_url, schema, image_size=image_size, accounting=accounting)
        return status

    def vision_once(self, prompt, image_url, schema, *, image_size, accounting):
        """One SDK attempt, no redirects; return HTTP status and validated JSON."""
        return self._vision(prompt, image_url, schema, image_size, accounting, diagnostic=True)

    def _vision(self, prompt, image_url, schema, image_size, accounting, *, diagnostic=False):
        model = settings.LLM_VISION_MODEL
        if any(model == name or model.startswith(name + '-') for name in ('qwen-vl-plus', 'qwen-vl-max')):
            raise LLMUnavailable('budget_refused')
        messages = [{'role': 'user', 'content': [
            {'type': 'text', 'text': prompt},
            {'type': 'image_url', 'image_url': {'url': image_url}},
        ]}]
        return self._call(messages, schema,
                          {'max_tokens': 350, 'extra_body': {'enable_thinking': False}}, accounting,
                          model=model, image_size=image_size, diagnostic=diagnostic)

    def chat_text(self, prompt, **options):
        return self._call(prompt, None, options)

    def _call(self, prompt, schema, options, accounting=None, *, model=None, image_size=None, diagnostic=False):
        vision = image_size is not None
        if accounting is None:
            accounting = getattr(_action, 'accounting', None)
        if accounting is not None:
            options = {'max_tokens': 1200, **options}
        started = time.monotonic()
        try:
            configured_budget = float(settings.LLM_TIMEOUT_SECONDS)
            budget = min(configured_budget, 15.0)
            valid_config = math.isfinite(configured_budget) and budget > 0 and bool(
                (settings.LLM_API_KEY or '').strip()
            )
        except Exception:
            valid_config = False
        if not valid_config:
            raise LLMUnavailable()

        deadline = min(started + budget, getattr(_action, 'deadline', None) or float('inf'))
        if deadline <= started:
            raise LLMUnavailable('timeout')
        if getattr(_action, 'deadline', None) is not None:
            budget = min(budget, deadline - started)
        results = queue.Queue(maxsize=1)
        abandoned = threading.Event()

        def perform():
            client = None
            failure = LLMUnavailable()
            _privacy.active = True
            privacy_filter = _ProviderLogFilter()
            provider_loggers = [logging.getLogger(name) for name in
                set(list(logging.Logger.manager.loggerDict) + ['openai', 'httpx', 'httpcore'])
                if name.split('.')[0] in ('openai', 'httpx', 'httpcore')]
            for provider_logger in provider_loggers:
                provider_logger.addFilter(privacy_filter)
            try:
                validator = None
                messages = ([{'role': 'user', 'content': prompt}]
                            if isinstance(prompt, str) else list(prompt))
                if schema is not None:
                    validator_type = validator_for(schema)
                    validator_type.check_schema(schema)
                    validator = validator_type(schema)
                    system = {'role': 'system', 'content':
                              'Return only valid JSON matching this JSON Schema: '
                              + json.dumps(schema, ensure_ascii=False)}
                    messages = [system, *messages] if vision else [*messages, system]
                client_options = {'http_client': DefaultHttpxClient(follow_redirects=False)} if diagnostic else {}
                client = OpenAI(api_key=settings.LLM_API_KEY.strip(),
                                base_url=settings.LLM_BASE_URL,
                                max_retries=0, timeout=budget, **client_options)
                attempts = 2 if validator is not None and not diagnostic else 1
                for attempt in range(attempts):
                    remaining = deadline - time.monotonic()
                    if abandoned.is_set() or remaining <= 0:
                        break
                    if attempt and remaining < 3:
                        break
                    request = dict(options, model=model or settings.LLM_MODEL,
                                   messages=messages,
                                   timeout=budget if attempt == 0 else remaining)
                    if validator is not None and not vision:
                        request['response_format'] = {'type': 'json_object'}
                    reservation = None
                    if accounting is not None:
                        reservation = (accounting.reserve(request, image_size=image_size) if vision
                                       else accounting.reserve(request))
                        if reservation is None:
                            failure = LLMUnavailable('budget_refused')
                            break
                    status = None
                    if diagnostic:
                        raw = client.chat.completions.with_raw_response.create(**request)
                        status = raw.status_code
                        try:
                            response = raw.parse()
                        except Exception:
                            failure = LLMUnavailable('schema', http_status=status)
                            break
                    else:
                        response = client.chat.completions.create(**request)
                    if accounting is not None:
                        accounting.observe(reservation, getattr(response, 'usage', None))
                    if abandoned.is_set() or time.monotonic() >= deadline:
                        break
                    # Missing/empty content is also an invalid structured response.
                    content = (response.choices[0].message.content
                               if response.choices else None)
                    if validator is None:
                        if not isinstance(content, str) or not content.strip():
                            break
                        results.put((True, content))
                        return
                    try:
                        decimal_options = {'parse_float': Decimal} if vision else {}
                        parsed = json.loads(content, parse_constant=_reject_constant, **decimal_options)
                        validator.validate(parsed)
                    except (ValueError, TypeError, InvalidOperation, ValidationError):
                        failure = LLMUnavailable('schema', http_status=status)
                        if attempt + 1 < attempts and deadline - time.monotonic() >= 3:
                            continue
                        break
                    if abandoned.is_set() or time.monotonic() >= deadline:
                        break
                    results.put((True, (status, parsed) if diagnostic else parsed))
                    return
            except APITimeoutError:
                failure = LLMUnavailable('timeout')
            except APIStatusError as error:
                # Only SDK status and the allowlisted structured code leave this worker.
                status = error.status_code
                category = ('http_4xx' if 400 <= status < 500 else
                            'http_5xx' if 500 <= status < 600 else 'transport')
                failure = LLMUnavailable(category, permanent_http=vision and status in (401, 403, 404, 410),
                                         http_status=status, provider_code=error.code)
            except Exception:
                # Never forward a provider message, body, traceback or request.
                failure = LLMUnavailable()
            finally:
                if results.empty():
                    results.put((False, failure))
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass
                for provider_logger in provider_loggers:
                    provider_logger.removeFilter(privacy_filter)
                _privacy.active = False

        # HTTP read timeouts apply per chunk, so the caller also waits on a
        # monotonic wall-clock deadline. A late worker cannot retry or write data.
        threading.Thread(target=perform, daemon=True, name='llm-call').start()
        success, value = False, LLMUnavailable('timeout')
        try:
            success, value = results.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            pass
        abandoned.set()
        if time.monotonic() >= deadline:
            raise LLMUnavailable('timeout')
        if not success:
            raise value
        return value


def chat_json(prompt, schema, **options):
    return LLMClient().chat_json(prompt, schema, **options)


def chat_text(prompt):
    return LLMClient().chat_text(prompt)
