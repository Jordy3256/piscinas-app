from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch
from django.contrib.auth.models import User, Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.files.storage import FileSystemStorage
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from clientes.models import Cliente
from portal_clientes.models import AccesoCliente
from trabajadores.models import Trabajador
from ordenes_trabajo.models import OrdenTrabajo, TipoOrdenTrabajo, FotoOrdenTrabajo


class OrdenIntegralTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(FotoOrdenTrabajo._meta.get_field('imagen'), 'storage', FileSystemStorage(location=tmp.name))
        p.start()
        self.addCleanup(p.stop)
        for nombre in ('_avisar_administracion', '_registrar'):
            p = patch('ordenes_trabajo.views.' + nombre)
            p.start()
            self.addCleanup(p.stop)
        self.usuario = User.objects.create_user('integral_tecnico')
        self.otro = User.objects.create_user('integral_otro')
        grupo, _ = Group.objects.get_or_create(name='Trabajadores')
        for u in (self.usuario, self.otro):
            u.groups.add(grupo)
        self.tecnico = Trabajador.objects.create(user=self.usuario, telefono='001')
        Trabajador.objects.create(user=self.otro, telefono='002')
        self.tipo, _ = TipoOrdenTrabajo.objects.get_or_create(nombre='Mantenimiento extraordinario')
        self.cliente_a = Cliente.objects.create(nombre='Integral A', telefono='003', direccion='A', activo=True)
        self.cliente_b = Cliente.objects.create(nombre='Integral B', telefono='004', direccion='B', activo=True)
        self.portal = User.objects.create_user('integral_cliente')
        self.acceso = AccesoCliente.objects.create(cliente=self.cliente_a, usuario=self.portal, habilitado=True)
        self.orden = OrdenTrabajo.objects.create(tipo=self.tipo, trabajador=self.tecnico, fecha=timezone.localdate(), nombre_contacto='Integral A', cliente=self.cliente_a, pago_trabajador='98765.43', observaciones_admin='INTERNO_PRIVADO_XYZ')
        self.url = reverse('ordenes_trabajo:guardar_trabajador', args=[self.orden.pk])
        self.client.force_login(self.usuario)

    def imagen(self):
        b = BytesIO()
        Image.new('RGB', (12, 12), 'blue').save(b, 'JPEG')
        return SimpleUploadedFile('prueba.jpg', b.getvalue(), content_type='image/jpeg')

    def finalizar(self, tipos=()):
        datos = {'accion': 'finalizar', 'resultado': 'realizado'}
        datos.update({'foto_' + t: self.imagen() for t in tipos})
        r = self.client.post(self.url, datos)
        self.orden.refresh_from_db()
        return r

    def test_sin_fotos(self):
        self.assertEqual(self.finalizar().status_code, 302)
        self.assertFalse(self.orden.pendiente_revision)
        self.assertEqual(self.orden.fotos.count(), 0)

    def test_dos_fotos(self):
        self.finalizar(('antes', 'despues'))
        self.assertFalse(self.orden.pendiente_revision)
        self.assertEqual(self.orden.fotos.count(), 0)

    def test_tres_fotos_sin_checklist(self):
        self.finalizar(('antes', 'despues', 'medicion'))
        self.assertTrue(self.orden.pendiente_revision)
        self.assertEqual(self.orden.resultado_reportado, 'realizado')
        self.assertEqual(set(self.orden.fotos.values_list('tipo', flat=True)), {'antes', 'despues', 'medicion'})
        self.assertNotEqual(self.orden.estado, 'completada')

    def test_choque_exige_fotos(self):
        self.orden.tipo, _ = TipoOrdenTrabajo.objects.get_or_create(nombre='Tratamiento de choque')
        self.orden.save(update_fields=['tipo'])
        self.finalizar()
        self.assertFalse(self.orden.pendiente_revision)

    def test_reparacion_sin_fotos(self):
        self.orden.tipo, _ = TipoOrdenTrabajo.objects.get_or_create(nombre='Reparación de prueba')
        self.orden.save(update_fields=['tipo'])
        self.finalizar()
        self.assertTrue(self.orden.pendiente_revision)

    def test_trabajador_ajeno(self):
        self.client.force_login(self.otro)
        self.assertEqual(self.finalizar(('antes', 'despues', 'medicion')).status_code, 403)
        self.assertFalse(self.orden.pendiente_revision)
        self.assertEqual(self.orden.fotos.count(), 0)

    def portal_urls(self):
        self.orden.estado = 'completada'
        self.orden.save(update_fields=['estado'])
        foto = FotoOrdenTrabajo.objects.create(orden=self.orden, imagen=self.imagen(), tipo='antes')
        self.client.force_login(self.portal)
        return (reverse('portal_clientes:orden_detalle', args=[self.orden.pk]), reverse('portal_clientes:foto_orden', args=[self.orden.pk, foto.pk]))

    def test_portal_propio_y_privacidad(self):
        detalle, foto = self.portal_urls()
        r = self.client.get(detalle)
        self.assertContains(r, self.orden.codigo)
        self.assertNotContains(r, 'INTERNO_PRIVADO_XYZ')
        self.assertNotContains(r, '98765')
        r = self.client.get(foto)
        self.assertEqual(r.status_code, 200)
        self.assertIn('no-store', r['Cache-Control'])
        self.assertTrue(b''.join(r.streaming_content).startswith(b'\xff\xd8'))
        r.close()

    def test_portal_ajeno(self):
        urls = self.portal_urls()
        OrdenTrabajo.objects.filter(pk=self.orden.pk).update(cliente=self.cliente_b)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_portal_pendiente_revision(self):
        urls = self.portal_urls()
        OrdenTrabajo.objects.filter(pk=self.orden.pk).update(pendiente_revision=True)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_portal_pendiente(self):
        urls = self.portal_urls()
        OrdenTrabajo.objects.filter(pk=self.orden.pk).update(estado='pendiente')
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_portal_deshabilitado(self):
        urls = self.portal_urls()
        AccesoCliente.objects.filter(pk=self.acceso.pk).update(habilitado=False)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 404)
