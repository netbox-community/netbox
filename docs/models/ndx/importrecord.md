# NDX Import Records

An import record tracks an object (such as a device type) which was imported from the [NetBox Data Exchange](../../features/ndx.md) catalog. Import records are created and updated automatically when entries are imported, and are deleted along with the objects they track. A record may be deleted to stop tracking an object without affecting the object itself.

## Fields

### Object

The NetBox object created from the catalog entry.

### NDX ID

The catalog's unique identifier for the entry, in the form `<vendor slug>/<slug>`.

### Entry Type

The type of catalog entry (e.g. `device-type`, `module-type`, or `rack-type`).

### Vendor Slug

The catalog's identifier for the entry's vendor.

### Source

The origin of the catalog entry: NetBox Labs, the community device type library, or both.

### Checksum

The catalog's checksum for the entry's vendor at the time of import. This is used to detect updates.

### Status

Whether the entry is current with the catalog. The status is set when the entry is imported, and updated by each catalog sync. The catalog reports a checksum for each vendor rather than for each entry, so a changed checksum indicates that an entry may have changed.

| Status         | Description                                                                                                       |
|----------------|-------------------------------------------------------------------------------------------------------------------|
| Current        | The entry's checksum matches its vendor's current checksum                                                       |
| Check required | The vendor's catalog has changed since the entry was imported, no checksum was recorded when it was imported, or some of its components failed to import |
| Unknown        | The entry hasn't been compared with the catalog since it was imported without a checksum, or its vendor no longer appears in the catalog |

Re-importing an entry marks it as current, unless its vendor's checksum is unavailable (unknown) or any of its components fail to import (check required).

### Last Imported

The date and time at which the entry was most recently imported.
