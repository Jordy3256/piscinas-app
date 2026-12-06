from datetime import date, timedelta
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from dashboard.models import Notificacion
from dashboard.notificaciones_inteligentes import enviar_resumenes
from ordenes_trabajo.models import OrdenTrabajo, TipoOrdenTrabajo
from trabajadores.models import Trabajador


class ResumenOperativoTests(TestCase):
    def setUp(self):
        self.fecha = date(2026, 12, 6)
        self.admin = get_user_model().objects.create_superuser('admin_resumen', 'admin@example.invalid', 'test-only')
        self.user = get_user_model().objects.create_user('tecnico_resumen', first_name='Tecnico', password='test-only')
        self.trabajador = Trabajador.objects.create(user=self.user, telefono='0999999999')
        self.tipo = TipoOrdenTrabajo.objects.create(nombre='Prueba resumen operativo')

    def orden(self, fecha=None, **kwargs):
        return OrdenTrabajo.objects.create(tipo=self.tipo, trabajador=self.trabajador,
            nombre_contacto='Prueba', fecha=fecha or self.fecha, **kwargs)

    @patch('dashboard.views._send_push_to_user')
    def test_ordenes_y_formato(self, push):
        self.orden()
        self.orden(self.fecha - timedelta(days=1), estado='en_proceso')
        self.orden(estado='completada')
        self.orden(estado='cancelada')
        self.orden(estado='no_completada')
        self.orden(pendiente_revision=True)
        self.orden(self.fecha + timedelta(days=1))
        result = enviar_resumenes(14, fecha=self.fecha)
        self.assertEqual(result['pendientes'], 2)
        aviso = Notificacion.objects.get(user=self.admin, tipo='resumen_admin')
        self.assertEqual(aviso.titulo, '2 asignaciones pendientes')
        self.assertEqual(aviso.mensaje, 'Tecnico: 1 hoy, 1 atrasadas')
        self.assertEqual(Notificacion.objects.get(user=self.user).titulo, '2 asignaciones pendientes')
        enviar_resumenes(14, fecha=self.fecha)
        self.assertEqual(Notificacion.objects.count(), 2)
        self.assertEqual(push.call_count, 2)

    def test_dry_run_e_inactivos(self):
        self.orden()
        self.assertEqual(enviar_resumenes(8, fecha=self.fecha, dry_run=True)['pendientes'], 1)
        self.assertFalse(Notificacion.objects.exists())
        self.trabajador.activo = False
        self.trabajador.save(update_fields=['activo'])
        self.assertEqual(enviar_resumenes(8, fecha=self.fecha, dry_run=True)['pendientes'], 0)
        self.assertFalse(Notificacion.objects.exists())
