from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from companies.models import Company
from headquarters.models import Headquarter, HeadquarterService
from notifications import tasks as notification_tasks
from notifications.models import UserNotification
from services import models
from services.test_appointment_fixes import make_appointment
from transactions import models as transaction_models
from users.models import User
from workers.models import Worker

URL = '/services/api/supplier-cancel-appointment/{}/'
REASON = 'El profesional no puede atender ese día'


def sync_delay(**kwargs):
    """Ejecuta la tarea de aviso en el mismo proceso, sin Celery ni push real."""
    return notification_tasks.notify_appointment_cancelled(**kwargs)


class SupplierWorld(TestCase):
    """Empresa con dueño, un trabajador con usuario, un trabajador sin usuario y un cliente."""

    def setUp(self):
        # La migración companies.0006 crea `is_verified` NOT NULL sin default de BD y el
        # modelo no lo declara; la base real sí tiene DEFAULT false. Se iguala aquí
        # (el DDL se revierte con la transacción de la prueba).
        with connection.cursor() as cursor:
            cursor.execute(
                'ALTER TABLE companies_company ALTER COLUMN is_verified SET DEFAULT false'
            )
        self.client_user = User.objects.create_user(username='cliente', password='x')
        self.owner = User.objects.create_user(username='dueno', password='x')
        self.worker_user = User.objects.create_user(username='trabajador', password='x')
        self.other = User.objects.create_user(username='otro', password='x')

        self.company = Company.objects.create(
            name='Empresa', description='Empresa', created_by_user_id=self.owner.id
        )
        self.hq = Headquarter.objects.create(
            name='Sede', company=self.company, created_by_user_id=self.owner.id
        )
        self.service = models.Service.objects.create(
            name='Corte', description='Corte', confirmation_in=5, remember_in=30,
            only_home_service=False, price=50000, created_by_user_id=self.owner.id,
        )
        HeadquarterService.objects.create(
            headquarter=self.hq, service=self.service, created_by_user_id=self.owner.id
        )
        self.worker = Worker.objects.create(
            user=self.worker_user, created_by_user_id=self.owner.id
        )
        self.anonymous_worker = Worker.objects.create(
            name='Sin usuario', created_by_user_id=self.owner.id
        )
        self.api = APIClient()
        patcher = mock.patch.object(
            notification_tasks.notify_appointment_cancelled, 'delay', side_effect=sync_delay
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        push = mock.patch.object(notification_tasks, '_send_push_to_user')
        self.push = push.start()
        self.addCleanup(push.stop)

    def appointment(self, status='active', payment=models.Appointment.PAYMENT_CASH,
                    worker=None, start=None, end=None):
        return make_appointment(
            self.client_user, worker or self.worker, self.service, status,
            payment=payment, start=start, end=end,
        )

    def cancel(self, user, appointment, reason=REASON, key='reason'):
        self.api.force_authenticate(user)
        body = {} if reason is None else {key: reason}
        with self.captureOnCommitCallbacks(execute=True):
            return self.api.patch(URL.format(appointment.id), body, format='json')


class WhoCanCancelTests(SupplierWorld):

    def test_owner_cancels_active(self):
        appointment = self.appointment('active')
        response = self.cancel(self.owner, appointment)
        self.assertEqual(response.status_code, 200)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'cancelled')
        self.assertEqual(appointment.cancellation_reason, REASON)
        self.assertEqual(appointment.cancelled_by, 'supplier')
        self.assertEqual(appointment.cancelled_by_user_id, self.owner.id)
        self.assertIsNotNone(appointment.cancelled_at)
        data = response.json()['success']
        self.assertEqual(data['status'], 'cancelled')
        self.assertEqual(data['cancelled_by'], 'supplier')

    def test_owner_cancels_pending(self):
        appointment = self.appointment('pending')
        self.assertEqual(self.cancel(self.owner, appointment).status_code, 200)

    def test_assigned_worker_cancels(self):
        appointment = self.appointment('active')
        response = self.cancel(self.worker_user, appointment)
        self.assertEqual(response.status_code, 200)
        appointment.refresh_from_db()
        self.assertEqual(appointment.cancelled_by_user_id, self.worker_user.id)

    def test_other_user_gets_404_and_nothing_changes(self):
        appointment = self.appointment('active')
        self.assertEqual(self.cancel(self.other, appointment).status_code, 404)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'active')
        self.assertIsNone(appointment.cancelled_by)

    def test_client_cannot_use_supplier_endpoint(self):
        appointment = self.appointment('active')
        self.assertEqual(self.cancel(self.client_user, appointment).status_code, 404)

    def test_worker_of_another_appointment_cannot(self):
        other_worker_user = User.objects.create_user(username='otro_trabajador', password='x')
        Worker.objects.create(user=other_worker_user, created_by_user_id=self.owner.id)
        appointment = self.appointment('active')
        self.assertEqual(self.cancel(other_worker_user, appointment).status_code, 404)

    def test_owner_cancels_when_worker_has_no_user(self):
        appointment = self.appointment('active', worker=self.anonymous_worker)
        self.assertEqual(self.cancel(self.owner, appointment).status_code, 200)

    def test_unknown_appointment_404(self):
        self.api.force_authenticate(self.owner)
        self.assertEqual(self.api.patch(URL.format(999999), {'reason': REASON}).status_code, 404)

    def test_anonymous_gets_401(self):
        appointment = self.appointment('active')
        self.api.force_authenticate(None)
        self.assertIn(self.api.patch(URL.format(appointment.id), {'reason': REASON}).status_code, (401, 403))


