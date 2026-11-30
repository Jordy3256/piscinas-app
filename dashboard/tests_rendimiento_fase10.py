from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.template import Context, Template
from django.test import RequestFactory, TestCase

from dashboard.context_processors import novedades_mantenimiento_admin


class RendimientoFase10Tests(TestCase):
    def test_procesador_digital_retirado(self):
        for engine in settings.TEMPLATES:
            self.assertNotIn('asistente_tecnico.context_processors.notificaciones_digitales',
                             engine.get('OPTIONS', {}).get('context_processors', []))

    def test_contador_diferido_y_reutilizado(self):
        request = RequestFactory().get('/')
        request.user = get_user_model().objects.create_user(username='admin10', is_staff=True)
        with patch('dashboard.context_processors._contar_novedades_admin', return_value=3) as contar:
            contexto = novedades_mantenimiento_admin(request)
            contar.assert_not_called()
            self.assertEqual(Template('{% if novedades_mantenimiento_pendientes %}{{ novedades_mantenimiento_pendientes }}{% endif %}').render(Context(contexto)), '3')
            contar.assert_called_once_with(request)

    def test_no_admin_no_consulta_novedades(self):
        request = RequestFactory().get('/')
        request.user = get_user_model().objects.create_user(username='worker10')
        with patch('mantenimientos.models.NovedadMantenimiento.objects.exclude') as excluir:
            contexto = novedades_mantenimiento_admin(request)
            self.assertFalse(contexto['novedades_mantenimiento_pendientes'])
            excluir.assert_not_called()
