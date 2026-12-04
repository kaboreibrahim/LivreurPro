"""Diagnostic (lecture seule) des identifiants UUID invalides en base.

Sur MySQL, Django stocke les UUIDField en texte (char(32)). Une valeur mal
formée (chaîne vide, identifiant tronqué, entier…) fait planter toute page qui
charge la ligne concernée, avec l'erreur
« ValueError: badly formed hexadecimal UUID string ».

Usage (sur le serveur) :
    python manage.py diagnostiquer_uuid

N'écrit rien en base : lit les valeurs brutes en SQL (sans les convertisseurs
de Django) et liste, pour chaque colonne UUID (clés primaires et clés
étrangères vers une table à clé UUID), les valeurs qui ne sont pas des UUID
valides.
"""
import uuid

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import connection, models


def _colonnes_uuid(model):
    """(champ, colonne) des colonnes stockant un UUID pour ce modèle."""
    for field in model._meta.concrete_fields:
        if isinstance(field, models.UUIDField):
            yield field, field.column
        elif field.is_relation and (field.many_to_one or field.one_to_one):
            target = getattr(field, 'target_field', None)
            if isinstance(target, models.UUIDField):
                yield field, field.column


def _est_uuid_valide(valeur):
    if isinstance(valeur, uuid.UUID):
        return True
    if isinstance(valeur, (bytes, bytearray)):
        valeur = valeur.decode('utf-8', 'replace')
    try:
        uuid.UUID(str(valeur))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


class Command(BaseCommand):
    help = "Liste (sans rien modifier) les valeurs UUID invalides stockées en base."

    def add_arguments(self, parser):
        parser.add_argument('--exemples', type=int, default=10,
                            help="Nombre maximum de lignes affichées par colonne (défaut : 10).")

    def handle(self, *args, **options):
        qn = connection.ops.quote_name
        total = 0
        self.stdout.write(f"Base : {connection.vendor} — {connection.settings_dict.get('NAME')}\n")

        with connection.cursor() as cursor:
            for model in apps.get_models():
                if model._meta.proxy or not model._meta.managed:
                    continue
                table = model._meta.db_table
                pk_col = model._meta.pk.column
                for field, column in _colonnes_uuid(model):
                    cursor.execute(
                        f"SELECT {qn(pk_col)}, {qn(column)} FROM {qn(table)} WHERE {qn(column)} IS NOT NULL"
                    )
                    invalides = [(pk, val) for pk, val in cursor.fetchall() if not _est_uuid_valide(val)]
                    if not invalides:
                        continue
                    total += len(invalides)
                    cible = ''
                    if field.is_relation:
                        cible = f" → référence {field.related_model._meta.db_table}"
                    self.stdout.write(self.style.ERROR(
                        f"\n✗ {model._meta.label}.{field.name} (table {table}, colonne {column}){cible} : "
                        f"{len(invalides)} valeur(s) invalide(s)"
                    ))
                    for pk, val in invalides[:options['exemples']]:
                        self.stdout.write(f"    ligne {pk_col}={pk!r} → valeur {val!r}")
                    if len(invalides) > options['exemples']:
                        self.stdout.write(f"    … et {len(invalides) - options['exemples']} autre(s)")

        if total:
            self.stdout.write(self.style.WARNING(
                f"\n{total} valeur(s) UUID invalide(s) trouvée(s). Aucune modification n'a été faite."
            ))
        else:
            self.stdout.write(self.style.SUCCESS("Aucune valeur UUID invalide trouvée."))
