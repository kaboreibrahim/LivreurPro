"""Backend MySQL/MariaDB du projet : UUID stockés en char(32).

Pourquoi : les tables de production ont été créées sous Django 4.2, qui stocke
les UUIDField en char(32) (32 caractères hexadécimaux, sans tirets). Depuis
Django 5.0, sur MariaDB 10.7+, Django utilise le type natif UUID et écrit/cherche
les UUID au format à tirets (36 caractères). Sur nos colonnes char(32), cela
donne :
- à l'écriture, des identifiants tronqués à 32 caractères (« xxxxxxxx-xxxx-xxxx-
  xxxx-xxxxxxxx »), illisibles ensuite (« badly formed hexadecimal UUID string ») ;
- à la lecture par identifiant, aucune correspondance (pages « introuvable »).

Ce backend garde le comportement de Django 4.2 (char(32) + hexadécimal), en
cohérence avec le schéma existant, sans migration de données. Voir la note
« Migrating existing UUIDField on MariaDB 10.7+ » des release notes de Django 5.0.

Activé automatiquement par settings.py quand DB_ENGINE=django.db.backends.mysql.
"""
from django.db.backends.mysql import base, features


class DatabaseFeatures(features.DatabaseFeatures):
    has_native_uuid_field = False


class DatabaseWrapper(base.DatabaseWrapper):
    features_class = DatabaseFeatures
