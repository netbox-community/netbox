# Miscellaneous Parameters

## ADMINS

NetBox will email details about critical errors to the administrators listed here. This should be a list of (name, email) tuples. For example:

```python
ADMINS = [
    ['Hank Hill', 'hhill@example.com'],
    ['Dale Gribble', 'dgribble@example.com'],
]
```

---

## BANNER_BOTTOM

!!! tip "Dynamic Configuration Parameter"

Sets content for the bottom banner in the user interface.

---

## BANNER_LOGIN

!!! tip "Dynamic Configuration Parameter"

This defines custom content to be displayed on the login page above the login form. HTML is allowed.

---

## BANNER_MAINTENANCE

!!! tip "Dynamic Configuration Parameter"

This adds a banner to the top of every page when maintenance mode is enabled. HTML is allowed.

---

## BANNER_TOP

!!! tip "Dynamic Configuration Parameter"

Sets content for the top banner in the user interface.

!!! tip
    If you'd like the top and bottom banners to match, set the following:

    ```python
    BANNER_TOP = 'Your banner text'
    BANNER_BOTTOM = BANNER_TOP
    ```

---

## COPILOT_ENABLED

!!! tip "Dynamic Configuration Parameter"

Default: `True`

Enables or disables the [NetBox Copilot](https://netboxlabs.com/docs/copilot/) agent globally. When enabled, users can opt to toggle the agent individually.

---

## CENSUS_REPORTING_ENABLED

Default: `True`

Enables anonymous census reporting. To opt out of census reporting, set this to `False`.

This data enables the project maintainers to estimate how many NetBox deployments exist and track the adoption of new versions over time. Census reporting effects a single HTTP request each time a worker starts. The only data reported by this function are the NetBox version, Python version, and a pseudorandom unique identifier.

---

## CHANGELOG_RETAIN_CREATE_LAST_UPDATE

!!! tip "Dynamic Configuration Parameter"

Default: `False`

When pruning expired changelog entries (per `CHANGELOG_RETENTION`), retain each non-deleted object's original `create`
change record and its most recent `update` change record. If an object has a `delete` change record, its changelog
entries are pruned normally according to `CHANGELOG_RETENTION`.

!!! note
    For objects without a `delete` change record, the original `create` record and most recent `update` record are
    exempt from pruning. All other changelog records (including intermediate `update` records and all `delete` records)
    remain subject to pruning per `CHANGELOG_RETENTION`.

---

## CHANGELOG_RETENTION

!!! tip "Dynamic Configuration Parameter"

Default: `90`

The number of days to retain logged changes (object creations, updates, and deletions). Set this to `0` to retain
changes in the database indefinitely.

!!! warning
    If enabling indefinite changelog retention, it is recommended to periodically delete old entries. Otherwise, the database may eventually exceed capacity.

---

## CHANGELOG_SKIP_EMPTY_CHANGES

Default: `True`

If enabled, a change log record will not be created when an object is updated without any changes to its existing field values.

!!! note
    The object's `last_updated` field will always reflect the time of the most recent update, regardless of this parameter.

---

## DATA_UPLOAD_MAX_MEMORY_SIZE

Default: `2621440` (2.5 MB)

The maximum size (in bytes) of an incoming HTTP request (i.e. `GET` or `POST` data). Requests which exceed this size will raise a `RequestDataTooBig` exception.

---

## STREAMING_EXPORTS

Default: `False`

When set to `True`, CSV bulk exports are returned as a streaming HTTP response, emitting rows to the client as they are rendered rather than buffering the entire dataset in memory first. This can significantly reduce memory usage and time-to-first-byte for very large exports.

Because streaming responses do not have a `Content-Length` header and defer errors until after the response has begun, this behavior is opt-in.

---

## ENFORCE_GLOBAL_UNIQUE

!!! tip "Dynamic Configuration Parameter"

Default: `True`

By default, NetBox will prevent the creation of duplicate prefixes and IP addresses in the global table (that is, those which are not assigned to any VRF). This validation can be disabled by setting `ENFORCE_GLOBAL_UNIQUE` to `False`.

---

## EVENTS_PIPELINE

Default: `['extras.events.process_event_queue',]`

Dotted paths to functions that receive object create, update, and delete events for models that support
event rules. NetBox queues these events in memory while a web request or background job runs. When that
work finishes successfully, and after its database changes have been committed, each function is called
in list order and receives the same list of events. On an HTTP request this happens before the response
is returned. The functions run synchronously in the process that handled the request or job, and their
return values are ignored. A request or job that raises does not flush its queue.

`extras.events.process_event_queue` is always part of the list. It evaluates [event rules](../features/event-rules.md)
for these events. If you omit that path, NetBox inserts it at the front. Paths from a plugin's
[`events_pipeline`](../plugins/development/index.md#pluginconfig-attributes) attribute are appended. Job
start and job completion are passed straight to event rules and are not included here.

Each function is called as `handler(events)`. `events` holds one `EventContext` per object, in the order
that object was first queued. An `EventContext` behaves like a dictionary. A further change to the same
object in the same request updates the existing entry:

* The new change log primary key is appended to `object_change_ids` when one was recorded and is not already listed.
* `snapshots['postchange']` is replaced with the snapshot from the latest change. `snapshots['prechange']` stays as it was for the first change.
* `object` keeps the model instance from the first change.
* A later create or update leaves `event_type` unchanged and points the serialization of `data` at the latest instance. If `data` was already read, it is dropped and rebuilt on the next read.
* A later deletion sets `event_type` to `object_deleted` and serializes `data` immediately. An earlier create or update of that object is promoted to this deletion.

| Key | Contents |
|-----|----------|
| `object_type` | The object's `ObjectType`. |
| `object_id` | Primary key. |
| `event_type` | `object_created`, `object_updated`, or `object_deleted`. |
| `object` | Model instance from the first queued change. A later change does not replace it. After a deletion, the row is already gone when the handler runs. |
| `data` | REST API representation of the object. See below. |
| `snapshots` | `prechange` and `postchange` change-log snapshots. `prechange` is `None` when none was captured, such as on create. `postchange` is `None` for a deletion. Snapshots use the [change-log representation](../reference/conditions.md#direct-snapshot-path-access), in which choice values are plain strings. |
| `object_change_ids` | Primary keys of the [change log](../features/change-logging.md) records for this object during the request, in the order they were recorded, without duplicates. Empty when no record was written. |
| `request` | The request associated with the change. |
| `user` | `request.user`. |

`data` comes from the model's REST API serializer, called with `request` set to `None`. It is a dictionary.
`object` remains the model instance. For a create or update, `data` is built the first time it is read,
from the latest instance queued for that object. Several updates therefore show the final queued state in
`data`, while `object` is still the first instance. A deletion is serialized when it is queued, before the
row is removed. When NetBox has kept a copy of the object from before it released references in preparation
for the delete, that copy is serialized. Otherwise the instance being deleted is serialized.

!!! warning
    Handlers run after the database changes have committed. An `ImportError`, whether raised while importing
    the dotted path or by the handler, is logged on the `netbox.events_processor` logger and that handler is
    skipped. Any other exception propagates. The request or job then fails, handlers later in the list do not
    run, and the committed changes stay in place.

Pass `data` and `snapshots` to a background worker. Both are plain values. `object` may still be the first
instance, or an instance whose row has been deleted, and the live `request` is not safe to pickle. When the
worker needs the request, copy it with `copy_safe_request(event['request'], include_files=False)` from
`utilities.request`. `include_files=False` drops uploaded files, which commonly fail to pickle.

```python title="configuration.py"
EVENTS_PIPELINE = [
    'extras.events.process_event_queue',
    'my_plugin.events.handle_events',
]
```

```python title="events.py"
from django_rq import get_queue

from utilities.request import copy_safe_request


def handle_events(events):
    queue = get_queue('default')
    for event in events:
        queue.enqueue(
            'my_plugin.jobs.on_event',
            event_type=event['event_type'],
            object_type_id=event['object_type'].pk,
            object_id=event['object_id'],
            data=event['data'],
            snapshots=event['snapshots'],
            object_change_ids=event['object_change_ids'],
            request=copy_safe_request(event['request'], include_files=False),
        )
```

---

## FILE_UPLOAD_MAX_MEMORY_SIZE

Default: `2621440` (2.5 MB)

The maximum amount (in bytes) of uploaded data that will be held in memory before being written to the filesystem. Changing this setting can be useful for example to be able to upload files bigger than 2.5MB to custom scripts for processing.

---

## JOB_RETENTION

!!! tip "Dynamic Configuration Parameter"

Default: `90`

The number of days to retain job results (scripts and reports). Set this to `0` to retain job results in the database indefinitely.

!!! warning
    If enabling indefinite job results retention, it is recommended to periodically delete old entries. Otherwise, the database may eventually exceed capacity.

---

## MAINTENANCE_MODE

!!! tip "Dynamic Configuration Parameter"

Default: `False`

Setting this to `True` places NetBox in a read-only state, and displays a "maintenance mode" banner (see [`BANNER_MAINTENANCE`](#banner_maintenance)) at the top of every page.

While maintenance mode is enabled, any request which attempts to write to the database through the web UI or the REST API fails with an error message. The following remain available:

* Logging in and out, including via single sign-on and remote authentication
* Provisioning API tokens via the REST API
* Modifying the configuration under Admin > Configuration History, so that maintenance mode can be disabled again from the UI (unless it has been set in `configuration.py`)

Additionally, NetBox will not update a user's "last login" time, or a token's "last used" time, while maintenance mode is enabled. This allows users to log in when the database itself is read-only. Note that logging in also saves the user's session, which is stored in the database unless [`SESSION_FILE_PATH`](./security.md#session_file_path) is set.

User preferences that are normally saved while browsing (such as table ordering) apply only to the current request, and viewing a notification does not mark it as read.

!!! note
    Maintenance mode applies only to web UI and API requests. It does not prevent background jobs (such as scheduled scripts, data source synchronization, and housekeeping tasks) or management commands from writing to the database.

---

## MAPS_URL

!!! tip "Dynamic Configuration Parameter"

Default: `https://maps.google.com/?q=` (Google Maps)

This specifies the URL to use when presenting a map of a physical location by street address or GPS coordinates. Set this to `None` to disable the "map it" button within the UI.

**For street addresses**, the URL must accept a free-form address string appended directly to it.

**For GPS coordinates**, two formats are supported:

* **Simple prefix** (default behavior): The latitude and longitude are appended as a comma-separated pair. For example, `https://maps.google.com/?q=` produces `https://maps.google.com/?q=48.858,2.294`.
* **Coordinate placeholders**: Include `{lat}` and/or `{lon}` anywhere in the URL. Only these two literal placeholders are supported. For example:

```
MAPS_URL = "https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=16/{lat}/{lon}"
```

!!! note
    When `MAPS_URL` contains `{lat}` or `{lon}` placeholders, the "map it" button will only appear on pages with GPS coordinates — address-based map links will be suppressed, since the coordinate-format URL cannot be used with a plain address string.

---

## MAX_PAGE_SIZE

!!! tip "Dynamic Configuration Parameter"

Default: `1000`

Defines the maximum number of objects that may be returned in a single page across the web UI, REST API, and GraphQL API. Setting `MAX_PAGE_SIZE` to `0` or `None` removes the limit.

See the [REST API](../integrations/rest-api.md#pagination) and [GraphQL API](../integrations/graphql-api.md#pagination) pagination documentation for details.

---

## METRICS_ENABLED

Default: `False`

Toggle the availability Prometheus-compatible metrics at `/metrics`. See the [Prometheus Metrics](../integrations/prometheus-metrics.md) documentation for more details.

---

## PREFER_IPV4

!!! tip "Dynamic Configuration Parameter"

Default: `False`

When determining the primary IP address for a device, IPv6 is preferred over IPv4 by default. Set this to `True` to prefer IPv4 instead.

---

## QUEUE_MAPPINGS

Allows changing which queues are used internally for background tasks.

```python
QUEUE_MAPPINGS = {
    'webhook': 'low',
    'report': 'high',
    'script': 'high',
}
```

If no queue is defined the queue named `default` will be used.

---

## RELEASE_CHECK_URL

Default: `None` (disabled)

This parameter defines the URL of the repository that will be checked for new NetBox releases. When a new release is detected, a message will be displayed to administrative users on the home page. This can be set to the official repository (`'https://api.github.com/repos/netbox-community/netbox/releases'`) or a custom fork. Set this to `None` to disable automatic update checks.

!!! note
    The URL provided **must** be compatible with the [GitHub REST API](https://docs.github.com/en/rest).

---

## RQ

Default: `{}` (Empty)

This is a wrapper for passing global configuration parameters to [Django RQ](https://github.com/rq/django-rq) to customize its behavior. It is employed within NetBox primarily to alter conditions during testing.

---

## RQ_DEFAULT_TIMEOUT

Default: `300`

The maximum execution time of a background task (such as running a custom script), in seconds. This may also be expressed as a duration string such as `1h` or `30m`, which NetBox normalizes to seconds when comparing it against webhook timeouts. Set this to `-1` to disable the job timeout entirely.

!!! note
    A value of zero (or `None`) does not disable the timeout: RQ falls back to its own default of 180 seconds, and NetBox validates webhook timeouts against that value accordingly.

---

## RQ_RETRY_INTERVAL

Default: `60`

This parameter controls how frequently a failed job is retried, up to the maximum number of times specified by `RQ_RETRY_MAX`. This must be either an integer specifying the number of seconds to wait between successive attempts, or a list of such values. For example, `[60, 300, 3600]` will retry the task after 1 minute, 5 minutes, and 1 hour.

---

## RQ_RETRY_MAX

Default: `0` (retries disabled)

The maximum number of times a background task will be retried before being marked as failed.

## DISK_BASE_UNIT

Default: `1000`

The base unit for disk sizes. Set this to `1024` to use binary prefixes (MiB, GiB, etc.) instead of decimal prefixes (MB, GB, etc.).

## RAM_BASE_UNIT

Default: `1000`

The base unit for RAM sizes. Set this to `1024` to use binary prefixes (MiB, GiB, etc.) instead of decimal prefixes (MB, GB, etc.).

---

## WEBHOOK_DEFAULT_TIMEOUT

Default: `60`

The default maximum time (in seconds) to wait for a response when sending a webhook. This value is used for any webhook which does not define its own timeout. Keeping this below [`RQ_DEFAULT_TIMEOUT`](#rq_default_timeout) gives an unresponsive receiver a chance to be cut off by the request timeout rather than by termination of the background job.

This value must be an integer between 1 and 3600, and must be less than `RQ_DEFAULT_TIMEOUT`; NetBox will refuse to start otherwise. The same upper bound is enforced on the per-webhook [timeout](../models/extras/webhook.md#timeout) field.

!!! warning "Upgrading"
    If you have lowered `RQ_DEFAULT_TIMEOUT` to 60 seconds or less and have not set `WEBHOOK_DEFAULT_TIMEOUT`, NetBox will not start until you set `WEBHOOK_DEFAULT_TIMEOUT` to a value below your job timeout.

!!! note
    The timeout is applied separately to establishing the connection and to waiting for data, rather than to the request as a whole. A receiver which responds slowly but continuously can therefore keep a request open for longer than the configured value. `RQ_DEFAULT_TIMEOUT` remains the ultimate upper bound on how long a webhook job can occupy a worker.
