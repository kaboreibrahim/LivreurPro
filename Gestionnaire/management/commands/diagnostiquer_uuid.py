"""Diagnostic (et correction sur demande) des identifiants UUID invalides en base.

Sur MySQL, Django stocke les UUIDField en texte (char(32)). Une valeur mal
formée — typiquement un UUID avec tirets (36 caractères) tronqué à 32 lors d'un
import SQL — fait planter toute page qui charge la ligne concernée, avec
l'erreur « ValueError: badly formed hexadecimal UUID string ».

Usage (sur le serveur) :
    python manage.py diagnostiquer_uuid              # lecture seule
    python manage.py diagnostiquer_uuid --corriger   # répare (faire une sauvegarde avant)

Correction :
- clé primaire invalide → remplacée par un UUID valide qui conserve les
  caractères hexadécimaux d'origine (préfixe reconnaissable), complétés au
  hasard ; toutes les clés étrangères qui pointaient vers l'ancienne valeur sont
  mises à jour avec la même nouvelle valeur ;
- clé étrangère vide ('') sur un champ facultatif → remise à NULL ;
- tout autre cas est seulement signalé (à corriger à la main).
"""
import uuid

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import connection, models, transaction


def _colonnes_uuid(model):
    """(champ, colonne) des colonnes stockant un UUID pour ce modèle."""
    for field in model._meta.concrete_fields:
        if isinstance(field, models.UUIDField):
            yield field, field.column
        elif field.is_relation and (field.many_to_one or field.one_to_one):
            if isinstance(getattr(field, 'target_field', None), models.UUIDField):
                yield field, field.column


def _texte(valeur):
    if isinstance(valeur, (bytes, bytearray)):
        return valeur.decode('utf-8', 'replace')
    return str(valeur)


def _est_uuid_valide(valeur):
    if isinstance(valeur, uuid.UUID):
        return True
    try:
        uuid.UUID(_texte(valeur))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _uuid_repare(valeur, existants):
    """Nouvel UUID valide qui garde les caractères hexadécimaux d'origine."""
    hexa = ''.join(c for c in _texte(valeur).lower() if c in '0123456789abcdef')[:32]
    while True:
        candidat = uuid.UUID((hexa + uuid.uuid4().hex)[:32])
        if candidat.hex not in existants:
            return candidat


