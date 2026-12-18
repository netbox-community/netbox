import signal
import uuid
from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase

from dcim.models import Site
from netbox.context_managers import event_tracking
from utilities.testing import TestCase
from utilities.testing.mixins import RQQueueTestMixin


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


class RQQueueTestMixinTestCase(SimpleTestCase):

    def test_run_rq_jobs_restores_signal_handlers_on_error(self):
        handlers = {
            signal.SIGINT: signal.SIG_IGN,
            signal.SIGTERM: signal.default_int_handler,
        }
        for signum, handler in handlers.items():
            previous_handler = signal.signal(signum, handler)
            if previous_handler is not None:
                self.addCleanup(signal.signal, signum, previous_handler)

        def replace_handlers_and_fail(*, burst):
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            raise RuntimeError('Worker failed')

        with patch('utilities.testing.mixins.get_worker') as get_worker:
            get_worker.return_value.work.side_effect = replace_handlers_and_fail
            with self.assertRaisesRegex(RuntimeError, 'Worker failed'):
                RQQueueTestMixin().run_rq_jobs()

        self.assertEqual({signum: signal.getsignal(signum) for signum in handlers}, handlers)
