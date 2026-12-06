from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse


class LimpiezaDashboardTests(TestCase):
    def test_panel_conserva_indicadores_y_retira_tarjetas(self):
        admin = User.objects.create_user(username="admin_limpieza", is_staff=True, is_superuser=True)
        self.client.force_login(admin)
        respuesta = self.client.get(reverse("dashboard"))
        self.assertEqual(respuesta.status_code, 200)
        for titulo in ("Ecosistema AQUO", "🧠 Asistente Técnico", "📄 Contratos y crecimiento", "🕘 Actividad reciente"):
            self.assertNotContains(respuesta, titulo)
        for titulo in ("Rentabilidad por ciudad", "Margen operativo base", "Inventario crítico", "Prioridades de hoy"):
            self.assertContains(respuesta, titulo)
