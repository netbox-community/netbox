# Background Jobs

NetBox plugins can defer certain operations by enqueuing [background jobs](../../features/background-jobs.md), which are executed asynchronously by background workers. This is helpful for decoupling long-running processes from the user-facing request-response cycle.

For example, your plugin might need to fetch data from a remote system. Depending on the amount of data and the responsiveness of the remote server, this could take a few minutes. Deferring this task to a queued job ensures that it can be completed in the background, without interrupting the user. The data it fetches can be made available once the job has completed.

## Job Runners

A background job implements a basic [Job](../../models/core/job.md) executor for all kinds of tasks. It has logic implemented to handle the management of the associated job object, rescheduling of periodic jobs in the given interval and error handling. Adding custom jobs is done by subclassing NetBox's `JobRunner` class.

::: netbox.jobs.JobRunner

#### Example

```python title="jobs.py"
from netbox.jobs import JobRunner

class MyTestJob(JobRunner):
    class Meta:
        name = "My Test Job"

    def run(self, *args, **kwargs):
        obj = self.job.object
        # your logic goes here
```

Completed jobs will have their status updated to "completed" by default, or "errored" if an unhandled exception was raised by the `run()` method. To intentionally mark a job as failed, raise the `core.exceptions.JobFailed` exception. (Note that "failed" differs from "errored" in that a failure may be expected under certain conditions, whereas an error is not.)