class StateAndTimeTests(SupplierWorld):

    def test_completed_cannot_be_cancelled(self):
        appointment = self.appointment('completed')
        self.assertEqual(self.cancel(self.owner, appointment).status_code, 400)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'completed')

    def test_already_cancelled_cannot_be_cancelled_again(self):
        appointment = self.appointment('active')
        self.assertEqual(self.cancel(self.owner, appointment).status_code, 200)
        self.assertEqual(self.cancel(self.owner, appointment).status_code, 400)
        self.assertEqual(appointment.traceability.filter(new_state='cancelled').count(), 1)

    def test_started_appointment_cannot_be_cancelled(self):
        now = timezone.now()
        appointment = self.appointment(
            'active', start=now - timedelta(minutes=10), end=now + timedelta(minutes=50)
        )
        response = self.cancel(self.owner, appointment)
        self.assertEqual(response.status_code, 400)
        self.assertIn('ya empezó', response.json()['error'])
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'active')

    def test_can_cancel_a_few_minutes_before_start(self):
        appointment = self.appointment('active', start=timezone.now() + timedelta(minutes=3))
        self.assertEqual(self.cancel(self.owner, appointment).status_code, 200)


class ReasonTests(SupplierWorld):

    def test_missing_reason_400(self):
        appointment = self.appointment('active')
        self.assertEqual(self.cancel(self.owner, appointment, reason=None).status_code, 400)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'active')

    def test_short_or_blank_reason_400(self):
        appointment = self.appointment('active')
        for reason in ('', '    ', 'abcd', '  ab  '):
            self.assertEqual(self.cancel(self.owner, appointment, reason=reason).status_code, 400, reason)

    def test_too_long_reason_400(self):
        appointment = self.appointment('active')
        self.assertEqual(self.cancel(self.owner, appointment, reason='x' * 501).status_code, 400)

    def test_non_string_reason_400(self):
        appointment = self.appointment('active')
        self.assertEqual(self.cancel(self.owner, appointment, reason=12345).status_code, 400)

    def test_five_characters_is_enough_and_is_trimmed(self):
        appointment = self.appointment('active')
        self.assertEqual(self.cancel(self.owner, appointment, reason='  abcde  ').status_code, 200)
        appointment.refresh_from_db()
        self.assertEqual(appointment.cancellation_reason, 'abcde')

    def test_accepts_cancellation_reason_key(self):
        appointment = self.appointment('active')
        self.assertEqual(
            self.cancel(self.owner, appointment, key='cancellation_reason').status_code, 200
        )
        appointment.refresh_from_db()
        self.assertEqual(appointment.cancellation_reason, REASON)

    def test_traceability_has_reason(self):
        appointment = self.appointment('active')
        self.cancel(self.owner, appointment)
        entry = appointment.traceability.get(new_state='cancelled')
        self.assertEqual(entry.previous_state, 'active')
        self.assertEqual(entry.change_reason, f'Cancelada por el proveedor: {REASON}')
        self.assertEqual(entry.created_by_user_id, self.owner.id)


