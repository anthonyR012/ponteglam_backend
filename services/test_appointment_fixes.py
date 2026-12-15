import threading
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from notifications import tasks as notification_tasks
from services import models
from transactions import models as transaction_models
from users.models import User
from workers.models import Worker


def make_world():
    client_user = User.objects.create_user(username='cliente', password='x')
    worker_user = User.objects.create_user(username='proveedor', password='x')
    worker = Worker.objects.create(user=worker_user, created_by_user_id=worker_user.id)
    service = models.Service.objects.create(
        name='Corte', description='Corte', confirmation_in=5, remember_in=30,
        only_home_service=False, price=50000, created_by_user_id=worker_user.id,
    )
    return client_user, worker_user, worker, service


def make_appointment(user, worker, service, status, payment=models.Appointment.PAYMENT_CASH,
                     start=None, end=None):
    start = start or timezone.now() + timedelta(days=1)
    end = end or start + timedelta(hours=1)
    appointment = models.Appointment.objects.create(
        confirmation_in=start, remember_in=start, price=50000, status=status,
        payment_method=payment, user=user, created_by_user_id=user.id,
    )
    models.AppointmentService.objects.create(
        appointment=appointment, service=service, worker=worker,
        start_time=start, end_time=end, created_by_user_id=user.id,
    )
    return appointment


class StatusDescriptionTests(TestCase):

    def setUp(self):
        self.user, self.worker_user, self.worker, self.service = make_world()

    def test_description_follows_status_not_state(self):
        expected = {
            models.Appointment.STATUS_COMPLETED: 'Completada',
            models.Appointment.STATUS_CANCELLED: 'Cancelada',
            models.Appointment.STATUS_ACTIVE: 'Activa',
        }
        for status, text in expected.items():
            appointment = make_appointment(self.user, self.worker, self.service, status)
            self.assertEqual(appointment.status_description(), text)

    def test_pending_cash_vs_card(self):
        cash = make_appointment(self.user, self.worker, self.service, 'pending')
        card = make_appointment(
            self.user, self.worker, self.service, 'pending',
            payment=models.Appointment.PAYMENT_CARD,
        )
        self.assertEqual(cash.status_description(), 'Pendiente por confirmar')
        self.assertEqual(card.status_description(), 'Pendiente de pago')

    def test_active_inside_window_is_en_curso(self):
        now = timezone.now()
        appointment = make_appointment(
            self.user, self.worker, self.service, 'active',
            start=now - timedelta(minutes=10), end=now + timedelta(minutes=30),
        )
        self.assertEqual(appointment.status_description(), 'En curso')

    def test_serialized_detail_uses_status(self):
        from services.api.serializers import AppointmentDetailSerializer
        appointment = make_appointment(self.user, self.worker, self.service, 'completed')
        data = AppointmentDetailSerializer(appointment, context={}).data
        self.assertEqual(data['state_description'], 'Completada')


