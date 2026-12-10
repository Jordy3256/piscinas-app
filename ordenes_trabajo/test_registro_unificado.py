from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image
from django.contrib.auth.models import Group, User
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from inventario.models import Insumo, InventarioTrabajador
from ordenes_trabajo.models import FotoOrdenTrabajo, OrdenTrabajo, TipoOrdenTrabajo
from trabajadores.models import Trabajador


class RegistroUnificadoOrdenTest(TestCase):
    def setUp(self):
        grupo, _ = Group.objects.get_or_create(name="Trabajadores")
        tecnico = User.objects.create_user("unificado")
        tecnico.groups.add(grupo)
        self.trabajador = Trabajador.objects.create(user=tecnico, telefono="001")
        self.client.force_login(tecnico)
        tipo = TipoOrdenTrabajo.objects.get(nombre="Mantenimiento extraordinario")
        self.orden = OrdenTrabajo.objects.create(
            tipo=tipo, trabajador=self.trabajador, fecha=timezone.localdate(), nombre_contacto="Prueba",
            datos_piscina={"ph_final": "7.4", "cloro_granulado": True, "inspeccion": "Histórico"},
        )
        self.detalle = reverse("ordenes_trabajo:detalle", args=[self.orden.pk])
        self.guardar = reverse("ordenes_trabajo:guardar_trabajador", args=[self.orden.pk])
        self.stocks = [
            InventarioTrabajador.objects.create(
                trabajador=self.trabajador, insumo=Insumo.objects.create(nombre=nombre, unidad_base="kg"),
                stock=Decimal("5"),
            ) for nombre in ("Producto A", "Producto B")
        ]
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storage = patch.object(FotoOrdenTrabajo._meta.get_field("imagen"), "storage", FileSystemStorage(location=tmp.name))
        storage.start()
        self.addCleanup(storage.stop)

    def foto(self):
        buffer = BytesIO()
        Image.new("RGB", (12, 12), "blue").save(buffer, "JPEG")
        return SimpleUploadedFile("prueba.jpg", buffer.getvalue(), content_type="image/jpeg")

    def lote(self, **kwargs):
        clave = self.client.get(self.detalle).context["clave_consumo"]
        return dict({
            "registro_unificado": "1", "accion": "guardar", "clave": clave,
            "producto_ot": [f"trabajador:{s.pk}" for s in self.stocks],
            "cantidad_ot": ["750", "1250"], "unidad_ot": ["g", "g"],
        }, **kwargs)

    def verificar_existencias(self, valores, movimientos):
        for stock, valor in zip(self.stocks, valores):
            stock.refresh_from_db()
            self.assertEqual(stock.stock, Decimal(valor))
        self.assertEqual(self.orden.consumos_inventario.count(), movimientos)

    def test_borrador_varios_productos_reintento_y_finalizacion(self):
        datos = self.lote(bomba_estado="novedad", bomba_novedad="Ruido", aspirado="on", estado_agua="turbidez")
        for _ in range(2):
            r = self.client.post(self.guardar, dict(datos, foto_antes=self.foto()))
            self.assertRedirects(r, self.detalle, fetch_redirect_response=False)
        self.verificar_existencias(["4.250", "3.750"], 2)
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado, "en_proceso")
        self.assertFalse(self.orden.pendiente_revision)
        self.assertEqual(self.orden.fotos.count(), 1)
        self.assertEqual(self.orden.datos_piscina["ph_final"], "7.4")
        self.assertTrue(self.orden.datos_piscina["cloro_granulado"])
        self.assertEqual(self.orden.datos_piscina["inspeccion"], "Histórico")
        self.assertEqual(self.orden.datos_piscina["bomba_novedad"], "Ruido")
        r = self.client.get(self.detalle)
        self.assertContains(r, "1/3 fotografías obligatorias.")
        self.assertContains(r, "Producto A")
        self.assertContains(r, "Ruido")
        self.assertNotContains(r, 'name="ph_final"')
        for _ in range(2):
            self.client.post(self.guardar, {
                "registro_unificado": "1", "accion": "finalizar",
                "foto_despues": self.foto(), "foto_medicion": self.foto(),
            })
        self.orden.refresh_from_db()
        self.assertTrue(self.orden.pendiente_revision)
        self.assertEqual(self.orden.resultado_reportado, "realizado")
        self.assertEqual(self.orden.fotos.count(), 3)
        self.verificar_existencias(["4.250", "3.750"], 2)

    def test_lote_fallido_no_guarda_productos_ni_borrador(self):
        datos = self.lote(cantidad_ot=["750", "9000"], reporte_trabajador="No guardar", foto_antes=self.foto())
        self.client.post(self.guardar, datos)
        self.verificar_existencias(["5", "5"], 0)
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado, "pendiente")
        self.assertEqual(self.orden.reporte_trabajador, "")
        self.assertEqual(self.orden.fotos.count(), 0)

    def test_choque_exige_evidencias_pero_no_otros_campos(self):
        self.orden.tipo = TipoOrdenTrabajo.objects.get(nombre="Tratamiento de choque")
        self.orden.save(update_fields=["tipo"])
        self.assertContains(self.client.get(self.detalle), "registroUnificadoOT")
        datos = self.lote(accion="finalizar", foto_antes=self.foto(), foto_despues=self.foto())
        self.client.post(self.guardar, datos)
        self.orden.refresh_from_db()
        self.assertFalse(self.orden.pendiente_revision)
        self.verificar_existencias(["5", "5"], 0)
        self.client.post(self.guardar, {
            "registro_unificado": "1", "accion": "finalizar", "foto_antes": self.foto(),
            "foto_despues": self.foto(), "foto_medicion": self.foto(),
        })
        self.orden.refresh_from_db()
        self.assertTrue(self.orden.pendiente_revision)

    def test_instalacion_y_reparacion_siguen_con_el_formulario_previo(self):
        for tipo in ("Instalación", "Reparación"):
            with self.subTest(tipo=tipo):
                self.orden.tipo, _ = TipoOrdenTrabajo.objects.get_or_create(nombre=tipo)
                self.orden.save(update_fields=["tipo"])
                r = self.client.get(self.detalle)
                self.assertContains(r, 'name="fotos"')
                self.assertContains(r, 'name="resultado"')
                self.assertNotContains(r, 'id="registroUnificadoOT"')

    def test_fila_vacia_no_hace_obligatorio_un_producto(self):
        self.client.post(self.guardar, {
            "registro_unificado": "1", "accion": "finalizar",
            "producto_ot": [""], "cantidad_ot": [""], "unidad_ot": ["base"],
            "foto_antes": self.foto(), "foto_despues": self.foto(), "foto_medicion": self.foto(),
        })
        self.orden.refresh_from_db()
        self.assertTrue(self.orden.pendiente_revision)
        self.verificar_existencias(["5", "5"], 0)

    def test_eliminacion_de_foto_solo_para_tecnico_asignado_en_borrador(self):
        foto = FotoOrdenTrabajo.objects.create(orden=self.orden, imagen=self.foto(), tipo="medicion")
        url = reverse("ordenes_trabajo:eliminar_foto_borrador", args=[self.orden.pk, foto.pk])
        self.client.force_login(User.objects.create_user("unificado_ajeno"))
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertTrue(self.orden.fotos.filter(pk=foto.pk).exists())
        self.client.force_login(self.trabajador.user)
        self.orden.pendiente_revision = True
        self.orden.save(update_fields=["pendiente_revision"])
        self.assertRedirects(self.client.post(url), self.detalle, fetch_redirect_response=False)
        self.assertTrue(self.orden.fotos.filter(pk=foto.pk).exists())
        self.orden.pendiente_revision = False
        self.orden.save(update_fields=["pendiente_revision"])
        self.assertRedirects(self.client.post(url), self.detalle, fetch_redirect_response=False)
        self.assertFalse(self.orden.fotos.filter(pk=foto.pk).exists())

    def test_lote_agregado_superior_al_stock_revierte_la_primera_linea(self):
        datos = self.lote(producto_ot=[f"trabajador:{self.stocks[0].pk}"] * 2, cantidad_ot=["4000", "2000"])
        self.client.post(self.guardar, datos)
        self.verificar_existencias(["5", "5"], 0)
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado, "pendiente")