class MoneyTests(SupplierWorld):

    def _wallet(self, user, balance):
        wallet, _ = transaction_models.Wallet.objects.get_or_create(
            user=user, defaults={'created_by_user_id': user.id}
        )
        wallet.balance = balance
        wallet.save()
        return wallet

    def test_no_fee_for_client_and_wallets_untouched(self):
        client_wallet = self._wallet(self.client_user, 1000)
        worker_wallet = self._wallet(self.worker_user, 2000)
        appointment = self.appointment('active')
        self.cancel(self.owner, appointment)
        appointment.refresh_from_db()
        client_wallet.refresh_from_db()
        worker_wallet.refresh_from_db()
        self.assertEqual(appointment.cancellation_fee, 0)
        self.assertEqual(appointment.cancellation_fee_level, 'none')
        self.assertEqual(client_wallet.balance, 1000)
        self.assertEqual(worker_wallet.balance, 2000)
        self.assertFalse(transaction_models.WalletTransaction.objects.filter(appointment=appointment).exists())
        fee = transaction_models.Fee.objects.get(appointment=appointment)
        self.assertEqual((fee.fee_amount, fee.penalty_pct, fee.platform_commission), (0, 0, 0))
        self.assertEqual(fee.refund_to_party, 50000)

    def test_card_gets_full_pending_refund(self):
        appointment = self.appointment('pending', payment=models.Appointment.PAYMENT_CARD)
        self.cancel(self.owner, appointment)
        appointment.refresh_from_db()
        refund = appointment.transactions.get(type='devolution')
        self.assertEqual((refund.amount, refund.status), (50000, 'pending'))
        self.assertTrue(appointment.refund_pending)

    def test_cash_without_payment_has_no_movement(self):
        appointment = self.appointment('active')
        self.cancel(self.owner, appointment)
        appointment.refresh_from_db()
        self.assertFalse(appointment.transactions.exists())
        self.assertFalse(appointment.refund_pending)

    def test_cash_with_payment_received_leaves_pending_refund(self):
        appointment = self.appointment('active')
        transaction_models.Transaction.objects.create(
            appointment=appointment, type='payment', amount=50000, status='completed',
            metadata={'method': 'cash'}, created_by_user_id=self.worker_user.id,
        )
        self.cancel(self.owner, appointment)
        appointment.refresh_from_db()
        refund = appointment.transactions.get(type='devolution')
        self.assertEqual((refund.amount, refund.status), (50000, 'pending'))
        self.assertTrue(appointment.refund_pending)
        self.assertEqual(appointment.transactions.get(type='payment').status, 'completed')


