from django.test import TestCase
from django.contrib.auth.models import User
from django.urls import reverse
from ordenes_trabajo.test_orden_integral import OrdenIntegralTests as Fixture


class IntegridadFase1FTests(TestCase):
    setUp = Fixture.setUp

    def test_inicio_no_modifica_reporte_pendiente(self):
        self.orden.pendiente_revision = True
        self.orden.save(update_fields=['pendiente_revision'])
        self.client.post(reverse('ordenes_trabajo:iniciar', args=[self.orden.pk]))
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado, 'pendiente')
        self.assertIsNone(self.orden.iniciada_en)

    def test_cancelacion_no_repite_movimiento(self):
        from unittest.mock import patch
        self.orden.estado = 'cancelada'
        self.orden.save(update_fields=['estado'])
        self.client.force_login(User.objects.create_superuser('admin_fase1f', password='test'))
        with patch('ordenes_trabajo.views._registrar') as registrar:
            self.client.post(reverse('ordenes_trabajo:cancelar', args=[self.orden.pk]))
            registrar.assert_not_called()
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado, 'cancelada')
