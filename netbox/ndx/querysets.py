from utilities.querysets import RestrictedQuerySet

__all__ = (
    'EnrichmentQuerySet',
    'ProvenanceQuerySet',
)


class EnrichmentQuerySet(RestrictedQuerySet):

    def restrict(self, user, action='view'):
        """
        Enrichment data is subject to the permissions of its import record.
        """
        from ndx.models import ImportRecord

        return self.filter(import_record__in=ImportRecord.objects.restrict(user, action))


class ProvenanceQuerySet(RestrictedQuerySet):

    def restrict(self, user, action='view'):
        """
        Provenance is subject to the permissions of its enrichment's import record.
        """
        from ndx.models import ImportRecord

        return self.filter(enrichment__import_record__in=ImportRecord.objects.restrict(user, action))
