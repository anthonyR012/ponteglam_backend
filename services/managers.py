import core.models as core_models
from django.db import models
from django.db.models import Q
from django.utils import timezone
from core import utils


class ServiceCategoryManager(models.Manager):

    def active(self):
        return self.get_queryset().filter(state__code='active')

    def with_available_services(self):
        """Categorías con al menos un servicio visible para los clientes."""
        prefix = 'service_category__'
        hq = f'{prefix}headquarter_service__headquarter__'
        return self.get_queryset().filter(**{
            f'{prefix}is_deleted': False,
            f'{prefix}state__code': 'available',
            f'{hq}is_deleted': False,
            f'{hq}state__code': 'available',
            f'{hq}company__is_deleted': False,
            f'{hq}company__state__code': 'available',
        }).distinct()


class AppointmentManager(models.Manager):

    def owned_by_supplier(self, user):
        """Citas de servicios creados por el proveedor."""
        return self.get_queryset().filter(
            appointment_service__service__created_by_user_id=user.pk
        ).distinct()

    def cancelled_by_supplier(self, company_id=None):
        """Citas canceladas por el proveedor (opcionalmente de una empresa), para consulta y conteo."""
        queryset = self.get_queryset().filter(
            status='cancelled', cancelled_by='supplier'
        )
        if company_id is not None:
            queryset = queryset.filter(
                appointment_service__service__headquarter_service__headquarter__company_id=company_id
            ).distinct()
        return queryset

    def overdue_active(self):
        """Citas activas cuyo servicio ya terminó y siguen sin completarse."""
        return self.get_queryset().filter(
            status='active',
            appointment_service__end_time__lt=timezone.now(),
        ).distinct()


class AppointmentServiceManager(models.Manager):

    def open_for_worker(self, worker):
        """Servicios del trabajador en citas pendientes o activas que aún no terminan."""
        return self.get_queryset().filter(
            worker=worker,
            appointment__status__in=['pending', 'active'],
            end_time__gt=timezone.now(),
        ).select_related(
            'appointment', 'appointment__user', 'service'
        ).order_by('start_time')


class ServiceQuerySet(models.QuerySet):

    def search(self, text: str):
        """Cada palabra debe aparecer en el nombre o la descripción, sin importar tildes ni orden."""
        query = Q()
        for term in utils.search_terms(text):
            query &= (
                Q(name__unaccent__icontains=term) |
                Q(description__unaccent__icontains=term)
            )
        return self.filter(query)


class ServiceManager(models.Manager.from_queryset(ServiceQuerySet)):
    """
    Manager for the Service model.
    """

    def get_queryset(self):
        return super().get_queryset().filter(is_deleted=False)

    def get_closest_position(service_name, user_latitude, user_longitude):

        geo_reference_city = core_models.GeoReferenceCity.objects.filter(
            # city_id=usuario.city
        )

        # Calculate distances from point A to other positions
        distances = []
        for position in geo_reference_city:
            distance = utils.calculate_km_between_two_points(
                (float(user_latitude), float(user_longitude)),
                (float(position.latitude), float(position.longitude)))
            distances.append((position, distance))

        # Sort positions based on distance
        # sorted_positions = sorted(distances, key=lambda x: x[1])
