from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from clientes.models import Cliente
from contratos.models import Contrato
from dashboard.models import Notificacion
from finanzas.models import AvisoFacturacion, Factura
from finanzas.alertas_financieras import generar_alertas_financieras
from finanzas.facturacion_externa import avisos_que_deben_alertar


class ResumenFacturacionTests(TestCase):
    def setUp(self):
        self.hoy = timezone.localdate()
        self.admin = get_user_model().objects.create_user(username="resumen_admin", is_staff=True)
        cliente = Cliente.objects.create(nombre="Prueba", telefono="0999999999", ciudad="Manta", direccion="Prueba")
        self.contrato = Contrato.objects.create(cliente=cliente, tipo="semanal", frecuencia="1_semanal", forma_pago="adelantado", precio_mensual=100, fecha_inicio=self.hoy, activo=False, generacion_automatica=False, requiere_factura=True, notificacion_factura_dias_antes=2)
        Contrato.objects.filter(pk=self.contrato.pk).update(activo=True)
        self.contrato.refresh_from_db()
        Factura.objects.create(cliente=cliente, contrato=self.contrato, numero="TEST-LEGACY", periodo_anio=self.hoy.year, periodo_mes=self.hoy.month, fecha_vencimiento=self.hoy, fecha_facturacion_programada=self.hoy, requiere_factura=True, factura_enviada=False, total=100)

    def aviso(self, cuota, dias, estado="pendiente"):
        return AvisoFacturacion.objects.create(contrato=self.contrato, periodo_anio=self.hoy.year, periodo_mes=self.hoy.month, cuota_numero=cuota, periodo_inicio=self.hoy, periodo_fin=self.hoy+timedelta(days=30), fecha_programada=self.hoy+timedelta(days=dias), estado=estado)

    @patch("finanzas.facturacion_externa.sincronizar_avisos_facturacion")
    def test_resumen_ignora_cartera_y_estados_cerrados(self, sync):
        self.aviso(1, 0, "realizada")
        self.aviso(2, 0, "anulada")
        self.aviso(3, 5)
        salida = StringIO()
        with patch("dashboard.views._send_push_to_user"):
            call_command("enviar_resumen_financiero_push", stdout=salida)
        self.assertIn("0 facturas pendientes", salida.getvalue())
        self.assertFalse(Notificacion.objects.filter(tipo__in=["factura_emitir", "factura_realizar"]).exists())

    @patch("finanzas.facturacion_externa.sincronizar_avisos_facturacion")
    def test_anticipo_y_cierre_de_alerta(self, sync):
        aviso = self.aviso(1, 2)
        Notificacion.objects.create(user=self.admin, tipo="factura_emitir", referencia_id=123, titulo="Legado", mensaje="Prueba")
        self.assertEqual([a.pk for a in avisos_que_deben_alertar(hoy=self.hoy)], [aviso.pk])
        generar_alertas_financieras()
        self.assertFalse(Notificacion.objects.filter(tipo="factura_emitir").exists())
        self.assertTrue(Notificacion.objects.filter(tipo="factura_realizar", referencia_id=aviso.pk).exists())
        aviso.marcar_realizada(self.admin)
        generar_alertas_financieras()
        self.assertFalse(Notificacion.objects.filter(tipo="factura_realizar").exists())

    def test_dry_run_no_escribe(self):
        self.aviso(1, 0)
        salida = StringIO()
        with patch("finanzas.management.commands.enviar_resumen_financiero_push.generar_alertas_financieras") as generar:
            call_command("enviar_resumen_financiero_push", dry_run=True, stdout=salida)
        generar.assert_not_called()
        self.assertIn("1 facturas pendientes", salida.getvalue())
        self.assertFalse(Notificacion.objects.exists())
