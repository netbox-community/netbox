# Jobs

The Job model is used to schedule and record the execution of [background tasks](../../features/background-jobs.md).

## Fields

### Object Type

The type of object (model) associated with this job.

### Name

The name or other identifier of the NetBox object with which the job is associated.

### Source

!!! info "This field was introduced in NetBox v4.8."

The application which provides the job: `netbox` for a built-in job, or the plugin's application label (for example, `netbox_scripts`). It is recorded when the job is enqueued, and is retained if the plugin is later removed. It is empty if the source is unknown.

### System Job

!!! info "This field was introduced in NetBox v4.8."

Whether the job is classified as a [system job](../../plugins/development/background-jobs.md#system-jobs). This is independent of its source and assigned object. The value is unknown when no classification was recorded, including for jobs created before NetBox v4.8.

### Created

The date and time at which the job itself was created.

### Scheduled

The date and time at which the job is/was scheduled to execute (if not submitted for immediate execution at the time of creation).

### Interval

The interval (in minutes) at which a scheduled job should re-execute.

### Completed

The date and time at which the job completed (if complete).

### Execution Time

The amount of time the job spent executing, calculated as the difference between its start and completion times. This is populated only once a started job has completed.

### User

The user who created the job. If this user is deleted before execution, the job fails without running. Jobs already in progress retain their outcome. In either case, recurring jobs are not rescheduled.

### Status

The job's current status. Potential values include:

| Value | Description |
|-------|-------------|
| Pending | Awaiting execution by an RQ worker process |
| Scheduled | Scheduled for a future date/time |
| Running | Currently executing |
| Completed | Successfully completed |
| Failed | The job did not complete successfully |
| Errored | An unexpected error was encountered during execution |

### Access

The job's access class, which determines which users may access the job in addition to the permissions assigned for jobs. It is set by the job runner when the job is created. Superusers can access all jobs regardless of access class.

| Value | Who can access the job |
|-------|------------------------|
| Requester | Only the user who created the job |
| Object | Only users permitted to view the job's assigned object |
| Shared | Any user permitted to view jobs |

### Lifetime

!!! info "This field was introduced in NetBox v4.8."

The amount of time (in minutes) for which the job is retained after it has finished. It is set by the job runner when the job is created. A job without a lifetime is retained until it is purged under [`JOB_RETENTION`](../../configuration/miscellaneous.md#job_retention).

### Expires

!!! info "This field was introduced in NetBox v4.8."

The date and time at which the job expires, calculated from its completion time and lifetime. An expired job is removed by the next hourly cleanup run. This is populated only once a job with a lifetime has finished.

### Data

Any data associated with the job, such as [initial data](../../plugins/development/background-jobs.md#initial-job-data) supplied when it is enqueued, or log output recorded during its execution.

### Parent

!!! info "This field was introduced in NetBox v4.8."

The job which enqueued this job (if any). A parent does not wait for its children, and its status is independent of theirs. If the parent is deleted, its children are retained without a parent.

### Job ID

The job's UUID, used for unique identification within a queue.
