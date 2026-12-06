from decimal import Decimal
from uuid import uuid4
from django.contrib.auth.models import User
from django.urls import reverse
from django.test import TestCase
from . import test_operativo_contrato as fixtures
from inventario.models import MovimientoInventario


class ReversionConsumoTests(TestCase):
    setUp = fixtures.OperativoContratoTests.setUp
    crear_contrato = fixtures.OperativoContratoTests.crear_contrato
    verificar = fixtures.OperativoContratoTests.verificar
    def preparar(self, origen='contrato'):
        stock = self.stock if origen == 'contrato' else self.stock_tecnico
        self.client.post(reverse('ordenes_trabajo:consumir', args=[self.orden.pk]), dict(clave=str(uuid4()), producto=f'{origen}:{stock.pk}', cantidad='350', unidad='g'))
        original = MovimientoInventario.objects.get(orden_trabajo=self.orden)
        self.admin = User.objects.create_user('admin_reversion', is_staff=True)
        self.url = reverse('ordenes_trabajo:revertir_consumo', args=[self.orden.pk, original.pk])
        return original, stock

    def test_reversion_contrato(self):
        original, stock = self.preparar()
        self.client.force_login(self.admin)
        for _ in range(2):
            self.assertEqual(self.client.post(self.url, {'motivo':'Error de cantidad'}).status_code, 302)
        self.verificar('5', 2)
        reverso = MovimientoInventario.objects.get(revierte_consumo=original)
        self.assertEqual(reverso.usuario, self.admin)
        self.assertEqual(reverso.observacion, 'Error de cantidad')
        self.assertEqual(reverso.total_costo, -original.total_costo)

    def test_reversion_trabajador_reasignado(self):
        original, stock = self.preparar('trabajador')
        self.orden.trabajador = self.otro
        self.orden.save(update_fields=['trabajador'])
        self.client.force_login(self.admin)
        self.client.post(self.url, {'motivo':'Error'})
        self.verificar('5', 2)
        self.assertEqual(MovimientoInventario.objects.get(revierte_consumo=original).trabajador_id, self.tecnico.pk)

    def test_reversion_sin_permiso(self):
        self.preparar()
        self.assertEqual(self.client.post(self.url, {'motivo':'Error'}).status_code, 403)
        self.verificar('4.650', 1)

    def test_reversion_sin_motivo(self):
        self.preparar()
        self.client.force_login(self.admin)
        self.client.post(self.url, {'motivo':' '})
        self.verificar('4.650', 1)
