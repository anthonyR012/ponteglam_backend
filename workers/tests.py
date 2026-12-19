from datetime import timedelta

from django.utils import timezone

from headquarters.models import HeadquarterWorker
from services.test_supplier_cancellation import SupplierWorld

URL = '/workers/api/manage-staff/{}/appointments/'


class WorkerAppointmentsTests(SupplierWorld):

    def setUp(self):
        super().setUp()
        HeadquarterWorker.objects.create(
            headquarter=self.hq, worker=self.worker, created_by_user_id=self.owner.id
        )

    def fetch(self, user, worker=None):
        self.api.force_authenticate(user)
        return self.api.get(URL.format((worker or self.worker).id))

    def test_separates_in_progress_from_upcoming(self):
        now = timezone.now()
        running = self.appointment(
            'active', start=now - timedelta(minutes=10), end=now + timedelta(minutes=20)
        )
        later = self.appointment('active', start=now + timedelta(hours=2))
        unconfirmed = self.appointment('pending', start=now + timedelta(hours=1))

        data = self.fetch(self.owner).json()['success']

        self.assertEqual(
            [item['appointment_id'] for item in data['in_progress']], [running.id]
        )
        self.assertEqual(
            [item['appointment_id'] for item in data['upcoming']],
            [unconfirmed.id, later.id],
        )

    def test_item_carries_service_client_and_status(self):
        self.client_user.full_name = 'Ana Cliente'
        self.client_user.save()
        self.appointment('active', start=timezone.now() + timedelta(hours=1))

        item = self.fetch(self.owner).json()['success']['upcoming'][0]

        self.assertEqual(item['service_name'], 'Corte')
        self.assertEqual(item['client_name'], 'Ana Cliente')
        self.assertEqual(item['status'], 'active')

    def test_excludes_cancelled_completed_finished_and_other_workers(self):
        now = timezone.now()
        self.appointment('cancelled', start=now + timedelta(hours=1))
        self.appointment('completed', start=now + timedelta(hours=2))
        self.appointment(
            'active', start=now - timedelta(hours=3), end=now - timedelta(hours=2)
        )
        self.appointment(
            'active', worker=self.anonymous_worker, start=now + timedelta(hours=1)
        )

        data = self.fetch(self.owner).json()['success']

        self.assertEqual(data, {'in_progress': [], 'upcoming': []})

    def test_other_supplier_is_denied(self):
        self.assertEqual(self.fetch(self.other).status_code, 403)

    def test_unknown_worker(self):
        self.api.force_authenticate(self.owner)
        response = self.api.get(URL.format(999999))
        self.assertEqual(response.status_code, 404)
