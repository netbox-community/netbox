# NDX Import Records

An import record tracks an object (such as a device type) which was imported from (or matched to an entry in) the [NetBox Data Exchange](../../features/ndx.md) catalog. Import records are created and updated automatically when entries are imported, and are deleted along with the objects they track. A record may be deleted to stop tracking an object without affecting the object itself.

## Fields

### Object

The NetBox object created from (or matched to) the catalog entry.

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

An entry which has been retired from the catalog and can't be updated is also marked as current when an update is attempted.

Re-importing an entry marks it as current, unless its vendor's checksum is unavailable (unknown) or any of its components fail to import (check required).

### Last Imported

The date and time at which the entry was most recently imported.

### Match Method

How the object came to be tracked by the catalog entry.

| Method               | Description                                                                          |
|----------------------|--------------------------------------------------------------------------------------|
| Created              | Created by importing the entry                                                       |
| Model                | An existing object with the entry's model name (or a former model name)             |
| Model (normalized)   | An existing object with the entry's model name, ignoring case and whitespace         |
| Part number          | An existing object with the entry's part number                                      |
| Model is part number | An existing object whose model name is the entry's part number (matched by the NDX plugin only) |
| Slug                 | An existing object with the entry's slug                                             |
| Manual               | An existing object selected by a user                                                |
| Legacy               | Imported before catalog values were recorded                                         |

The component templates of an object which was created by importing its entry (or imported before catalog values were recorded) are kept in line with the catalog. Only missing templates are added to any other object.

### Catalog Values

The catalog's values for the object's fields as of the last import. A field whose local value still equals its catalog value is updated when the entry is re-imported, whereas a field which has been changed locally keeps its local value.

### Pinned Fields

Fields whose local values are kept even though they differ from the catalog. Pinning `model` keeps the object's local name should the catalog rename it. Pinned fields may be modified via the REST API.

### Conflicts

Fields whose local values differ from the catalog and which have not been pinned. Conflicts are updated whenever the object is modified.
