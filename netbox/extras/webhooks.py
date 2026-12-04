import hashlib
import hmac
import json
import logging

import requests
from django.conf import settings
from django_rq import job
from jinja2.exceptions import TemplateError
from rest_framework.utils.encoders import JSONEncoder

from netbox.constants import TEMPLATE_RENDERING_RESTRICTED
from netbox.registry import registry
from netbox.settings_utils import parse_job_timeout
from utilities.jinja2 import get_template_rendering_mode
from utilities.proxy import resolve_proxies
from utilities.request import get_safe_request_context
from utilities.template_objects import to_template_data

from .constants import WEBHOOK_EVENT_TYPES

__all__ = (
    'generate_signature',
    'register_webhook_callback',
    'send_webhook',
)

logger = logging.getLogger('netbox.webhooks')


def register_webhook_callback(func):
    """
    Register a function as a webhook callback.
    """
    registry['webhook_callbacks'].append(func)
    logger.debug(f'Registered webhook callback {func.__module__}.{func.__name__}')
    return func


def generate_signature(request_body, secret):
    """
    Return a cryptographic signature that can be used to verify the authenticity of webhook data.
    """
    hmac_prep = hmac.new(
        key=secret.encode('utf8'),
        msg=request_body,
        digestmod=hashlib.sha512
    )
    return hmac_prep.hexdigest()


@job('default')
def send_webhook(
    event_rule, object_type, event_type, data, timestamp, request=None, snapshots=None, object_change_ids=None
):
    """
    Make a POST request to the defined Webhook
    """
    webhook = event_rule.action_object

    # Prepare context data for headers & body templates
    context = {
        'event': WEBHOOK_EVENT_TYPES.get(event_type, event_type),
        'timestamp': timestamp,
        'object_type': '.'.join(object_type.natural_key()),
        'data': data,
    }
    if request:
        context['request'] = get_safe_request_context(request)
    if snapshots:
        context['snapshots'] = snapshots
    if object_change_ids:
        context['object_change_ids'] = object_change_ids

    # Add any additional context from plugins
    restricted = get_template_rendering_mode('webhooks') == TEMPLATE_RENDERING_RESTRICTED
    callback_data = {}
    for callback in registry['webhook_callbacks']:
        try:
            if ret := callback(object_type, event_type, data, request):
                if restricted:
                    # Reduce the data to plain values, as for the default request body
                    try:
                        ret = json.loads(json.dumps(ret, cls=JSONEncoder))
                    except (TypeError, ValueError) as e:
                        logger.warning(f"Omitting data from callback {callback}, which can't be serialized: {e}")
                        continue
                callback_data.update(**ret)
        except Exception as e:
            logger.warning(f"Caught exception when processing callback {callback}: {e}")
            pass
    if callback_data:
        context['context'] = callback_data

    # Restricted rendering permits access only to plain data (e.g. not lazy translation strings or QueryDicts)
    if restricted:
        context = to_template_data(context)

    # Build the headers for the HTTP request
    headers = {
        'Content-Type': webhook.http_content_type,
    }
    try:
        headers.update(webhook.render_headers(context))
    except (TemplateError, ValueError) as e:
        logger.error(f"Error parsing HTTP headers for webhook {webhook}: {e}")
        raise e

    # Render the request body
    try:
        body = webhook.render_body(context)
    except TemplateError as e:
        logger.error(f"Error rendering request body for webhook {webhook}: {e}")
        raise e

    # Render the payload URL
    try:
        url = webhook.render_payload_url(context)
    except TemplateError as e:
        logger.error(f"Error rendering payload URL for webhook {webhook}: {e}")
        raise e

    # Prepare the HTTP request
    params = {
        'method': webhook.http_method,
        'url': url,
        'headers': headers,
        'data': body.encode('utf8'),
    }
    logger.info(
        f"Sending {params['method']} request to {params['url']} ({context['object_type']} {context['event']})"
    )
    logger.debug(params)
    try:
        prepared_request = requests.Request(**params).prepare()
    except requests.exceptions.RequestException as e:
        logger.error(f"Error forming HTTP request: {e}")
        raise e

    # If a secret key is defined, sign the request with a hash of the key and its content
    if webhook.secret != '':
        prepared_request.headers['X-Hook-Signature'] = generate_signature(prepared_request.body, webhook.secret)

    # Determine the request timeout, preferring the webhook-specific value over the global default
    timeout = webhook.timeout if webhook.timeout is not None else settings.WEBHOOK_DEFAULT_TIMEOUT

    # Webhook.clean() enforces this when the webhook is saved, but RQ_DEFAULT_TIMEOUT may have been lowered since.
    job_timeout = parse_job_timeout(settings.RQ_DEFAULT_TIMEOUT)
    if job_timeout is not None and timeout >= job_timeout:
        logger.warning(
            f"Webhook timeout ({timeout} seconds) is not less than the background job timeout ({job_timeout} "
            f"seconds); the job may be terminated before the request can time out."
        )

    # Send the request
    with requests.Session() as session:
        session.verify = webhook.ssl_verification
        if webhook.ca_file_path:
            session.verify = webhook.ca_file_path
        proxies = resolve_proxies(url=url, context={'client': webhook})
        try:
            response = session.send(prepared_request, proxies=proxies, timeout=timeout)
        except requests.exceptions.Timeout:
            logger.error(f"Request to {url} timed out after {timeout} seconds")
            raise

    if 200 <= response.status_code <= 299:
        logger.info(f"Request succeeded; response status {response.status_code}")
        return f"Status {response.status_code} returned, webhook successfully processed."
    logger.warning(f"Request failed; response status {response.status_code}: {response.content}")
    raise requests.exceptions.RequestException(
        f"Status {response.status_code} returned with content '{response.content}', webhook FAILED to process."
    )