class Command(BaseCommand):
    help = "Liste les valeurs UUID invalides stockées en base (et les corrige avec --corriger)."

    def add_arguments(self, parser):
        parser.add_argument('--exemples', type=int, default=10,
                            help="Nombre maximum de lignes affichées par colonne (défaut : 10).")
        parser.add_argument('--corriger', action='store_true',
                            help="Répare les valeurs invalides (faire une sauvegarde de la base avant).")

    def handle(self, *args, **options):
        self.qn = connection.ops.quote_name
        self.stdout.write(f"Base : {connection.vendor} — {connection.settings_dict.get('NAME')}")
        if connection.vendor == 'mysql':
            self._afficher_types_colonnes()
        self.stdout.write('')

        invalides = self._scanner(options['exemples'])
        total = sum(len(v) for v in invalides.values())
        if not total:
            self.stdout.write(self.style.SUCCESS("Aucune valeur UUID invalide trouvée."))
            return
        if not options['corriger']:
            self.stdout.write(self.style.WARNING(
                f"\n{total} valeur(s) UUID invalide(s) trouvée(s). Aucune modification n'a été faite.\n"
                f"Pour les réparer (après sauvegarde de la base) : python manage.py diagnostiquer_uuid --corriger"
            ))
            return

        self._corriger(invalides)
        restant = sum(len(v) for v in self._scanner(0, silencieux=True).values())
        if restant:
            self.stdout.write(self.style.WARNING(f"\n{restant} valeur(s) restent à corriger à la main."))
        else:
            self.stdout.write(self.style.SUCCESS("\nToutes les valeurs UUID sont maintenant valides."))

    # ── Analyse ─────────────────────────────────────────────────────────────

    def _scanner(self, exemples, silencieux=False):
        """{(model, field): [(pk brut, valeur brute), …]} des valeurs invalides."""
        qn = self.qn
        resultat = {}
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
                    lignes = [(pk, val) for pk, val in cursor.fetchall() if not _est_uuid_valide(val)]
                    if not lignes:
                        continue
                    resultat[(model, field)] = lignes
                    if silencieux:
                        continue
                    cible = f" → référence {field.related_model._meta.db_table}" if field.is_relation else ''
                    self.stdout.write(self.style.ERROR(
                        f"\n✗ {model._meta.label}.{field.name} (table {table}, colonne {column}){cible} : "
                        f"{len(lignes)} valeur(s) invalide(s)"
                    ))
                    for pk, val in lignes[:exemples]:
                        self.stdout.write(f"    ligne {pk_col}={pk!r} → valeur {val!r}")
                    if len(lignes) > exemples:
                        self.stdout.write(f"    … et {len(lignes) - exemples} autre(s)")
        return resultat

    # ── Types de colonnes (MySQL/MariaDB) ───────────────────────────────────

    def _afficher_types_colonnes(self):
        """Type réel des colonnes UUID, comparé au format qu'utilise Django."""
        natif = connection.features.has_native_uuid_field
        self.stdout.write(
            f"Moteur : {connection.settings_dict.get('ENGINE')} — Django écrit les UUID "
            f"{'au format natif à tirets (36 car.)' if natif else 'en hexadécimal char(32)'}"
        )
        types = {}
        with connection.cursor() as cursor:
            for model in apps.get_models():
                if model._meta.proxy or not model._meta.managed:
                    continue
                for field, column in _colonnes_uuid(model):
                    types.setdefault(self._type_colonne(cursor, model._meta.db_table, column), []).append(
                        f"{model._meta.db_table}.{column}")
        for type_col, colonnes in sorted(types.items()):
            incoherent = (type_col == 'uuid') != natif
            ligne = f"  Colonnes UUID en {type_col} : {len(colonnes)}"
            if incoherent:
                self.stdout.write(self.style.ERROR(ligne + "  ← incohérent avec le format utilisé par Django"))
                for c in colonnes:
                    self.stdout.write(f"      {c}")
            else:
                self.stdout.write(self.style.SUCCESS(ligne + "  ✓"))

    def _type_colonne(self, cursor, table, column):
        cursor.execute(
            "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
            [table, column],
        )
        row = cursor.fetchone()
        return _texte(row[0]).lower() if row else '?'

    def _valeur_pour_colonne(self, cursor, table, column, valeur):
        """Format attendu par la colonne réelle, indépendamment du mode de Django."""
        if connection.vendor == 'mysql':
            return str(valeur) if self._type_colonne(cursor, table, column) == 'uuid' else valeur.hex
        if connection.vendor == 'postgresql':
            return valeur
        return valeur.hex

    # ── Correction ──────────────────────────────────────────────────────────

    def _corriger(self, invalides):
        qn = self.qn
        self.stdout.write("\nCorrection…")
        with transaction.atomic(), connection.cursor() as cursor:
            if connection.vendor == 'mysql':
                # Les clés étrangères pointant vers une clé primaire réparée sont
                # mises à jour juste après : on suspend la vérification le temps du lot.
                cursor.execute("SET FOREIGN_KEY_CHECKS = 0")
            try:
                # 1) Clés primaires : nouvelle valeur + report sur les clés étrangères
                for (model, field), lignes in invalides.items():
                    if not field.primary_key:
                        continue
                    table = model._meta.db_table
                    cursor.execute(f"SELECT {qn(field.column)} FROM {qn(table)}")
                    existants = {_texte(v).replace('-', '').lower() for (v,) in cursor.fetchall()}
                    for _, ancien in lignes:
                        nouveau = _uuid_repare(ancien, existants)
                        existants.add(nouveau.hex)
                        valeur_db = self._valeur_pour_colonne(cursor, table, field.column, nouveau)
                        cursor.execute(
                            f"UPDATE {qn(table)} SET {qn(field.column)} = %s WHERE {qn(field.column)} = %s",
                            [valeur_db, ancien],
                        )
                        if not cursor.rowcount:
                            self.stdout.write(self.style.ERROR(f"  {model._meta.label} : {ancien!r} — aucune ligne modifiée"))
                            continue
                        self.stdout.write(f"  {model._meta.label} : {ancien!r} → {valeur_db!r}")
                        for rel in model._meta.related_objects:
                            fk = rel.field
                            if not fk.concrete or fk.target_field != field:
                                continue
                            rel_table = fk.model._meta.db_table
                            cursor.execute(
                                f"UPDATE {qn(rel_table)} SET {qn(fk.column)} = %s WHERE {qn(fk.column)} = %s",
                                [valeur_db, ancien],
                            )
                            if cursor.rowcount:
                                self.stdout.write(f"      ↳ {cursor.rowcount} référence(s) mise(s) à jour dans {rel_table}.{fk.column}")

                # 2) Clés étrangères vides sur un champ facultatif → NULL
                for (model, field), lignes in invalides.items():
                    if field.primary_key or not field.null:
                        continue
                    table = model._meta.db_table
                    cursor.execute(
                        f"UPDATE {qn(table)} SET {qn(field.column)} = NULL WHERE {qn(field.column)} = %s", ['']
                    )
                    if cursor.rowcount:
                        self.stdout.write(f"  {model._meta.label}.{field.name} : {cursor.rowcount} valeur(s) vide(s) → NULL")
            finally:
                if connection.vendor == 'mysql':
                    cursor.execute("SET FOREIGN_KEY_CHECKS = 1")
