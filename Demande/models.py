from urllib import request
import datetime
from django.db import models, transaction
from django.utils import timezone
import uuid
from django.conf import settings
from safedelete.models import SafeDeleteModel
from django.core.validators import MinValueValidator, FileExtensionValidator
from django.core.files.storage import FileSystemStorage
import os
from django_lifecycle import LifecycleModel

# Utilisation de MEDIA_ROOT défini dans settings.py
imageFs = FileSystemStorage(location=os.path.join(str(settings.BASE_DIR), '/medias/'))


class ClientInvite(models.Model):
    """Représente un client non inscrit ayant soumis une demande publique."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    nom = models.CharField(max_length=100, verbose_name="Nom")
    prenom = models.CharField(max_length=100, verbose_name="Prénom")
    telephone = models.CharField(max_length=20, verbose_name="Téléphone")
    email = models.EmailField(blank=True, null=True, verbose_name="Email")
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        verbose_name = "Client invité"
        verbose_name_plural = "Clients invités"

    def __str__(self):
        return f"{self.prenom} {self.nom} ({self.telephone})"

    def get_full_name(self):
        return f"{self.prenom} {self.nom}"


class FacturableMixin:
    """Cycle de vie commun à tous les documents facturables (DCL, LivraisonManuelle…).

    1. Création → **proforma** (numéro PRO-AAAA-MM-NNNN) : document provisoire,
       encore modifiable (désignation, montant…).
    2. Validation → **facture définitive** (numéro FACT-AAAA-MM-NNNN) : figée,
       plus aucune modification possible.

    Le modèle doit déclarer les champs `numero_proforma`/`date_proforma` et
    `numero_facture`/`date_facture`.
    """

    @property
    def facture_statut(self):
        """'DEFINITIVE', 'PROFORMA' ou None (aucune facture créée)."""
        if self.numero_facture:
            return 'DEFINITIVE'
        if self.numero_proforma:
            return 'PROFORMA'
        return None

    @property
    def est_facture_definitive(self):
        return bool(self.numero_facture)

    @property
    def est_proforma(self):
        return bool(self.numero_proforma) and not self.numero_facture

    def get_or_create_numero_proforma(self):
        return assign_numero_proforma(self)

    def get_or_create_numero_facture(self):
        """Valide la facture : attribue (une seule fois) le numéro définitif
        FACT-AAAA-MM-NNNN — séquence mensuelle partagée par tous les documents
        facturables (voir assign_numero_facture)."""
        return assign_numero_facture(self)


#### DCL Demande de course en ligne  #####
class DCL(FacturableMixin, SafeDeleteModel, LifecycleModel):

    id=models.UUIDField("ID",primary_key=True,default=uuid.uuid4,editable=False)

    # Client connecté (null pour les demandes publiques d'invités)
    client = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='demandes',
        verbose_name="client",
        limit_choices_to={'role': 'client'},
        null=True,
        blank=True,
    )

    # Client invité (non inscrit, demande publique)
    client_invite = models.ForeignKey(
        ClientInvite,
        on_delete=models.SET_NULL,
        related_name='demandes',
        verbose_name="Client invité",
        null=True,
        blank=True,
    )
     
    # Informations sur les lieux
    adresse_depart = models.CharField(max_length=255,verbose_name="Adresse de depart")
    adresse_destination = models.CharField(max_length=255,verbose_name="Adresse de destination")
    # Coordonnées GPS (optionnel mais utile pour le suivi)
    latitude_depart = models.FloatField(
        null=True, 
        blank=True, 
        verbose_name="Latitude de depart  "
    )
    
    longitude_depart = models.FloatField(
     
        null=True, 
        blank=True, 
        verbose_name="Longitude de depart"
    )
    
    latitude_destination = models.FloatField(
        null=True, 
        blank=True, 
        verbose_name="Latitude de destination"
    )
    
    longitude_destination = models.FloatField(
        null=True, 
        blank=True, 
        verbose_name="Longitude de destination"
    )
    Contact_destinateur = models.CharField(max_length=255, blank=True, null=True)


    # Informations du colis
    description_colis = models.TextField(
        verbose_name="Description du colis",
        help_text="Donnez un aperçu détaillé du contenu du colis"
    )
    UNITE_POIDS_CHOICES = [
        ('Kg', 'Kg (Kilogramme)'),
        ('T', 'T (Tonne)'),
    ]
    unite_poids = models.CharField(
        max_length=2,
        choices=UNITE_POIDS_CHOICES,
        default='Kg',
        verbose_name="Unité de poids",
    )
    poids_colis = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        verbose_name="Poids du colis",
        validators=[MinValueValidator(0.01, "Le poids doit être supérieur à 0")]
    )
    valeur_colis = models.DecimalField(
        max_digits=10, 
        decimal_places=2, 
        verbose_name="Valeur du colis (FCFA)",
        validators=[MinValueValidator(0, "La valeur ne peut pas être négative")]
    )
    # Dates
    date_demande = models.DateTimeField(
        default=timezone.now, 
        editable=False, 
        verbose_name="Date de la demande"
    )
    
    date_recuperation = models.DateTimeField(
        verbose_name="Date et heure de récupération",
        help_text="Date souhaitée pour la récupération du colis"
    )
    
    # Type de course : Expresse ou Classique
    TYPE_COURSE_CHOICES = [
        ('EXPRESSE', 'Expresse'),
        ('CLASSIQUE', 'Classique'),
    ]
    type_course = models.CharField(
        max_length=10, choices=TYPE_COURSE_CHOICES, default='CLASSIQUE', verbose_name="Type de course"
    )

    # Statut de la demande
    STATUT_CHOICES = [
            ('EN_ATTENTE', ' En attente'),
            ('VALIDATION_CLIENT', '  Prix validé par le client'),
            ('VALIDATION_LIVREUR', ' Validation livreur'),
            ('LIVREUR_ROUTE', ' Livreur en route pour récupération du colis'),
            ('RECEPTION_COLIS', ' Récupération du colis'),
            ('LIVRAISON_EN_ROUTE', ' Livraison en route'),
            ('TERMINEE', ' Livrée'),
            ('ANNULEE', ' Annulée'),
        ]

    statut = models.CharField(max_length=30, choices=STATUT_CHOICES, default='EN_ATTENTE', verbose_name="Statut de la demande")
    
    # Coursier
    coursier = models.ForeignKey(
        settings.AUTH_USER_MODEL, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True, 
        related_name='livraisons',
        verbose_name="Coursier",
        limit_choices_to={'role': 'livreur'}
    )
    
    # Photos du colis
    photo_colis1 = models.ImageField(
        upload_to='photos_colis/%Y/%m/',
        blank=True, 
        null=True, 
        verbose_name="Photo du colis 1",
        validators=[
            FileExtensionValidator(
                allowed_extensions=['jpg', 'jpeg', 'png', 'gif'],
                message="Format de fichier non supporté. Utilisez jpg, jpeg, png ou gif."
            )
        ],
        help_text="Téléchargez une photo du colis (max 5 Mo)"
    )
    
    photo_colis2 = models.ImageField(
        upload_to='photos_colis/%Y/%m/',
        blank=True, 
        null=True, 
        verbose_name="Photo du colis 2",
        validators=[
            FileExtensionValidator(
                allowed_extensions=['jpg', 'jpeg', 'png', 'gif'],
                message="Format de fichier non supporté. Utilisez jpg, jpeg, png ou gif."
            )
        ],
        help_text="Téléchargez une deuxième photo du colis (optionnel)"
    )
    
    # Informations supplémentaires
    instructions = models.TextField(
        blank=True, 
        null=True, 
        verbose_name="Instructions supplémentaires",
        help_text="Toute instruction spécifique pour le livreur"
    )
    
     # Nouveau champ pour la référence unique
    ref = models.CharField(max_length=20, unique=True, editable=False, verbose_name="Référence")
    
    
     # Nouveau champ pour le coût
    cout_livraison = models.DecimalField(
        max_digits=10, 
        decimal_places=2, 
        null=True, 
        blank=True, 
        verbose_name="Coût de livraison"
    )

    distance = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    # Champs pour la livraison finale
    signature_destinataire = models.TextField(
        blank=True, null=True,
        verbose_name="Signature du destinataire",
        help_text="Signature en base64 (PNG)"
    )
    signature_expediteur = models.TextField(
        blank=True, null=True,
        verbose_name="Signature de l'expéditeur",
        help_text="Signature en base64 (PNG) — capturée uniquement pour les demandes invité (sans compte client)"
    )
    date_livraison = models.DateTimeField(
        null=True, blank=True,
        verbose_name="Date de livraison effective"
    )

    # Facturation — proforma (modifiable) puis facture définitive (figée), voir FacturableMixin
    numero_proforma = models.CharField(
        max_length=30, unique=True, null=True, blank=True,
        verbose_name="Numéro de proforma"
    )
    date_proforma = models.DateTimeField(
        null=True, blank=True,
        verbose_name="Date de la proforma"
    )
    numero_facture = models.CharField(
        max_length=30, unique=True, null=True, blank=True,
        verbose_name="Numéro de facture"
    )
    date_facture = models.DateTimeField(
        null=True, blank=True,
        verbose_name="Date de facturation"
    )
    designation_facture = models.CharField(
        max_length=255, null=True, blank=True,
        verbose_name="Désignation (facture)",
        help_text="Description du colis à facturer — modifiable tant que la facture est en proforma, figée à la validation (facture définitive)"
    )

    class Meta:
        verbose_name = "Demande de coursier"
        verbose_name_plural = "Demandes de coursiers"
        ordering = ['-date_demande']
        
        
    
    
    def get_client_display(self):
        """Retourne le nom du client (connecté ou invité)."""
        if self.client:
            return str(self.client)
        if self.client_invite:
            return str(self.client_invite)
        return "Inconnu"

    def get_details(self):
        """Retourne les détails de la demande sous forme de dictionnaire."""
        details = {
            'Référence': self.ref,
            'Client': self.get_client_display(),
            'Adresse départ': self.adresse_depart,
            'Adresse destination': self.adresse_destination,
            'Latitude départ': self.latitude_depart,
            'Longitude départ': self.longitude_depart,
            'Latitude destination': self.latitude_destination,
            'Longitude destination': self.longitude_destination,
            'Contact destinataire': self.Contact_destinateur,
            'Description colis': self.description_colis,
            'Unité poids': self.unite_poids,
            'Poids colis': self.poids_colis,
            'Valeur colis': self.valeur_colis,
            'Date demande': self.date_demande.strftime('%Y-%m-%d %H:%M:%S'),
            'Date récupération': self.date_recuperation.strftime('%Y-%m-%d %H:%M:%S'),
            'Type de course': dict(self.TYPE_COURSE_CHOICES).get(self.type_course),
            'Statut': dict(self.STATUT_CHOICES).get(self.statut),
            'Coursier': str(self.coursier) if self.coursier else 'Non attribué',
            'Instructions supplémentaires': self.instructions or 'Aucune instruction',
            'Photos colis': [self.photo_colis1.url if self.photo_colis1 else 'Aucune', 
                            self.photo_colis2.url if self.photo_colis2 else 'Aucune'],
        }
        return details
    
    
    def get_roadmap(self):
        """Retourne la roadmap de la demande en fonction de son statut."""
        return self.get_roadmap_html()

    def get_roadmap_html(self):
        """Retourne la roadmap visuelle de la demande."""
        etapes = [
            ('EN_ATTENTE', 'En attente de validation', 'Votre demande est en attente de validation.'),
            ('VALIDATION_CLIENT', 'Validation client', 'En attente de validation du prix par le gestionnaire.'),
            ('VALIDATION_LIVREUR', 'Validation livreur', 'En attente de validation par un livreur.'),
            ('LIVREUR_ROUTE', 'Livreur en route', 'Un livreur a été assigné et se dirige vers le point de collecte.'),
            ('RECEPTION_COLIS', 'Colis récupéré', 'Le livreur a récupéré votre colis.'),
            ('LIVRAISON_EN_ROUTE', 'En cours de livraison', 'Votre colis est en cours de livraison.'),
            ('TERMINEE', 'Livraison terminée', 'Votre colis a été livré avec succès.'),
            ('ANNULEE', 'Commande annulée', 'Cette commande a été annulée.')
        ]

        # Trouver l'index de l'étape actuelle
        current_index = next((i for i, (status, _, _) in enumerate(etapes) if status == self.statut), -1)
        
        html = '<div class="timeline">'
        
        for i, (status, title, description) in enumerate(etapes):
            # Déterminer la classe en fonction de l'état
            if i < current_index:
                status_class = 'completed'
                icon = '<i class="bi bi-check-circle-fill"></i>'
            elif i == current_index:
                status_class = 'current'
                icon = '<i class="bi bi-arrow-right-circle-fill"></i>'
            else:
                status_class = 'pending'
                icon = '<i class="bi bi-circle"></i>'
            
            # Ajouter la classe 'last' pour le dernier élément
            last_class = 'last' if i == len(etapes) - 1 else ''
            
            html += f'''
            <div class="timeline-step {status_class} {last_class}">
                <div class="timeline-icon">
                    {icon}
                </div>
                <div class="timeline-content">
                    <h4>{title}</h4>
                    <p>{description}</p>
                </div>
            </div>
            '''
        
        html += '</div>'
        
        return f'''
        <style>
            .timeline {{
                position: relative;
                padding: 20px 0;
            }}
            .timeline::before {{
                content: '';
                position: absolute;
                left: 20px;
                top: 0;
                bottom: 0;
                width: 2px;
                background: #e9ecef;
            }}
            .timeline-step {{
                position: relative;
                padding-left: 50px;
                margin-bottom: 30px;
            }}
            .timeline-step:last-child {{
                margin-bottom: 0;
            }}
            .timeline-icon {{
                position: absolute;
                left: 0;
                width: 40px;
                height: 40px;
                border-radius: 50%;
                display: flex;
                align-items: center;
                justify-content: center;
                background: white;
                border: 2px solid #e9ecef;
                color: #6c757d;
            }}
            .timeline-step.completed .timeline-icon {{
                background-color: #198754;
                border-color: #198754;
                color: white;
            }}
            .timeline-step.current .timeline-icon {{
                background-color: #0d6efd;
                border-color: #0d6efd;
                color: white;
                animation: pulse 2s infinite;
            }}
            .timeline-content {{
                padding: 15px;
                background: white;
                border-radius: 8px;
                box-shadow: 0 2px 8px rgba(0,0,0,0.1);
            }}
            .timeline-step.completed .timeline-content {{
                border-left: 3px solid #198754;
            }}
            .timeline-step.current .timeline-content {{
                border-left: 3px solid #0d6efd;
            }}
            .timeline-content h4 {{
                margin: 0 0 5px 0;
                color: #212529;
                font-size: 1rem;
            }}
            .timeline-content p {{
                margin: 0;
                color: #6c757d;
                font-size: 0.85rem;
            }}
            @keyframes pulse {{
                0% {{ transform: scale(1); }}
                50% {{ transform: scale(1.1); }}
                100% {{ transform: scale(1); }}
            }}
        </style>
        {html}
        '''


    def get_default_designation_facture(self):
        """Désignation générée par défaut, proposée au gestionnaire dans le popup
        de génération de facture (il peut la remplacer avant la 1ère génération)."""
        return (
            f"Prestation de livraison — {self.get_type_course_display()} — "
            f"{self.adresse_depart} → {self.adresse_destination}"
        )

    def __str__(self):
        return f"Demande #{self.ref} | Client: {self.get_client_display()} | Statut: {self.get_statut_display()}"

    
 

    def save(self, *args, **kwargs):
        if not self.ref:
            # Préfixe DCL pour une demande libre (invité, sans compte client), DC sinon
            prefix = 'DCL' if self.client_id is None else 'DC'
            self.ref = f'{prefix}-{uuid.uuid4().hex[:8].upper()}'
        super().save(*args, **kwargs)

    def update_status(self, new_status):
        if new_status in dict(self.STATUT_CHOICES):
            self.statut = new_status
            self.save()

    def calculate_distance(self):
       
        import requests
        from django.conf import settings
        
        # Vérifier que les coordonnées existent
        if not all([self.latitude_depart, self.longitude_depart, 
                   self.latitude_destination, self.longitude_destination]):
            return None
            
        # Récupérer le token Mapbox depuis les paramètres
        mapbox_token = getattr(settings, 'MAPBOX_ACCESS_TOKEN', '')
        if not mapbox_token:
            return None
            
        # Coordonnées au format lon,lat pour Mapbox
        origin = f"{self.longitude_depart},{self.latitude_depart}"
        destination = f"{self.longitude_destination},{self.latitude_destination}"
        
        # URL de l'API Mapbox Matrix
        url = (
            f"https://api.mapbox.com/directions-matrix/v1/mapbox/driving/"
            f"{origin};{destination}?access_token={mapbox_token}&annotations=distance"
        )
        
        try:
            response = requests.get(url, timeout=10)
            if response.status_code == 200:
                data = response.json()
                # La distance est en mètres, on convertit en kilomètres
                distance_km = data['distances'][0][1] / 1000
                self.distance = round(distance_km, 2)
                self.save(update_fields=['distance'])
                return self.distance
        except (requests.RequestException, KeyError, IndexError) as e:
            # En cas d'erreur, on ne fait rien et on retourne None
            pass

        return None


class FactureCounter(models.Model):
    """Compteur du dernier numéro émis pour un type de document et un mois donnés.

    Deux séquences indépendantes : PRO (proformas) et FACT (factures définitives).
    Les proformas ont leur propre séquence pour que la numérotation légale des
    factures définitives reste continue, sans trou, même si une proforma est
    abandonnée ou supprimée.
    Verrouillé (select_for_update) et incrémenté dans _assign_numero().
    """
    TYPE_PROFORMA = 'PRO'
    TYPE_FACTURE = 'FACT'
    TYPE_DOCUMENT_CHOICES = [
        (TYPE_PROFORMA, 'Proforma'),
        (TYPE_FACTURE, 'Facture définitive'),
    ]

    type_document = models.CharField(
        max_length=10, choices=TYPE_DOCUMENT_CHOICES, default=TYPE_FACTURE,
        verbose_name="Type de document"
    )
    annee = models.PositiveIntegerField(verbose_name="Année")
    mois = models.PositiveSmallIntegerField(verbose_name="Mois")
    dernier_numero = models.PositiveIntegerField(default=0, verbose_name="Dernier numéro émis")

    class Meta:
        unique_together = ('type_document', 'annee', 'mois')
        verbose_name = "Compteur de facture"
        verbose_name_plural = "Compteurs de facture"

    def __str__(self):
        return f"{self.type_document} {self.annee}-{self.mois:02d} → {self.dernier_numero}"


def _assign_numero(instance, type_document, champ_numero, champ_date, champ_date_source=None):
    """Assigne (une seule fois, atomiquement) un numéro séquentiel
    `{type_document}-AAAA-MM-NNNN` (séquence mensuelle) au champ `champ_numero`
    de `instance`, et la date d'émission à `champ_date`.

    Date d'émission : la valeur de `champ_date_source` si elle est renseignée
    (ex. la date de la proforma pour une facture définitive), sinon maintenant.
    L'année et le mois du numéro suivent cette date, pour que le numéro reste
    cohérent avec la date imprimée sur le document.

    Verrouille la ligne de l'instance et celle du compteur (select_for_update)
    pour rester sûr sous requêtes concurrentes. `instance` doit avoir un pk
    déjà enregistré en base.
    """
    if getattr(instance, champ_numero):
        return getattr(instance, champ_numero)

    model = type(instance)
    with transaction.atomic():
        obj = model.objects.select_for_update().get(pk=instance.pk)
        if getattr(obj, champ_numero):
            setattr(instance, champ_numero, getattr(obj, champ_numero))
            setattr(instance, champ_date, getattr(obj, champ_date))
            return getattr(instance, champ_numero)

        # Lue sur la ligne verrouillée (et non sur `instance`, potentiellement périmée)
        emission = (getattr(obj, champ_date_source) if champ_date_source else None) or timezone.now()
        periode = timezone.localtime(emission)
        counter, _ = FactureCounter.objects.select_for_update().get_or_create(
            type_document=type_document, annee=periode.year, mois=periode.month,
            defaults={'dernier_numero': 0},
        )
        counter.dernier_numero += 1
        counter.save(update_fields=['dernier_numero'])

        numero = f"{type_document}-{periode.year}-{periode.month:02d}-{counter.dernier_numero:04d}"
        setattr(obj, champ_numero, numero)
        setattr(obj, champ_date, emission)
        obj.save(update_fields=[champ_numero, champ_date])

        setattr(instance, champ_numero, numero)
        setattr(instance, champ_date, emission)

    return getattr(instance, champ_numero)


def date_de_facturation(jour):
    """Convertit une date de facturation saisie (datetime.date) en datetime
    « aware » : maintenant si c'est aujourd'hui, sinon minuit (heure locale)."""
    if jour == timezone.localdate():
        return timezone.now()
    return timezone.make_aware(datetime.datetime.combine(jour, datetime.time.min))


def assign_numero_proforma(instance):
    """Assigne (une seule fois) le numéro de proforma PRO-AAAA-MM-NNNN à `instance`.
    Séquence distincte de celle des factures définitives.

    Si `date_proforma` a déjà été renseignée (date de facturation saisie par le
    gestionnaire), elle est conservée ; sinon c'est la date du jour."""
    return _assign_numero(
        instance, FactureCounter.TYPE_PROFORMA, 'numero_proforma', 'date_proforma',
        champ_date_source='date_proforma',
    )


