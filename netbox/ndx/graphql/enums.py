import strawberry

from ndx.choices import *

__all__ = (
    'ImportRecordMatchEnum',
    'ImportRecordSourceEnum',
    'ImportRecordStatusEnum',
)

ImportRecordMatchEnum = strawberry.enum(ImportRecordMatchChoices.as_enum(prefix='match'))
ImportRecordSourceEnum = strawberry.enum(ImportRecordSourceChoices.as_enum(prefix='source'))
ImportRecordStatusEnum = strawberry.enum(ImportRecordStatusChoices.as_enum(prefix='status'))
