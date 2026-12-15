# NDX Manufacturer Mappings

A manufacturer mapping directs entries of a manufacturer in the [NetBox Data Exchange](../../features/ndx.md) catalog to a local manufacturer with a different name. For example, entries of "Cisco" can be mapped to a local manufacturer named "Cisco Systems". When an entry is imported, its manufacturer is resolved first by any mapping, then by slug, and then by name (ignoring case). A mapping ensures that existing objects of the local manufacturer can be [matched](../../features/ndx.md#matching-existing-types) to the manufacturer's entries, and that no second manufacturer is created.

## Fields

### Name

The manufacturer's name in the NDX catalog. Names are matched ignoring case, and must be unique.

### Manufacturer

The local [manufacturer](../dcim/manufacturer.md) to which the catalog's manufacturer is mapped.
