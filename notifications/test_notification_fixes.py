from unittest import mock

from django.test import TestCase
from fcm_django.models import FCMDevice
from rest_framework.test import APIClient

from notifications import models
from users.models import User


def make_notification(user, is_read=False, title='t'):
    notification = models.Notification.objects.create(
        title=title, body='b', created_by_user_id=user.id
    )
    return models.UserNotification.objects.create(
        notification=notification, user=user, is_read=is_read,
        created_by_user_id=user.id,
    )


class MarkAsReadTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(username='a', password='x')
        self.other = User.objects.create_user(username='b', password='x')
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def _post(self, ids):
        return self.api.post('/notifications/api/mark-as-read/', {'ids': ids}, format='json')

    def test_marks_only_own_unread(self):
        mine = [make_notification(self.user) for _ in range(2)]
        foreign = make_notification(self.other)
        response = self._post([n.id for n in mine] + [foreign.id])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['success']['updated'], 2)
        for n in mine:
            n.refresh_from_db()
            self.assertTrue(n.is_read)
            self.assertIsNotNone(n.read_at)
        foreign.refresh_from_db()
        self.assertFalse(foreign.is_read)

    def test_already_read_not_counted(self):
        n = make_notification(self.user, is_read=True)
        self.assertEqual(self._post([n.id]).json()['success']['updated'], 0)

    def test_validation(self):
        self.assertEqual(self._post([]).status_code, 400)
        self.assertEqual(self._post(list(range(1, 102))).status_code, 400)
        self.assertEqual(self._post(['x']).status_code, 400)
        self.assertEqual(self._post([0]).status_code, 400)

    def test_requires_authentication(self):
        response = APIClient().post('/notifications/api/mark-as-read/', {'ids': [1]}, format='json')
        self.assertIn(response.status_code, (401, 403))

    def test_unread_count_drops(self):
        n = make_notification(self.user)
        url = '/notifications/api/unread-count/'
        self.assertEqual(self.api.get(url).json()['count'], 1)
        self._post([n.id])
        self.assertEqual(self.api.get(url).json()['count'], 0)


class ListSideEffectTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(username='a', password='x')
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        make_notification(self.user)

    def test_default_get_still_marks_read_for_old_apps(self):
        with mock.patch('notifications.api.views.tasks.mark_notifications_as_read') as task:
            response = self.api.get('/notifications/api/list-user-notifications/')
        self.assertEqual(response.status_code, 200, response.content)
        task.delay.assert_called_once()

    def test_mark_read_zero_has_no_side_effect(self):
        with mock.patch('notifications.api.views.tasks.mark_notifications_as_read') as task:
            response = self.api.get('/notifications/api/list-user-notifications/', {'mark_read': '0'})
        self.assertEqual(response.status_code, 200)
        task.delay.assert_not_called()
        self.assertEqual(response.json()['results'][0]['is_read'], False)


class RegisterDeviceTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(username='a', password='x')
        self.other = User.objects.create_user(username='b', password='x')
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def test_register_then_delete_removes_row(self):
        url = '/notifications/api/register-device/'
        self.assertEqual(self.api.post(url, {'registration_id': 'tok1'}, format='json').status_code, 201)
        self.assertTrue(FCMDevice.objects.filter(registration_id='tok1', user=self.user, active=True).exists())
        self.assertEqual(self.api.delete(url, {'registration_id': 'tok1'}, format='json').status_code, 200)
        self.assertFalse(FCMDevice.objects.filter(registration_id='tok1').exists())

    def test_delete_does_not_touch_other_users_device(self):
        FCMDevice.objects.create(registration_id='tok2', user=self.other, type='android', active=True)
        self.api.delete('/notifications/api/register-device/', {'registration_id': 'tok2'}, format='json')
        self.assertTrue(FCMDevice.objects.filter(registration_id='tok2', user=self.other).exists())

    def test_same_phone_new_login_takes_over_token(self):
        FCMDevice.objects.create(registration_id='tok3', user=self.other, type='android', active=True)
        self.api.post('/notifications/api/register-device/', {'registration_id': 'tok3'}, format='json')
        self.assertEqual(FCMDevice.objects.get(registration_id='tok3').user, self.user)
