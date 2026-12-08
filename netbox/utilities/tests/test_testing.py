import uuid

from django.test import RequestFactory

from dcim.models import Site
from netbox.context_managers import event_tracking
from utilities.testing import TestCase


class AssertSnapshotsTakenTestCase(TestCase):

    def _update_site(self, snapshot):
        site = Site.objects.create(name='Site 1', slug='site-1')
        request = RequestFactory().get('/')
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            if snapshot:
                site.snapshot()
            site.description = 'updated'
            site.save()

    def test_update_with_snapshot_passes(self):
        with self.assertSnapshotsTaken():
            self._update_site(snapshot=True)

    def test_update_without_snapshot_fails(self):
        with self.assertRaisesMessage(AssertionError, 'No pre-change snapshot taken for dcim.Site'):
            with self.assertSnapshotsTaken():
                self._update_site(snapshot=False)