class CanCancelTests(TestCase):

    def setUp(self):
        self.user, self.worker_user, self.worker, self.service = make_world()
        self.appointment = make_appointment(self.user, self.worker, self.service, 'active')

    def _data(self, serializer_cls, context):
        return serializer_cls(self.appointment, context=context).data

    def test_client_can_cancel_supplier_needs_a_user(self):
        # Como proveedor, sin usuario autenticado en el contexto no se ofrece cancelar.
        from services.api.serializers import (
            AppointmentDetailSerializer, AppointmentListSerializer,
        )
        for cls in (AppointmentDetailSerializer, AppointmentListSerializer):
            self.assertTrue(self._data(cls, {})['can_cancel'])
            self.assertFalse(self._data(cls, {'as_supplier': True})['can_cancel'])

    def test_supplier_list_endpoint_offers_cancel_to_authorized_supplier(self):
        # Antes (hallazgo 3) el proveedor nunca veía Cancelar; ahora lo ve si es el
        # trabajador asignado o el dueño y la cita aún no empezó.
        client = APIClient()
        client.force_authenticate(self.worker_user)
        response = client.get(
            '/services/api/supplier-appointments/',
            {'service_id': self.service.id, 'status': 'upcoming'},
        )
        self.assertEqual(response.status_code, 200, response.content)
        rows = response.json()['success']
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]['can_cancel'])

    def test_client_list_endpoint_keeps_cancel(self):
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.get('/services/api/list-appointments/', {'filter': 'upcoming'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'][0]['can_cancel'])


class ConfirmCashTests(TestCase):

    def setUp(self):
        self.user, self.worker_user, self.worker, self.service = make_world()
        self.client_api = APIClient()
        self.client_api.force_authenticate(self.worker_user)
        patcher = mock.patch('services.api.views.notification_tasks')
        self.tasks = patcher.start()
        self.addCleanup(patcher.stop)

    def _confirm(self, appointment, api=None):
        return (api or self.client_api).patch(
            f'/services/api/confirm-cash-appointment/{appointment.id}/'
        )

    def test_pending_becomes_active(self):
        appointment = make_appointment(self.user, self.worker, self.service, 'pending')
        response = self._confirm(appointment)
        self.assertEqual(response.status_code, 200, response.content)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'active')
        self.assertEqual(appointment.transactions.count(), 0)
        self.assertTrue(appointment.traceability.filter(new_state='active').exists())

    def test_active_registers_cash_without_changing_status(self):
        appointment = make_appointment(self.user, self.worker, self.service, 'active')
        before = self.client_api.get(
            '/services/api/supplier-appointments/',
            {'service_id': self.service.id},
        ).json()['success'][0]
        self.assertTrue(before['can_confirm_cash'])

        response = self._confirm(appointment)
        self.assertEqual(response.status_code, 200, response.content)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'active')
        payment = appointment.transactions.get()
        self.assertEqual(payment.type, transaction_models.Transaction.TYPE_PAYMENT)
        self.assertEqual(payment.status, 'completed')
        self.assertEqual(payment.amount, appointment.price)
        body = response.json()['success']
        self.assertTrue(body['cash_received'])
        self.assertFalse(body['can_confirm_cash'])

    def test_completed_registers_cash(self):
        appointment = make_appointment(self.user, self.worker, self.service, 'completed')
        response = self._confirm(appointment)
        self.assertEqual(response.status_code, 200)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'completed')
        self.assertEqual(appointment.transactions.count(), 1)

    def test_idempotent(self):
        appointment = make_appointment(self.user, self.worker, self.service, 'completed')
        self.assertEqual(self._confirm(appointment).status_code, 200)
        self.assertEqual(self._confirm(appointment).status_code, 200)
        self.assertEqual(appointment.transactions.count(), 1)
        self.assertEqual(
            appointment.traceability.filter(change_reason='Pago en efectivo recibido').count(), 1
        )

    def test_card_payment_rejected(self):
        appointment = make_appointment(
            self.user, self.worker, self.service, 'active',
            payment=models.Appointment.PAYMENT_CARD,
        )
        self.assertEqual(self._confirm(appointment).status_code, 400)
        self.assertEqual(appointment.transactions.count(), 0)

    def test_cancelled_rejected(self):
        appointment = make_appointment(self.user, self.worker, self.service, 'cancelled')
        self.assertEqual(self._confirm(appointment).status_code, 400)

    def test_other_worker_forbidden(self):
        other_user = User.objects.create_user(username='otro', password='x')
        Worker.objects.create(user=other_user, created_by_user_id=other_user.id)
        appointment = make_appointment(self.user, self.worker, self.service, 'active')
        api = APIClient()
        api.force_authenticate(other_user)
        self.assertEqual(self._confirm(appointment, api).status_code, 403)
        self.assertEqual(appointment.transactions.count(), 0)

    def test_client_without_worker_profile_forbidden(self):
        appointment = make_appointment(self.user, self.worker, self.service, 'active')
        api = APIClient()
        api.force_authenticate(self.user)
        self.assertEqual(self._confirm(appointment, api).status_code, 403)

    def test_client_never_sees_can_confirm_cash(self):
        make_appointment(self.user, self.worker, self.service, 'active')
        api = APIClient()
        api.force_authenticate(self.user)
        row = api.get('/services/api/list-appointments/', {'filter': 'upcoming'}).json()['success'][0]
        self.assertFalse(row['can_confirm_cash'])


