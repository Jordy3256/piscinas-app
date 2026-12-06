from django.test import TestCase
from django.contrib.auth.models import User
from django.urls import reverse
from ordenes_trabajo.test_orden_integral import OrdenIntegralTests as Fixture
from ordenes_trabajo.forms import OrdenTrabajoForm

class OrdenOperativaTests(TestCase):
    setUp = Fixture.setUp
    imagen = Fixture.imagen
    portal_urls = Fixture.portal_urls

    def test_formulario_sin_finanzas(self):
        form = OrdenTrabajoForm()
        self.assertIn("nota_informativa", form.fields)
        self.assertFalse(set(form.fields) & {"valor_cliente", "pago_trabajador", "cortesia"})

    def test_reporte_ignora_cobros_y_guarda_nota(self):
        self.client.post(self.url, {"accion": "guardar", "nota_informativa": "Pago referencial 50", "cobro_reportado": "NaN", "pago_trabajador": "999"})
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.nota_informativa, "Pago referencial 50")
        self.assertIsNone(self.orden.cobro_reportado)
        self.assertEqual(str(self.orden.pago_trabajador), "98765.43")

    def test_revision_sin_confirmar_cobro(self):
        self.orden.valor_cliente = 50
        self.orden.pendiente_revision = True
        self.orden.resultado_reportado = "realizado"
        self.orden.save()
        self.client.force_login(User.objects.create_superuser("admin_operativo", password="test"))
        self.client.post(reverse("ordenes_trabajo:revisar", args=[self.orden.pk]), {"accion": "aprobar", "cobro_confirmado": "NaN"})
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado, "completada")
        self.assertFalse(self.orden.cobro_verificado)
        self.assertIsNone(self.orden.cobro_confirmado)

    def test_nota_privada_portal(self):
        self.orden.nota_informativa = "NOTA_INTERNA_123XYZ"
        self.orden.save()
        detalle, _ = self.portal_urls()
        self.assertNotContains(self.client.get(detalle), "NOTA_INTERNA_123XYZ")
