from types import SimpleNamespace
from django.test import SimpleTestCase, RequestFactory
from dashboard.views import _filtrar_estado_dia, _enlaces_estado_dia


class FiltrosOperativoTests(SimpleTestCase):
    def test_estados_mixtos(self):
        items = [SimpleNamespace(estado=e, es_orden=o) for e in ("pendiente", "realizado", "cancelado", "revision", "no_realizado") for o in (False, True)]
        self.assertEqual(len(_filtrar_estado_dia(items, "programados")), 8)
        self.assertEqual(len(_filtrar_estado_dia(items, "pendiente")), 2)
        self.assertEqual(len(_filtrar_estado_dia(items, "realizado")), 2)
        self.assertEqual(_filtrar_estado_dia(items, ""), items)

    def test_enlaces_conservan_filtros_y_restauran(self):
        req = RequestFactory().get("/dashboard/operativo/", {"ciudad": "Quito", "trabajador": "2", "fecha_seleccionada": "2026-12-06", "estado_dia": "pendiente"})
        enlaces = _enlaces_estado_dia(req, None)["enlaces_estado_dia"]
        self.assertNotIn("estado_dia=", enlaces["pendiente"])
        self.assertIn("estado_dia=realizado", enlaces["realizado"])
        for url in enlaces.values():
            self.assertIn("ciudad=Quito", url)
            self.assertIn("trabajador=2", url)
            self.assertIn("fecha_seleccionada=2026-12-06", url)