class CashButtonVisibilityTests(TestCase):

    def setUp(self):
        self.client_user = User.objects.create_user(username='cliente', password='x')
        self.owner = User.objects.create_user(username='dueno', password='x')
        self.worker_user = User.objects.create_user(username='trabajador', password='x')
        self.worker = Worker.objects.create(user=self.worker_user, created_by_user_id=self.owner.id)
        self.service = models.Service.objects.create(
            name='Corte', description='Corte', confirmation_in=5, remember_in=30,
            only_home_service=False, price=50000, created_by_user_id=self.owner.id,
        )
        self.appointment = make_appointment(self.client_user, self.worker, self.service, 'active')

    def _supplier_row(self, user):
        api = APIClient()
        api.force_authenticate(user)
        response = api.get('/services/api/supplier-appointments/', {'service_id': self.service.id})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['success'][0]

    def test_worker_who_does_not_own_the_service_cannot_list_it(self):
        api = APIClient()
        api.force_authenticate(self.worker_user)
        response = api.get('/services/api/supplier-appointments/', {'service_id': self.service.id})
        self.assertEqual(response.status_code, 404)

    def test_owner_who_is_not_the_worker_does_not_see_button(self):
        self.assertFalse(self._supplier_row(self.owner)['can_confirm_cash'])

    def test_owner_confirm_is_rejected_with_server_message(self):
        api = APIClient()
        api.force_authenticate(self.owner)
        response = api.patch(f'/services/api/confirm-cash-appointment/{self.appointment.id}/')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error'], 'No tienes un perfil de trabajador.')
        self.assertEqual(self.appointment.transactions.count(), 0)

    def test_worker_who_owns_the_service_sees_button(self):
        self.service.created_by_user_id = self.worker_user.id
        self.service.save()
        self.assertTrue(self._supplier_row(self.worker_user)['can_confirm_cash'])

    def test_other_worker_of_same_owner_does_not_see_button(self):
        other_user = User.objects.create_user(username='otro_trabajador', password='x')
        Worker.objects.create(user=other_user, created_by_user_id=self.owner.id)
        self.assertFalse(models.Appointment.objects.get(pk=self.appointment.pk).can_confirm_cash(other_user))
        self.assertTrue(self.appointment.can_confirm_cash(self.worker_user))

    def test_serializer_without_request_never_offers_button(self):
        from services.api.serializers import AppointmentDetailSerializer
        data = AppointmentDetailSerializer(self.appointment, context={'as_supplier': True}).data
        self.assertFalse(data['can_confirm_cash'])

    def test_anonymous_user_not_assigned(self):
        from django.contrib.auth.models import AnonymousUser
        self.assertFalse(self.appointment.is_assigned_to(AnonymousUser()))
        self.assertFalse(self.appointment.is_assigned_to(None))


class OverdueSweeperTests(TestCase):

    def setUp(self):
        self.user, self.worker_user, self.worker, self.service = make_world()

    def _overdue(self, status='active'):
        now = timezone.now()
        return make_appointment(
            self.user, self.worker, self.service, status,
            start=now - timedelta(hours=2), end=now - timedelta(minutes=30),
        )

    def test_overdue_active_gets_completed(self):
        appointment = self._overdue()
        with mock.patch.object(notification_tasks, '_send_push_to_user'):
            result = notification_tasks.complete_overdue_appointments()
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'completed')
        self.assertIn('1', result)
        self.assertTrue(appointment.traceability.filter(new_state='completed').exists())

    def test_idempotent_second_run_does_nothing(self):
        appointment = self._overdue()
        with mock.patch.object(notification_tasks, '_send_push_to_user'):
            notification_tasks.complete_overdue_appointments()
            result = notification_tasks.complete_overdue_appointments()
        self.assertIn('0', result)
        self.assertEqual(appointment.traceability.filter(new_state='completed').count(), 1)

    def test_future_pending_and_cancelled_untouched(self):
        future = make_appointment(self.user, self.worker, self.service, 'active')
        pending = self._overdue('pending')
        cancelled = self._overdue('cancelled')
        with mock.patch.object(notification_tasks, '_send_push_to_user'):
            notification_tasks.complete_overdue_appointments()
        for appointment, expected in ((future, 'active'), (pending, 'pending'), (cancelled, 'cancelled')):
            appointment.refresh_from_db()
            self.assertEqual(appointment.status, expected)

    def test_rating_and_cash_notifications_created_once(self):
        appointment = self._overdue()
        with mock.patch.object(notification_tasks, '_send_push_to_user'):
            notification_tasks.complete_overdue_appointments()
            notification_tasks.auto_complete_appointment(appointment.id)
        from notifications.models import UserNotification
        self.assertEqual(
            UserNotification.objects.filter(user=self.user, notification__title__startswith='¿Cómo').count(), 1
        )
        self.assertEqual(
            UserNotification.objects.filter(user=self.worker_user, notification__title__startswith='Confirma').count(), 1
        )

    def test_manager_query(self):
        overdue = self._overdue()
        make_appointment(self.user, self.worker, self.service, 'active')
        self.assertEqual(list(models.Appointment.objects.overdue_active()), [overdue])


