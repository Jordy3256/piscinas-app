from decimal import Decimal
from django.test import TestCase
from django.contrib.auth.models import User
from django.urls import reverse
from dashboard.views import _margen_base_datos, _totales_consumo_netos
from inventario.models import MovimientoInventario
from ordenes_trabajo import test_operativo_contrato as fixtures


class IntegridadConsumosTests(TestCase):
    setUp = fixtures.OperativoContratoTests.setUp
    crear_contrato = fixtures.OperativoContratoTests.crear_contrato
    consumir = fixtures.OperativoContratoTests.consumir

    def test_reversion_concilia_margen_e_inventario(self):
        self.insumo.costo = Decimal("10")
        self.insumo.save(update_fields=["costo"])
        self.consumir(self.stock)
        original = MovimientoInventario.objects.get(orden_trabajo=self.orden)
        qs = MovimientoInventario.objects.filter(orden_trabajo=self.orden)
        self.assertEqual(original.total_costo, Decimal("3.50"))
        self.assertEqual(_totales_consumo_netos(qs), {"c": Decimal("0.350"), "costo": Decimal("3.50")})
        def quimicos():
            return next(f["quimicos"] for f in _margen_base_datos(self.hoy, self.hoy)["filas"] if f["contrato"].pk == self.contrato.pk)
        self.assertEqual(quimicos(), Decimal("3.50"))
        self.client.force_login(User.objects.create_user("admin_integridad_5b", is_staff=True))
        url = reverse("ordenes_trabajo:revertir_consumo", args=[self.orden.pk, original.pk])
        for _ in range(2):
            self.assertEqual(self.client.post(url, {"motivo": "Corrección"}).status_code, 302)
        self.assertEqual(qs.count(), 2)
        self.assertEqual(_totales_consumo_netos(qs), {"c": Decimal("0"), "costo": Decimal("0")})
        self.assertEqual(quimicos(), Decimal("0"))
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.stock, Decimal("5"))
