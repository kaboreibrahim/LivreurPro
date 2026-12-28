import uuid
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from unittest import skipIf

from django.core.management import call_command
from django.db import connection, models
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from Auth.models import CustomUser
from Demande.models import DCL, ClientInvite, FactureCounter
from Gestionnaire.models import LivraisonManuelle


class FacturationProformaTests(TestCase):
    """Cycle de facturation : proforma (modifiable) → facture définitive (figée)."""

    def setUp(self):
        self.gestionnaire = CustomUser.objects.create_user(
            username='gest', password='pwd-test-123', role='gestionnaire', is_staff=True,
        )
        self.client.force_login(self.gestionnaire)
        self.demande = DCL.objects.create(
            adresse_depart='Cocody', adresse_destination='Plateau',
            description_colis='Carton de livres', poids_colis=Decimal('2'),
            valeur_colis=Decimal('10000'), date_recuperation=timezone.now(),
            cout_livraison=Decimal('3000'), statut='TERMINEE',
        )

    def _url(self, name, obj=None):
        return reverse(f'Gestionnaire:{name}', kwargs={'pk': (obj or self.demande).pk})

    # ── DCL ────────────────────────────────────────────────────────────────

    def test_creation_donne_une_proforma_sans_numero_definitif(self):
        self.client.post(self._url('creer_proforma'), {'designation': 'Livres <fragiles> & cartons'})
        self.demande.refresh_from_db()

        self.assertTrue(self.demande.numero_proforma.startswith('PRO-'))
        self.assertIsNone(self.demande.numero_facture)
        self.assertEqual(self.demande.facture_statut, 'PROFORMA')

        # Le PDF (GET) imprime la proforma et n'attribue pas de numéro définitif
        response = self.client.get(self._url('facture_pdf'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn(self.demande.numero_proforma, response['Content-Disposition'])
        self.demande.refresh_from_db()
        self.assertIsNone(self.demande.numero_facture)
        self.assertFalse(FactureCounter.objects.filter(type_document='FACT').exists())

    def test_proforma_modifiable_puis_figee_apres_validation(self):
        self.client.post(self._url('creer_proforma'), {'designation': 'Livres'})
        self.client.post(self._url('modifier_proforma'), {'designation': 'Livres reliés', 'montant': '4500,50'})
        self.demande.refresh_from_db()
        self.assertEqual(self.demande.designation_facture, 'Livres reliés')
        self.assertEqual(self.demande.cout_livraison, Decimal('4500.50'))
        self.assertEqual(self.demande.statut, 'TERMINEE')  # statut inchangé

        self.client.post(self._url('valider_facture'))
        self.demande.refresh_from_db()
        self.assertTrue(self.demande.numero_facture.startswith('FACT-'))
        self.assertEqual(self.demande.facture_statut, 'DEFINITIVE')

        # Plus aucune modification possible : ni la proforma, ni le prix
        self.client.post(self._url('modifier_proforma'), {'designation': 'Autre', 'montant': '1'})
        self.client.post(self._url('modifier_prix'), {'prix': '1', 'nouveau_statut': 'VALIDATION_CLIENT'})
        self.demande.refresh_from_db()
        self.assertEqual(self.demande.designation_facture, 'Livres reliés')
        self.assertEqual(self.demande.cout_livraison, Decimal('4500.50'))
        self.assertEqual(self.demande.statut, 'TERMINEE')

        # Re-valider ne change pas le numéro
        numero = self.demande.numero_facture
        self.client.post(self._url('valider_facture'))
        self.demande.refresh_from_db()
        self.assertEqual(self.demande.numero_facture, numero)

        response = self.client.get(self._url('facture_pdf'))
        self.assertEqual(response.status_code, 200)
        self.assertIn(numero, response['Content-Disposition'])

    def test_pages_affichent_l_etat_de_la_facture(self):
        detail = reverse('Gestionnaire:detail_demande', kwargs={'pk': self.demande.pk})

        response = self.client.get(detail)
        self.assertContains(response, 'Créer la facture (proforma)')
        self.assertContains(response, 'value="3000.00"')  # montant non localisé (input number)

        self.client.post(self._url('creer_proforma'), {'designation': 'Livres'})
        response = self.client.get(detail)
        self.assertContains(response, 'Modifier la proforma')
        self.assertContains(response, 'Valider → facture définitive')

        self.client.post(self._url('valider_facture'))
        self.demande.refresh_from_db()
        response = self.client.get(detail)
        self.assertContains(response, f'Imprimer la facture définitive ({self.demande.numero_facture})')
        self.assertContains(response, f'data-print-facture="{self.demande.numero_facture}"')
        self.assertContains(response, 'id="mlp-print"')
        self.assertContains(response, 'id="mlp-skeleton" class="sk-dashboard"')
        self.assertNotContains(response, 'mlp-loader')
        self.assertNotContains(response, 'Modifier la proforma')
        self.assertNotContains(response, 'data-bs-target="#modifierPrixModal"')

        LivraisonManuelle.objects.create(
            date_livraison=date.today(), client_nom='OOA', nature_colis='Flexitank',
            lieu_depart='Port', lieu_arrivee='Yopougon', montant=Decimal('25000'),
        )
        response = self.client.get(reverse('Gestionnaire:livraisons_manuelles_liste'))
        self.assertContains(response, 'Proforma')
        self.assertContains(response, "'25000.00'")
        self.assertNotContains(response, 'data-print-facture=')  # proforma : pas d'animation
        # Menu « ⋯ » : toutes les actions d'une proforma
        self.assertContains(response, 'class="btn-kebab" data-bs-toggle="dropdown"', count=1)
        for action in ('Imprimer la proforma', 'Valider → facture définitive', 'Modifier', 'Supprimer'):
            self.assertContains(response, action)

        # Une fois validée : impression seulement
        livraison = LivraisonManuelle.objects.get()
        self.client.post(self._url('valider_facture_livraison_manuelle', livraison))
        livraison.refresh_from_db()
        response = self.client.get(reverse('Gestionnaire:livraisons_manuelles_liste'))
        self.assertContains(response, f'data-print-facture="{livraison.numero_facture}"')
        self.assertContains(response, 'Validée : ni modifiable, ni supprimable')
        self.assertNotContains(response, 'Valider → facture définitive')

    def test_dashboard_file_a_traiter(self):
        attente = DCL.objects.create(
            adresse_depart='Bassam', adresse_destination='Cocody', description_colis='Sac',
            poids_colis=Decimal('1'), valeur_colis=Decimal('5000'), date_recuperation=timezone.now(),
        )
        self.client.post(self._url('creer_proforma'), {'designation': 'Livres'})
        url = reverse('Gestionnaire:Dashbord_Gestionnaire')

        # Nombre de requêtes constant (pas de N+1), session/user/notifications inclus
        with self.assertNumQueries(15):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, attente.ref)                 # « Prix à définir »
        self.assertContains(response, 'PRO-')                      # « Proformas à valider »
        self.assertContains(response, 'id="db-chart-data"')
        self.assertContains(response, "Chiffre d&#x27;affaires du mois")

        # Réservé aux gestionnaires
        client_user = CustomUser.objects.create_user(username='cli', password='pwd-test-123', role='client')
        self.client.force_login(client_user)
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_squelette_sur_les_pages_publiques(self):
        self.client.logout()
        self.assertContains(self.client.get(reverse('Accueil')), 'id="mlp-skeleton" class="sk-site"')
        self.assertContains(self.client.get(reverse('login')), 'id="mlp-skeleton" class="sk-auth"')

    def test_facture_definitive_garde_la_date_de_la_proforma(self):
        self.client.post(self._url('creer_proforma'), {'designation': 'Livres'})
        # Proforma créée le mois précédent, validée aujourd'hui
        date_proforma = (timezone.now().replace(day=1) - timedelta(days=3)).replace(hour=9, minute=30, second=0, microsecond=0)
        DCL.objects.filter(pk=self.demande.pk).update(date_proforma=date_proforma)

        response = self.client.post(self._url('valider_facture'), follow=True)
        self.demande.refresh_from_db()

        self.assertEqual(self.demande.date_facture, date_proforma)
        periode = timezone.localtime(date_proforma)
        self.assertEqual(self.demande.numero_facture, f"FACT-{periode.year}-{periode.month:02d}-0001")
        self.assertContains(response, f"datée du {periode:%d/%m/%Y}")

    def test_date_de_facturation_saisie_conservee(self):
        jour = timezone.localdate() - timedelta(days=40)

        # Date future refusée
        demain = (timezone.localdate() + timedelta(days=1)).isoformat()
        self.client.post(self._url('creer_proforma'), {'designation': 'Livres', 'date_facturation': demain})
        self.demande.refresh_from_db()
        self.assertIsNone(self.demande.numero_proforma)

        # Date saisie à la création, puis modifiée sur la proforma
        self.client.post(self._url('creer_proforma'), {'designation': 'Livres', 'date_facturation': timezone.localdate().isoformat()})
        self.client.post(self._url('modifier_proforma'), {
            'designation': 'Livres', 'montant': '3000', 'date_facturation': jour.isoformat(),
        })
        self.client.post(self._url('valider_facture'))
        self.demande.refresh_from_db()

        self.assertEqual(timezone.localtime(self.demande.date_facture).date(), jour)
        self.assertEqual(self.demande.date_facture, self.demande.date_proforma)
        self.assertTrue(self.demande.numero_facture.startswith(f"FACT-{jour.year}-{jour.month:02d}-"))

    def test_livraison_manuelle_facturee_a_la_date_saisie(self):
        jour = timezone.localdate() - timedelta(days=10)
        self.client.post(reverse('Gestionnaire:creer_livraison_manuelle'), {
            'date_livraison': jour.isoformat(), 'client_nom': 'OOA', 'nature_colis': 'Flexitank',
            'lieu_depart': 'Port', 'lieu_arrivee': 'Yopougon', 'montant': '25000',
        })
        livraison = LivraisonManuelle.objects.get()
        self.assertEqual(timezone.localtime(livraison.date_proforma).date(), jour)

        # Date de la ligne modifiée pendant la proforma → la facture suit
        nouveau_jour = jour - timedelta(days=2)
        self.client.post(self._url('modifier_livraison_manuelle', livraison), {
            'date_livraison': nouveau_jour.isoformat(), 'client_nom': 'OOA', 'nature_colis': 'Flexitank',
            'lieu_depart': 'Port', 'lieu_arrivee': 'Yopougon', 'montant': '25000',
        })
        self.client.post(self._url('valider_facture_livraison_manuelle', livraison))
        livraison.refresh_from_db()
        self.assertEqual(timezone.localtime(livraison.date_facture).date(), nouveau_jour)

    def test_validation_impossible_sans_proforma(self):
        self.client.post(self._url('valider_facture'))
        self.demande.refresh_from_db()
        self.assertIsNone(self.demande.numero_facture)
        self.assertEqual(self.client.get(self._url('facture_pdf')).status_code, 404)

    def test_montant_invalide_refuse(self):
        self.client.post(self._url('creer_proforma'), {'designation': 'Livres'})
        for montant in ['abc', '-5', 'NaN', '999999999999']:
            self.client.post(self._url('modifier_proforma'), {'designation': 'X', 'montant': montant})
        self.demande.refresh_from_db()
        self.assertEqual(self.demande.designation_facture, 'Livres')
        self.assertEqual(self.demande.cout_livraison, Decimal('3000'))

    # ── Livraisons manuelles + séquences partagées ─────────────────────────

    def test_livraison_manuelle_et_sequence_fact_continue(self):
        self.client.post(reverse('Gestionnaire:creer_livraison_manuelle'), {
            'date_livraison': date.today().isoformat(), 'client_nom': 'OOA',
            'nature_colis': 'Flexitank', 'lieu_depart': 'Port', 'lieu_arrivee': 'Yopougon',
            'montant': '25000',
        })
        livraison = LivraisonManuelle.objects.get()
        self.assertTrue(livraison.numero_proforma.startswith('PRO-'))
        self.assertIsNone(livraison.numero_facture)

        # Proforma : PDF imprimable, ligne encore modifiable
        self.assertEqual(self.client.get(self._url('facture_livraison_manuelle_pdf', livraison)).status_code, 200)
        livraison.refresh_from_db()
        self.assertIsNone(livraison.numero_facture)

        # Une proforma DCL abandonnée ne doit pas créer de trou dans la séquence FACT
        self.client.post(self._url('creer_proforma'), {'designation': 'Livres'})

        self.client.post(self._url('valider_facture_livraison_manuelle', livraison))
        livraison.refresh_from_db()
        now = timezone.now()
        self.assertEqual(livraison.numero_facture, f"FACT-{now.year}-{now.month:02d}-0001")

        # Verrouillée après validation
        self.client.post(self._url('modifier_livraison_manuelle', livraison), {
            'date_livraison': date.today().isoformat(), 'client_nom': 'Autre',
            'nature_colis': 'X', 'lieu_depart': 'X', 'lieu_arrivee': 'X', 'montant': '1',
        })
        livraison.refresh_from_db()
        self.assertEqual(livraison.client_nom, 'OOA')

        self.client.post(self._url('valider_facture'))
        self.demande.refresh_from_db()
        self.assertEqual(self.demande.numero_facture, f"FACT-{now.year}-{now.month:02d}-0002")


@skipIf(connection.vendor == 'postgresql', "PostgreSQL a un vrai type UUID : impossible d'y stocker une valeur invalide")
class DiagnosticUUIDTests(TestCase):
    """Reproduit l'erreur de production (MySQL : UUID stockés en texte)."""

    def _tronquer(self, model, obj, colonnes_liees=()):
        """Simule l'import MySQL : UUID avec tirets tronqué à 32 caractères."""
        tronque = str(obj.pk)[:32]
        with connection.cursor() as cursor:
            cursor.execute(f'UPDATE "{model._meta.db_table}" SET id = %s WHERE id = %s', [tronque, obj.pk.hex])
            for table, colonne in colonnes_liees:
                cursor.execute(f'UPDATE "{table}" SET "{colonne}" = %s WHERE "{colonne}" = %s', [tronque, obj.pk.hex])
        return tronque

    def test_detecte_et_corrige_les_uuid_tronques(self):
        livraison = LivraisonManuelle.objects.create(
            date_livraison=date.today(), client_nom='OOA', nature_colis='Flexitank',
            lieu_depart='Port', lieu_arrivee='Yopougon', montant=Decimal('25000'),
        )
        invite = ClientInvite.objects.create(nom='Koné', prenom='Awa', telephone='0700000000')
        demande = DCL.objects.create(
            adresse_depart='A', adresse_destination='B', description_colis='X', client_invite=invite,
            poids_colis=Decimal('1'), valeur_colis=Decimal('1'), date_recuperation=timezone.now(),
        )
        lm_tronque = self._tronquer(LivraisonManuelle, livraison)
        self._tronquer(ClientInvite, invite, [(DCL._meta.db_table, 'client_invite_id')])

        # C'est exactement l'erreur vue en production
        with self.assertRaisesMessage(ValueError, 'badly formed hexadecimal UUID string'):
            list(LivraisonManuelle.objects.all())

        # Diagnostic : lecture seule
        out = StringIO()
        call_command('diagnostiquer_uuid', stdout=out)
        self.assertIn('Gestionnaire.LivraisonManuelle.id', out.getvalue())
        self.assertIn(repr(lm_tronque), out.getvalue())
        with self.assertRaises(ValueError):
            list(LivraisonManuelle.objects.all())

        # Correction
        out = StringIO()
        call_command('diagnostiquer_uuid', '--corriger', stdout=out)
        self.assertIn('Toutes les valeurs UUID sont maintenant valides', out.getvalue())

        repare = LivraisonManuelle.objects.get()
        self.assertTrue(repare.pk.hex.startswith(lm_tronque.replace('-', '')))
        self.assertEqual(repare.client_nom, 'OOA')
        # La clé étrangère suit la nouvelle clé primaire
        self.assertEqual(DCL.objects.select_related('client_invite').get(ref=demande.ref).client_invite.nom, 'Koné')


class MariaDBUUIDBackendTests(SimpleTestCase):
    """Production (MariaDB 10.7+, tables créées sous Django 4.2 en char(32))."""

    def _wrapper(self, module):
        from importlib import import_module
        wrapper = import_module(f'{module}.base').DatabaseWrapper(
            {**connection.settings_dict, 'ENGINE': module}, alias='mariadb_test')
        # Simule un serveur MariaDB 11 sans s'y connecter
        wrapper.__dict__['mysql_is_mariadb'] = True
        wrapper.__dict__['mysql_version'] = (11, 4, 0)
        return wrapper

    def test_django_standard_ecrit_des_uuid_de_36_caracteres(self):
        wrapper = self._wrapper('django.db.backends.mysql')
        valeur = uuid.uuid4()
        self.assertTrue(wrapper.features.has_native_uuid_field)
        self.assertEqual(len(str(models.UUIDField().get_db_prep_value(valeur, wrapper))), 36)  # → tronqué en char(32)

    def test_backend_du_projet_garde_le_char32(self):
        wrapper = self._wrapper('LivreurPro.db.mysql')
        valeur = uuid.uuid4()
        self.assertFalse(wrapper.features.has_native_uuid_field)
        self.assertEqual(wrapper.data_types['UUIDField'], 'char(32)')
        self.assertEqual(models.UUIDField().get_db_prep_value(valeur, wrapper), valeur.hex)
        self.assertEqual(wrapper.vendor, 'mysql')