You can schedule the background job from within your code (e.g. from a model's `save()` method or a view) by calling `MyTestJob.enqueue()`. This method passes through all arguments to `Job.enqueue()`. However, no `name` argument must be passed, as the background job name will be used instead.

Any other keyword arguments passed to `enqueue()` are passed to `run()`, except those consumed by `Job.enqueue()` or by RQ, which don't reach it when the job runs in the background. These include `access`, `immediate`, `instance`, `interval`, `is_system`, `job_data`, `lifetime`, `name`, `notifications`, `parent`, `queue_name`, `schedule_at`, `source`, `user`, RQ options such as `job_timeout`, `rate_limit`, and `repeat`, and `args` and `kwargs`, which RQ treats as the job's explicit arguments. (A job enqueued with `immediate=True` is run directly, so it does receive RQ options.) `JobRunner.reserved_kwargs()` returns the complete set. A warning is raised when a runner's `run()` method accepts any of these names.

!!! tip
    A set of predefined intervals is available at `core.choices.JobIntervalChoices` for convenience.

### Attributes

`JobRunner` attributes are defined under a class named `Meta` within the job. These are optional, but encouraged.

#### `name`

This is the human-friendly names of your background job. If omitted, the class name will be used.

#### `source`

The [source](../../models/core/job.md#source) recorded on jobs created by this runner. If omitted, this is the label of the application containing the runner's module, or `netbox` for a built-in runner. If the source cannot be determined, it is left empty. The default may be overridden for an individual job by passing `source` to `enqueue()`. Recurring jobs retain known source and [system job](#system-jobs) values. Unknown values are resolved when the next run is enqueued.

!!! note
    The `source` and `is_system` arguments of `enqueue()` are recorded on the job, and are not passed to `run()`. Both are available as attributes of `self.job`.

#### `access`

The default [access class](../../models/core/job.md#access) for jobs created by this runner, which determines which users may access them in addition to the permissions assigned for jobs. Choices are defined in `core.choices.JobAccessChoices`:

| Access class | Who can access the job |
|---|---|
| `requester` | Only the user who created the job |
| `object` | Only users permitted to view the job's assigned object |
| `shared` | Any user permitted to view jobs (default) |

A job with the `object` access class must be assigned to an object: calling `enqueue()` without an `instance` raises a `ValueError`. The default may be overridden for an individual job by passing `access` to `enqueue()`.

!!! warning
    A subclass of a job runner which declares its own `Meta` class does not inherit the parent's `access`, `lifetime` or `source`: they fall back to `shared`, no lifetime and the application containing the subclass's module, respectively. Either subclass the parent's `Meta` (e.g. `class Meta(ScriptJob.Meta)`) or declare them again.

```python
from core.choices import JobAccessChoices
from netbox.jobs import JobRunner

class MyTestJob(JobRunner):
    class Meta:
        name = "My Test Job"
        access = JobAccessChoices.ACCESS_OBJECT
```

#### `lifetime`

The default [lifetime](../../features/background-jobs.md#job-lifetime) for jobs created by this runner, in minutes. Once a job has finished, it is deleted automatically when its lifetime runs out, regardless of [`JOB_RETENTION`](../../configuration/miscellaneous.md#job_retention). If omitted, jobs are subject only to `JOB_RETENTION`. The default may be overridden for an individual job by passing `lifetime` to `enqueue()`, or disabled by passing `lifetime=None`.

```python
from core.choices import JobIntervalChoices
from netbox.jobs import JobRunner

class MyTestJob(JobRunner):
    class Meta:
        name = "My Test Job"
        lifetime = JobIntervalChoices.INTERVAL_DAILY
```

### Logging

A Python logger is instantiated by the runner for each job. It can be utilized within a job's `run()` method as needed:

```python
def run(self, *args, **kwargs):
    obj = MyModel.objects.get(pk=kwargs.get('pk'))
    self.logger.info("Retrieved object {obj}")
```

Four of the standard Python logging levels are supported:

* `debug()`
* `info()`
* `warning()`
* `error()`

Log entries recorded using the runner's logger will be saved in the job's log in the database in addition to being processed by other [system logging handlers](../../configuration/system.md#logging).

### Jobs running for Model instances

A Job can be executed for a specific instance of a Model.
To enable this functionality, the model must include the `JobsMixin`.

When enqueuing a Job, you can associate it with a particular instance by passing that instance to the `instance` parameter.

### Scheduled Jobs

As described above, jobs can be scheduled for immediate execution or at any later time using the `enqueue()` method. However, for management purposes, the `enqueue_once()` method allows a job to be scheduled exactly once avoiding duplicates. If a job is already scheduled for a particular instance, a second one won't be scheduled, respecting thread safety. An example use case would be to schedule a periodic task that is bound to an instance in general, but not to any event of that instance (such as updates). The parameters of the `enqueue_once()` method are identical to those of `enqueue()`.

`enqueue_once()` replaces an existing job if the requested execution time or interval changes, or if the job is overdue and its scheduled RQ task can no longer run.

If validation fails or the replacement transaction rolls back, the original job and any existing RQ task are preserved.

!!! tip
    It is not forbidden to `enqueue()` additional jobs while an interval schedule is active. An example use of this would be to schedule a periodic daily synchronization, but also trigger additional synchronizations on demand when the user presses a button.

#### Example

```python title="models.py"
from django.db import models
from core.choices import JobIntervalChoices
from netbox.models import NetBoxModel
from netbox.models.features import JobsMixin
from .jobs import MyTestJob

class MyModel(JobsMixin, NetBoxModel):
    foo = models.CharField()

    def save(self, *args, **kwargs):
        MyTestJob.enqueue_once(instance=self, interval=JobIntervalChoices.INTERVAL_HOURLY)
        return super().save(*args, **kwargs)

    def sync(self):
        MyTestJob.enqueue(instance=self)
```


### Child Jobs

!!! info "This feature was introduced in NetBox v4.8."

Pass `parent=self.job` to `enqueue()` or `enqueue_once()` when creating child jobs. Direct children appear on the generic job detail page and can be filtered by `parent_id` in the UI and REST API. Recurring jobs retain their parent; reusing an existing job leaves its parent unchanged.

This records only where a job came from: a parent does not wait for its children, and its status is not affected by theirs. Deleting a parent leaves its children in place, without a parent.

#### Example

```python title="jobs.py"
from netbox.jobs import JobRunner
from .models import MyModel


class NightlySweepJob(JobRunner):

    def run(self, *args, **kwargs):
        for obj in MyModel.objects.all():
            MyTestJob.enqueue(instance=obj, parent=self.job)
```

### Initial Job Data

!!! info "This feature was introduced in NetBox v4.8."

Pass `job_data` to `enqueue()` or `enqueue_once()` to initialize the job's [data](../../models/core/job.md#data). It is saved with the job, before an immediate job runs or a queued one reaches a worker. It is available to the runner as `self.job.data`, and is not passed to `run()`. The value must be JSON-serializable. The runner receives the stored value, so values such as datetimes and UUIDs arrive as strings, and later changes to the passed value don't affect the job.

Recurring jobs do not carry it to their next occurrence, and reusing an existing job with `enqueue_once()` leaves the job's data unchanged.

#### Example

```python
MyTestJob.enqueue(job_data={'revision': 1})
```

### Result URLs

Use `core.utils.register_job_result_url()` to link jobs to your plugin's result page. Pass a model class or an `<app_label>.<model_name>` string, and optionally a `job_name`. The function receives a `Job` and returns a URL, or `None` to try the next fallback.

NetBox tries the registration for the model and job name first, then the model alone, then the generic Job view. Each model/name pair can be registered only once.

`NoReverseMatch` and `ObjectDoesNotExist` are logged as warnings; any other exception is logged as an error with its traceback. Either way, the function is treated as having returned `None`. If your function uses `job.object`, handle it being `None` after deletion.

The URL is cached on each `Job` instance. Later changes to that instance do not update the cached URL.

#### Example

```python title="jobs.py"
from django.urls import reverse
from core.utils import register_job_result_url
from .models import MyModel

@register_job_result_url(MyModel, job_name='My Test Job')
def my_test_job_result_url(job):
    return reverse('plugins:my_plugin:mymodel_results', args=[job.object_id])
```

!!! note
    As with [system jobs](#system-jobs), ensure that any such functions are imported on initialization. Otherwise, they won't be registered.

### System Jobs

Some plugins may implement background jobs that are decoupled from the request/response cycle. Typical use cases would be housekeeping tasks or synchronization jobs. These can be registered as _system jobs_ using the `system_job()` decorator. The job interval must be passed as an integer (in minutes) when registering a system job. System jobs are scheduled automatically when the RQ worker (`manage.py rqworker`) is run.

By default, jobs created by a registered runner are marked as [system jobs](../../models/core/job.md#system-job), whatever their source or assigned object. A subclass of a registered runner is not marked unless it is registered too. A job created by calling `Job.enqueue()` directly has no source or classification unless they are passed to it.

#### Example

```python title="jobs.py"
from core.choices import JobIntervalChoices
from netbox.jobs import JobRunner, system_job
from .models import MyModel

# Specify a predefined choice or an integer indicating
# the number of minutes between job executions
@system_job(interval=JobIntervalChoices.INTERVAL_HOURLY)
class MyHousekeepingJob(JobRunner):
    class Meta:
        name = "My Housekeeping Job"

    def run(self, *args, **kwargs):
        MyModel.objects.filter(foo='bar').delete()
```

!!! note
    Ensure that any system jobs are imported on initialization. Otherwise, they won't be registered. This can be achieved by extending the PluginConfig's `ready()` method. For example:

    ```python
    def ready(self):
        super().ready()

        from .jobs import MyHousekeepingJob
    ```

## Task queues

Three task queues of differing priority are defined by default:

* High
* Default
* Low

Any tasks in the "high" queue are completed before the default queue is checked, and any tasks in the default queue are completed before those in the "low" queue.

Plugins can also add custom queues for their own needs by setting the `queues` attribute under the PluginConfig class. An example is included below:

```python
class MyPluginConfig(PluginConfig):
    name = 'myplugin'
    ...
    queues = [
        'foo',
        'bar',
    ]
```

The `PluginConfig` above creates two custom queues with the following names `my_plugin.foo` and `my_plugin.bar`. (The plugin's name is prepended to each queue to avoid conflicts between plugins.)

!!! warning "Configuring the RQ worker process"
    By default, NetBox's RQ worker process only services the high, default, and low queues. Plugins which introduce custom queues should advise users to either reconfigure the default worker, or run a dedicated worker specifying the necessary queues. For example:
    
    ```
    python manage.py rqworker my_plugin.foo my_plugin.bar
    ```