class NotificationTests(SupplierWorld):

    def test_client_is_notified_with_reason(self):
        appointment = self.appointment('active')
        self.cancel(self.owner, appointment)
        entry = UserNotification.objects.get(user=self.client_user)
        self.assertEqual(entry.recipient_type, 'user')
        self.assertIsNone(entry.company_id)
        self.assertEqual(entry.notification.title, 'Cita cancelada por el establecimiento ❌')
        self.assertIn(REASON, entry.notification.body)
        self.assertEqual(entry.notification.data['appointment_id'], str(appointment.id))
        self.push.assert_called_once()
        self.assertEqual(self.push.call_args.kwargs['user_id'], self.client_user.id)
        self.assertFalse(UserNotification.objects.filter(user=self.owner).exists())

    def test_cancel_succeeds_even_if_queue_is_down(self):
        appointment = self.appointment('active')
        with mock.patch.object(
            notification_tasks.notify_appointment_cancelled, 'delay', side_effect=RuntimeError('redis')
        ):
            response = self.cancel(self.owner, appointment)
        self.assertEqual(response.status_code, 200)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'cancelled')

    def test_client_cancelling_notifies_owner_and_worker_as_supplier(self):
        appointment = self.appointment('active')
        notification_tasks.notify_appointment_cancelled(
            appointment_id=appointment.id, cancelled_by_user_id=self.client_user.id
        )
        for user in (self.owner, self.worker_user):
            entry = UserNotification.objects.get(user=user)
            self.assertEqual(entry.recipient_type, 'supplier')
            self.assertEqual(entry.company_id, self.company.id)
            self.assertEqual(entry.notification.title, 'Cita Cancelada ❌')
        self.assertFalse(UserNotification.objects.filter(user=self.client_user).exists())
        self.assertEqual(
            UserNotification.objects.for_supplier(self.owner, self.company.id).count(), 1
        )

    def test_owner_who_is_also_the_worker_gets_one_notification(self):
        owner_worker = Worker.objects.create(user=self.owner, created_by_user_id=self.owner.id)
        appointment = self.appointment('active', worker=owner_worker)
        notification_tasks.notify_appointment_cancelled(
            appointment_id=appointment.id, cancelled_by_user_id=self.client_user.id
        )
        self.assertEqual(UserNotification.objects.filter(user=self.owner).count(), 1)

    def test_owner_notified_even_if_worker_has_no_user(self):
        appointment = self.appointment('active', worker=self.anonymous_worker)
        notification_tasks.notify_appointment_cancelled(
            appointment_id=appointment.id, cancelled_by_user_id=self.client_user.id
        )
        self.assertEqual(UserNotification.objects.get(user=self.owner).recipient_type, 'supplier')

    def test_client_reschedule_goes_to_supplier_inbox(self):
        appointment = self.appointment('active')
        notification_tasks.notify_appointment_rescheduled(
            appointment_id=appointment.id, rescheduled_by_user_id=self.client_user.id,
            new_date_label='mañana 10:00',
        )
        for user in (self.owner, self.worker_user):
            entry = UserNotification.objects.get(user=user)
            self.assertEqual(entry.recipient_type, 'supplier')
            self.assertEqual(entry.company_id, self.company.id)
            self.assertEqual(entry.notification.title, 'Cita Reprogramada 🕒')

    def test_supplier_reschedule_goes_to_client_inbox(self):
        appointment = self.appointment('active')
        notification_tasks.notify_appointment_rescheduled(
            appointment_id=appointment.id, rescheduled_by_user_id=self.owner.id,
            new_date_label='mañana 10:00',
        )
        entry = UserNotification.objects.get(user=self.client_user)
        self.assertEqual(entry.recipient_type, 'user')
        self.assertIsNone(entry.company_id)
        self.assertFalse(UserNotification.objects.filter(user=self.owner).exists())


class CanCancelFlagTests(SupplierWorld):

    def _supplier_row(self, user, appointment):
        self.api.force_authenticate(user)
        response = self.api.get(
            '/services/api/supplier-appointments/',
            {'service_id': self.service.id, 'status': 'upcoming'},
        )
        self.assertEqual(response.status_code, 200)
        return next(r for r in response.json()['success'] if r['id'] == appointment.id)

    def test_owner_sees_can_cancel_in_supplier_list(self):
        appointment = self.appointment('active')
        self.assertTrue(self._supplier_row(self.owner, appointment)['can_cancel'])

    def test_worker_is_not_allowed_in_supplier_list(self):
        # Comportamiento previo: `supplier-appointments` solo admite al dueño del servicio.
        # El trabajador asignado sí puede cancelar por API (ver WhoCanCancelTests), pero
        # la app solo le muestra el botón desde la lista del dueño.
        self.api.force_authenticate(self.worker_user)
        response = self.api.get(
            '/services/api/supplier-appointments/', {'service_id': self.service.id}
        )
        self.assertEqual(response.status_code, 404)

    def test_started_appointment_hides_can_cancel(self):
        now = timezone.now()
        appointment = self.appointment(
            'active', start=now - timedelta(minutes=5), end=now + timedelta(minutes=55)
        )
        self.assertFalse(self._supplier_row(self.owner, appointment)['can_cancel'])

    def test_model_flags(self):
        appointment = self.appointment('active')
        self.assertTrue(appointment.supplier_can_cancel(self.owner))
        self.assertTrue(appointment.supplier_can_cancel(self.worker_user))
        self.assertFalse(appointment.supplier_can_cancel(self.other))
        self.assertFalse(appointment.supplier_can_cancel(self.client_user))
        self.assertFalse(appointment.supplier_can_cancel(None))
        done = self.appointment('completed')
        self.assertFalse(done.supplier_can_cancel(self.owner))

    def test_client_view_keeps_client_rule(self):
        appointment = self.appointment('active')
        self.api.force_authenticate(self.client_user)
        row = self.api.get('/services/api/list-appointments/', {'filter': 'upcoming'}).json()['success'][0]
        self.assertTrue(row['can_cancel'])
        detail = self.api.get(f'/services/api/appointment-detail/{appointment.id}/').json()['success']
        self.assertTrue(detail['can_cancel'])