def assign_numero_facture(instance):
    """Valide la facture : assigne (une seule fois, atomiquement) un numéro de
    facture définitif et séquentiel (format FACT-AAAA-MM-NNNN, séquence mensuelle)
    à `instance`.

    La facture définitive conserve la date de sa proforma (date_facture =
    date_proforma) : la validation ne change pas la date du document. Le mois du
    numéro FACT suit donc lui aussi la date de la proforma.

    Partagé par tous les types de documents facturables (DCL, LivraisonManuelle,
    ...) via le même FactureCounter, pour garantir une numérotation légale
    continue sans collision ni chevauchement entre les différentes sources.
    """
    return _assign_numero(
        instance, FactureCounter.TYPE_FACTURE, 'numero_facture', 'date_facture',
        champ_date_source='date_proforma',
    )


class Notification(models.Model):
    TYPE_CHOICES = [
        ('info', 'Information'),
        ('success', 'Succès'),
        ('warning', 'Avertissement'),
        ('danger', 'Alerte'),
    ]

    ICON_MAP = {
        'info': 'bx-info-circle',
        'success': 'bx-check-circle',
        'warning': 'bx-error',
        'danger': 'bx-x-circle',
    }

    destinataire = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notifications',
        verbose_name="Destinataire",
    )
    demande = models.ForeignKey(
        'DCL',
        on_delete=models.CASCADE,
        related_name='notifications',
        null=True, blank=True,
        verbose_name="Demande",
    )
    titre = models.CharField(max_length=200, verbose_name="Titre")
    message = models.TextField(verbose_name="Message")
    type_notif = models.CharField(
        max_length=20, choices=TYPE_CHOICES, default='info',
        verbose_name="Type",
    )
    lien = models.CharField(max_length=500, blank=True, null=True, verbose_name="Lien")
    lu = models.BooleanField(default=False, verbose_name="Lu")
    date_creation = models.DateTimeField(auto_now_add=True, verbose_name="Date de création")

    class Meta:
        ordering = ['-date_creation']
        verbose_name = "Notification"
        verbose_name_plural = "Notifications"

    def __str__(self):
        return f"[{self.type_notif}] {self.titre} → {self.destinataire.username}"

    @property
    def icon(self):
        return self.ICON_MAP.get(self.type_notif, 'bx-bell')