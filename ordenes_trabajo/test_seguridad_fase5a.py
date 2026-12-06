from django.test import TestCase
from django.urls import reverse
from ordenes_trabajo.test_orden_integral import OrdenIntegralTests as Fixture


class SeguridadFase5ATests(TestCase):
    setUp = Fixture.setUp
    imagen = Fixture.imagen

    def verificar_bloqueo(self):
        for nombre in ('detalle', 'iniciar', 'guardar_trabajador', 'consumir'):
            url = reverse('ordenes_trabajo:' + nombre, args=[self.orden.pk])
            respuesta = self.client.get(url) if nombre == 'detalle' else self.client.post(url, {'accion': 'finalizar', 'resultado': 'no_realizado'})
            self.assertEqual(respuesta.status_code, 403, nombre)
        self.assertEqual(self.client.get(reverse('ordenes_trabajo:mis_ordenes')).status_code, 403)
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado, 'pendiente')
        self.assertFalse(self.orden.pendiente_revision)

    def test_tecnico_inactivo(self):
        self.tecnico.activo = False
        self.tecnico.save(update_fields=['activo'])
        self.verificar_bloqueo()

    def test_rol_retirado(self):
        self.usuario.groups.clear()
        self.verificar_bloqueo()

    def test_ajeno_no_administra(self):
        self.client.force_login(self.otro)
        for nombre in ('editar', 'revisar', 'cancelar', 'iniciar', 'guardar_trabajador', 'consumir'):
            self.assertEqual(self.client.post(reverse('ordenes_trabajo:' + nombre, args=[self.orden.pk])).status_code, 403, nombre)
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado, 'pendiente')

    def test_cliente_no_accede_indicadores(self):
        self.client.force_login(self.portal)
        for params in ({'detalle_margen': '1', 'pdf': '1'}, {'detalle_crecimiento': 'altas'}, {'detalle_crecimiento': 'bajas'}):
            self.assertEqual(self.client.get(reverse('dashboard'), params).status_code, 403)
