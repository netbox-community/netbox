import strawberry

from ndx.choices import *

__all__ = (
    'ImportRecordSourceEnum',
    'ImportRecordStatusEnum',
)

ImportRecordSourceEnum = strawberry.enum(ImportRecordSourceChoices.as_enum(prefix='source'))
ImportRecordStatusEnum = strawberry.enum(ImportRecordStatusChoices.as_enum(prefix='status'))