class CreateAppointmentTests(TestCase):

    def setUp(self):
        self.user, self.worker_user, self.worker, self.service = make_world()
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.start = timezone.now() + timedelta(days=1)

    def _payload(self, start=None, worker_id=None):
        start = start or self.start
        return {
            'service_id': self.service.id,
            'worker_id': worker_id or self.worker.id,
            'start_time': start.isoformat(),
            'end_time': (start + timedelta(hours=1)).isoformat(),
            'payment_method': 'cash',
        }

    def test_creates_and_schedules_only_after_commit(self):
        with mock.patch('services.api.views._schedule_appointment_notifications') as schedule:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                response = self.api.post('/services/api/create-appointment/', self._payload(), format='json')
            self.assertEqual(response.status_code, 201, response.content)
            schedule.assert_not_called()
            self.assertEqual(len(callbacks), 1)
            callbacks[0]()
            schedule.assert_called_once()
        appointment = models.Appointment.objects.get(pk=response.json()['appointment_id'])
        self.assertEqual(appointment.status, 'pending')
        self.assertTrue(appointment.traceability.filter(change_reason='Cita creada').exists())

    def test_scheduling_failure_does_not_break_response(self):
        with mock.patch(
            'services.api.views._schedule_appointment_notifications', side_effect=RuntimeError('redis')
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.api.post('/services/api/create-appointment/', self._payload(), format='json')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(models.Appointment.objects.count(), 1)

    def test_unknown_worker_returns_404_and_no_appointment(self):
        response = self.api.post(
            '/services/api/create-appointment/', self._payload(worker_id=999999), format='json'
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(models.Appointment.objects.count(), 0)

    def test_second_booking_same_worker_slot_rejected(self):
        with mock.patch('services.api.views._schedule_appointment_notifications'):
            first = self.api.post('/services/api/create-appointment/', self._payload(), format='json')
            other = User.objects.create_user(username='otro_cliente', password='x')
            api2 = APIClient()
            api2.force_authenticate(other)
            second = api2.post('/services/api/create-appointment/', self._payload(), format='json')
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 400)
        self.assertEqual(models.Appointment.objects.count(), 1)

    def test_unknown_service_still_404(self):
        payload = self._payload()
        payload['service_id'] = 999999
        response = self.api.post('/services/api/create-appointment/', payload, format='json')
        self.assertEqual(response.status_code, 404)


class ConcurrentBookingTests(TransactionTestCase):

    def test_parallel_requests_same_slot_only_one_succeeds(self):
        _, _, worker, service = make_world()
        start = timezone.now() + timedelta(days=2)
        users = [User.objects.create_user(username=f'c{i}', password='x') for i in range(4)]
        barrier = threading.Barrier(len(users))
        codes = []

        def book(user):
            try:
                api = APIClient()
                api.force_authenticate(user)
                barrier.wait(timeout=10)
                response = api.post('/services/api/create-appointment/', {
                    'service_id': service.id, 'worker_id': worker.id,
                    'start_time': start.isoformat(),
                    'end_time': (start + timedelta(hours=1)).isoformat(),
                    'payment_method': 'cash',
                }, format='json')
                codes.append(response.status_code)
            finally:
                connection.close()

        with mock.patch('services.api.views._schedule_appointment_notifications'):
            threads = [threading.Thread(target=book, args=(u,)) for u in users]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)

        self.assertEqual(sorted(codes), [201, 400, 400, 400], codes)
        self.assertEqual(models.AppointmentService.objects.filter(worker=worker).count(), 1)