class ClientCancellationUnchangedTests(SupplierWorld):

    def test_client_cancels_active_without_fee_far_from_start(self):
        appointment = self.appointment('active', start=timezone.now() + timedelta(days=2))
        self.api.force_authenticate(self.client_user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.api.patch(
                f'/services/api/cancel-appointment/{appointment.id}/',
                {'reason': 'No puedo ir'}, format='json',
            )
        self.assertEqual(response.status_code, 200)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'cancelled')
        self.assertEqual(appointment.cancellation_reason, 'No puedo ir')
        self.assertEqual(appointment.cancelled_by, 'client')
        self.assertEqual(appointment.cancelled_by_user_id, self.client_user.id)
        self.assertEqual(appointment.cancellation_fee, 0)
        self.assertTrue(appointment.traceability.filter(new_state='cancelled').exists())
        self.assertEqual(response.json()['success']['cancelled_by'], 'client')

    def test_client_reason_sent_by_the_app_is_now_saved(self):
        appointment = self.appointment('pending')
        self.api.force_authenticate(self.client_user)
        self.api.patch(
            f'/services/api/cancel-appointment/{appointment.id}/',
            {'cancellation_reason': 'Cambié de planes'}, format='json',
        )
        appointment.refresh_from_db()
        self.assertEqual(appointment.cancellation_reason, 'Cambié de planes')

    def test_client_cancel_without_reason_still_allowed(self):
        appointment = self.appointment('pending')
        self.api.force_authenticate(self.client_user)
        response = self.api.patch(f'/services/api/cancel-appointment/{appointment.id}/', {}, format='json')
        self.assertEqual(response.status_code, 200)

    def test_client_cancel_card_refund_and_supplier_inbox(self):
        appointment = self.appointment('pending', payment=models.Appointment.PAYMENT_CARD)
        self.api.force_authenticate(self.client_user)
        with self.captureOnCommitCallbacks(execute=True):
            self.api.patch(f'/services/api/cancel-appointment/{appointment.id}/', {}, format='json')
        appointment.refresh_from_db()
        self.assertTrue(appointment.refund_pending)
        self.assertEqual(appointment.transactions.get(type='devolution').status, 'pending')
        self.assertEqual(
            UserNotification.objects.get(user=self.owner).recipient_type, 'supplier'
        )

    def test_other_user_cannot_cancel_through_client_endpoint(self):
        appointment = self.appointment('active')
        self.api.force_authenticate(self.owner)
        response = self.api.patch(
            f'/services/api/cancel-appointment/{appointment.id}/', {'reason': REASON}, format='json'
        )
        self.assertEqual(response.status_code, 404)


class ScheduledTasksIgnoreCancelledTests(SupplierWorld):

    def test_tasks_do_nothing_on_a_cancelled_appointment(self):
        appointment = self.appointment('active', start=timezone.now() + timedelta(hours=2))
        self.cancel(self.owner, appointment)
        before = UserNotification.objects.count()
        notification_tasks.auto_confirm_appointment(appointment.id)
        notification_tasks.auto_complete_appointment(appointment.id)
        notification_tasks.notify_client_reminder(appointment.id, self.client_user.id, 'Corte')
        notification_tasks.notify_supplier_reminder(
            appointment.id, self.owner.id, 'Corte', 30
        )
        notification_tasks.complete_overdue_appointments()
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'cancelled')
        self.assertEqual(UserNotification.objects.count(), before)
        self.assertFalse(appointment.traceability.filter(new_state__in=['active', 'completed']).exists())


class CounterTests(SupplierWorld):

    def test_supplier_cancellations_are_queryable_by_company(self):
        first = self.appointment('active')
        second = self.appointment('pending')
        third = self.appointment('active')
        self.cancel(self.owner, first)
        self.cancel(self.worker_user, second)
        self.api.force_authenticate(self.client_user)
        self.api.patch(f'/services/api/cancel-appointment/{third.id}/', {}, format='json')
        manager = models.Appointment.objects
        self.assertEqual(manager.cancelled_by_supplier().count(), 2)
        self.assertEqual(manager.cancelled_by_supplier(self.company.id).count(), 2)
        self.assertEqual(manager.cancelled_by_supplier(self.company.id + 999).count(), 0)
