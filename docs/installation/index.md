# Installation

<div class="grid cards" markdown>

-   :material-clock-fast:{ .lg .middle } __Eager to Get Started?__

    ---

    Check out the [NetBox Cloud Free Plan](https://netboxlabs.com/free-netbox-cloud/)! Skip the installation process and grab your own NetBox Cloud instance, preconfigured and ready to go in minutes. Completely free!

    [:octicons-arrow-right-24: Sign Up](https://signup.netboxlabs.com/)

</div>

The installation instructions provided here have been tested to work on Ubuntu 24.04. The particular commands needed to install dependencies on other distributions may vary significantly. Unfortunately, this is outside the control of the NetBox maintainers. Please consult your distribution's documentation for assistance with any errors.

The following sections detail how to set up a new instance of NetBox:

1. [PostgreSQL database](1-postgresql.md)
2. [Redis](2-redis.md)
3. [NetBox](3-netbox.md) (Python package)
4. [uWSGI](4-uwsgi.md)
5. [HTTP server](5-http-server.md)
6. [LDAP authentication](6-ldap.md) (optional)

## Requirements

| Dependency | Supported Versions |
|------------|--------------------|
| Python     | 3.12, 3.13, 3.14   |
| PostgreSQL | 15+                |
| Redis      | 6.0+               |

!!! warning "Python 3.12 and 3.13 are deprecated"
    Support for Python 3.12 and 3.13 is deprecated as of NetBox v4.8 and will be removed in NetBox v5.0, which will require Python 3.14 or later. New deployments should use Python 3.14.

!!! warning "PostgreSQL 15 is deprecated"
    Support for PostgreSQL 15 is deprecated as of NetBox v4.8 and will be removed in NetBox v5.0, which will require PostgreSQL 16 or later. New deployments should use PostgreSQL 16 or later.

!!! warning "Redis versions older than 7.2 are deprecated"
    Support for Redis versions older than 7.2 is deprecated as of NetBox v4.8 and will be removed in NetBox v5.0, which will require Redis 7.2 or later. New deployments should use Redis 7.2 or later.

Below is a simplified overview of the NetBox application stack for reference:

```mermaid
flowchart TB
    nginx["<span style='color:#fff'><b>nginx / Apache</b><br/>HTTP reverse proxy</span>"]:::red
    uwsgi["<span style='color:#fff'><b>uWSGI</b><br/>WSGI application server</span>"]:::orange
    rqworker["<span style='color:#fff'><b>rqworker</b><br/>Background worker</span>"]:::pink
    netbox["<span style='color:#fff'><b>NetBox</b><br/>Django application</span>"]:::blue
    django["<span style='color:#fff'><b>Django</b><br/>Python application framework</span>"]:::green
    storage["<span style='color:#fff'><b>Storage Driver</b><br/>Static asset storage</span>"]:::gray
    postgres["<span style='color:#fff'><b>PostgreSQL</b><br/>Relational database</span>"]:::teal
    redis["<span style='color:#fff'><b>Redis</b><br/>In-memory store</span>"]:::purple

    nginx --> uwsgi
    nginx --> storage
    uwsgi --> netbox
    rqworker --> netbox
    netbox --> django
    django --> postgres
    django --> redis

    classDef red fill:#b91c1c,stroke:#7f1d1d,color:#fff
    classDef orange fill:#c2410c,stroke:#7c2d12,color:#fff
    classDef pink fill:#a21caf,stroke:#701a75,color:#fff
    classDef blue fill:#1d4ed8,stroke:#1e3a8a,color:#fff
    classDef green fill:#15803d,stroke:#14532d,color:#fff
    classDef gray fill:#4b5563,stroke:#1f2937,color:#fff
    classDef teal fill:#0f766e,stroke:#134e4a,color:#fff
    classDef purple fill:#6d28d9,stroke:#4c1d95,color:#fff
```

### Web Browsers

The NetBox web UI supports the following browsers. These are the minimum browser versions that [Tabler](https://docs.tabler.io/ui/getting-started/browser-support), the UI framework NetBox is built on, supports.

| Browser | Minimum Version |
|---------|-----------------|
| Chrome  | 123             |
| Edge    | 123             |
| Firefox | 128             |
| Safari  | 17.5            |

This covers Safari on iOS 17.5 and later, and other browsers built on Chromium 123 or later, such as Opera 109 and Samsung Internet 27.

## Upgrading

If you are upgrading from an existing installation, please consult the [upgrading guide](upgrading.md).
