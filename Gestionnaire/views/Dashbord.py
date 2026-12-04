"""Tableau de bord du gestionnaire — poste de pilotage orienté action.

Organisation :
- KPI avec tendance (aujourd'hui vs hier, mois en cours vs même période du mois
  précédent) et mini-courbe 14 jours ;
- file « À traiter » : prix à définir, livreurs à assigner, factures à créer,
  proformas à valider ;
- pipeline des courses en cours + état des livreurs ;
- activité 30 jours (demandes + chiffre d'affaires) ;
- dernières demandes.

Le template se rafraîchit seul (fetch de la page + remplacement des blocs
`data-live`), sans recharger la page.
"""
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db.models import Avg, Count, DurationField, ExpressionWrapper, F, Q, Sum
from django.db.models.functions import Coalesce, TruncDate
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from Client.decorators import role_required
from Demande.models import DCL
from Gestionnaire.models import LivraisonManuelle
from Livreur.models import Livreur

EN_COURS_STATUTS = ['VALIDATION_CLIENT', 'VALIDATION_LIVREUR', 'LIVREUR_ROUTE', 'RECEPTION_COLIS', 'LIVRAISON_EN_ROUTE']

PIPELINE = [
    ('EN_ATTENTE', 'Prix à définir', '#f59e0b'),
    ('VALIDATION_CLIENT', 'Prix envoyé au client', '#3b82f6'),
    ('VALIDATION_LIVREUR', 'Attente livreur', '#8b5cf6'),
    ('LIVREUR_ROUTE', 'Livreur en route', '#06b6d4'),
    ('RECEPTION_COLIS', 'Colis récupéré', '#0ea5e9'),
    ('LIVRAISON_EN_ROUTE', 'En livraison', '#FF6B00'),
]

QUEUE_LIMIT = 6


# ═════════════════════════════════════════════════════════════════════════════
# Helpers
# ═════════════════════════════════════════════════════════════════════════════

def _age(dt, now):
    """Ancienneté compacte : « 12 min », « 3 h », « 2 j »."""
    if not dt:
        return ''
    seconds = max(int((now - dt).total_seconds()), 0)
    if seconds < 3600:
        return f"{max(seconds // 60, 1)} min"
    if seconds < 86400:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} j"


def _delta(cur, prev):
    """Évolution en % entre deux valeurs (None si non calculable)."""
    cur, prev = float(cur or 0), float(prev or 0)
    if prev == 0:
        return None
    pct = (cur - prev) / prev * 100
    return {'pct': abs(round(pct)), 'up': pct >= 0}


def _sparkline(values, w=120, h=34, pad=3):
    """Points SVG (ligne + aire) d'une mini-courbe — vide si aucune activité."""
    if not values or not any(values):
        return {'line': '', 'area': ''}
    top = max(values)
    step = (w - 2 * pad) / max(len(values) - 1, 1)
    pts = [
        (pad + i * step, h - pad - (float(v) / float(top)) * (h - 2 * pad))
        for i, v in enumerate(values)
    ]
    line = ' '.join(f"{x:.1f},{y:.1f}" for x, y in pts)
    area = f"{pts[0][0]:.1f},{h} {line} {pts[-1][0]:.1f},{h}"
    return {'line': line, 'area': area}


def _series(rows, days, key='jour', value='v'):
    """Aligne des lignes groupées par jour sur une liste continue de jours."""
    by_day = {r[key]: r[value] or 0 for r in rows}
    return [by_day.get(d, 0) for d in days]


def _client_label(d):
    if d.client_id:
        return d.client.get_full_name() or d.client.username
    if d.client_invite_id:
        return d.client_invite.get_full_name()
    return 'Client inconnu'


def _queue_item(d, now, cta, hot_after, since=None):
    since = since or d.date_demande
    return {
        'ref': d.ref,
        'client': _client_label(d),
        'trajet': f"{d.adresse_depart} → {d.adresse_destination}",
        'montant': d.cout_livraison,
        'age': _age(since, now),
        'hot': since and (now - since) > hot_after,
        'express': d.type_course == 'EXPRESSE',
        'url': reverse('Gestionnaire:detail_demande', kwargs={'pk': d.pk}),
        'cta': cta,
        'since': since,
    }


# ═════════════════════════════════════════════════════════════════════════════
# Vue
# ═════════════════════════════════════════════════════════════════════════════

@login_required
@role_required("gestionnaire")
def DashbordGestionnaire(request):
    now = timezone.now()
    local_now = timezone.localtime(now)
    today = local_now.date()
    start_today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_yesterday = start_today - timedelta(days=1)
    first_of_month = start_today.replace(day=1)
    first_of_prev_month = (first_of_month - timedelta(days=1)).replace(day=1)
    # Même avancée dans le mois précédent, pour une comparaison à périmètre égal
    prev_month_cutoff = min(first_of_prev_month + (now - first_of_month), first_of_month)
    thirty_days_ago = start_today - timedelta(days=29)

    # Date de référence d'une livraison réalisée (date effective, sinon date de demande)
    dcl = DCL.objects.annotate(date_ref=Coalesce('date_livraison', 'date_demande'))
    livree = Q(statut='TERMINEE')

    # ── KPI demandes — une seule requête ─────────────────────────────────────
    kpi = dcl.aggregate(
        total=Count('id'),
        today=Count('id', filter=Q(date_demande__gte=start_today)),
        yesterday=Count('id', filter=Q(date_demande__gte=start_yesterday, date_demande__lt=start_today)),
        en_cours=Count('id', filter=Q(statut__in=EN_COURS_STATUTS)),
        a_assigner=Count('id', filter=Q(statut='VALIDATION_LIVREUR', coursier__isnull=True)),
        livrees_mois=Count('id', filter=livree & Q(date_ref__gte=first_of_month)),
        livrees_mois_prec=Count('id', filter=livree & Q(date_ref__gte=first_of_prev_month, date_ref__lt=prev_month_cutoff)),
        ca_mois=Sum('cout_livraison', filter=livree & Q(date_ref__gte=first_of_month)),
        ca_mois_prec=Sum('cout_livraison', filter=livree & Q(date_ref__gte=first_of_prev_month, date_ref__lt=prev_month_cutoff)),
        livrees_30=Count('id', filter=livree & Q(date_demande__gte=thirty_days_ago)),
        annulees_30=Count('id', filter=Q(statut='ANNULEE', date_demande__gte=thirty_days_ago)),
        delai_moyen=Avg(
            ExpressionWrapper(F('date_livraison') - F('date_demande'), output_field=DurationField()),
            filter=livree & Q(date_livraison__isnull=False, date_demande__gte=thirty_days_ago),
        ),
        a_facturer=Count('id', filter=livree & Q(
            cout_livraison__isnull=False, numero_proforma__isnull=True, numero_facture__isnull=True)),
        proformas=Count('id', filter=Q(numero_proforma__isnull=False, numero_facture__isnull=True)),
        factures_mois=Count('id', filter=Q(date_facture__gte=first_of_month)),
        demandes_mois=Count('id', filter=Q(date_demande__gte=first_of_month)),
        express_mois=Count('id', filter=Q(date_demande__gte=first_of_month, type_course='EXPRESSE')),
        invites_mois=Count('id', filter=Q(date_demande__gte=first_of_month, client__isnull=True)),
        **{f"st_{code}": Count('id', filter=Q(statut=code)) for code, _, _ in PIPELINE},
    )

    lm = LivraisonManuelle.objects.aggregate(
        livraisons_mois=Count('id', filter=Q(date_livraison__gte=first_of_month.date())),
        ca_mois=Sum('montant', filter=Q(date_livraison__gte=first_of_month.date())),
        ca_mois_prec=Sum('montant', filter=Q(
            date_livraison__gte=first_of_prev_month.date(), date_livraison__lt=prev_month_cutoff.date())),
        proformas=Count('id', filter=Q(numero_facture__isnull=True)),
        factures_mois=Count('id', filter=Q(date_facture__gte=first_of_month)),
    )

    ca_mois = (kpi['ca_mois'] or 0) + (lm['ca_mois'] or 0)
    ca_mois_prec = (kpi['ca_mois_prec'] or 0) + (lm['ca_mois_prec'] or 0)
    terminees_30 = kpi['livrees_30'] + kpi['annulees_30']
    taux_reussite = round(kpi['livrees_30'] / terminees_30 * 100) if terminees_30 else None
    delai = kpi['delai_moyen']
    if delai is not None:
        heures = delai.total_seconds() / 3600
        delai_label = f"{heures:.1f} h" if heures < 48 else f"{heures / 24:.1f} j"
    else:
        delai_label = None

    # ── Séries 30 jours (demandes, CA) — 3 requêtes groupées ────────────────
    days = [thirty_days_ago.date() + timedelta(days=i) for i in range(30)]
    demandes_par_jour = _series(
        dcl.filter(date_demande__gte=thirty_days_ago)
        .annotate(jour=TruncDate('date_demande')).values('jour').annotate(v=Count('id')),
        days,
    )
    ca_dcl_par_jour = _series(
        dcl.filter(livree, date_ref__gte=thirty_days_ago)
        .annotate(jour=TruncDate('date_ref')).values('jour').annotate(v=Sum('cout_livraison')),
        days,
    )
    ca_lm_par_jour = _series(
        LivraisonManuelle.objects.filter(date_livraison__gte=thirty_days_ago.date())
        .values(jour=F('date_livraison')).annotate(v=Sum('montant')),
        days,
    )
    ca_par_jour = [float(a) + float(b) for a, b in zip(ca_dcl_par_jour, ca_lm_par_jour)]

    kpis = [
        {
            'label': "Demandes aujourd'hui", 'icon': 'bi-inbox-fill', 'color': '#000080',
            'value': kpi['today'], 'unit': '',
            'delta': _delta(kpi['today'], kpi['yesterday']), 'delta_label': f"Hier : {kpi['yesterday']}",
            'spark': _sparkline(demandes_par_jour[-14:]),
        },
        {
            'label': 'Courses en cours', 'icon': 'bi-truck', 'color': '#FF6B00',
            'value': kpi['en_cours'], 'unit': '',
            'delta': None,
            'delta_label': f"{kpi['a_assigner']} sans livreur" if kpi['a_assigner'] else 'Toutes assignées',
            'alert': bool(kpi['a_assigner']),
            'spark': None,
        },
        {
            'label': "Chiffre d'affaires du mois", 'icon': 'bi-cash-stack', 'color': '#10b981',
            'value': ca_mois, 'unit': 'FCFA', 'money': True,
            'delta': _delta(ca_mois, ca_mois_prec), 'delta_label': 'vs même période M-1',
            'spark': _sparkline(ca_par_jour[-14:]),
        },
        {
            'label': 'Livraisons réussies (30 j)', 'icon': 'bi-patch-check-fill', 'color': '#8b5cf6',
            'value': taux_reussite, 'unit': '%',
            'delta': None,
            'delta_label': f"Délai moyen {delai_label}" if delai_label else f"{kpi['livrees_30']} livrée(s)",
            'spark': None,
        },
    ]

    # ── File « À traiter » ───────────────────────────────────────────────────
    base_qs = DCL.objects.select_related('client', 'client_invite')
    prix = [
        _queue_item(d, now, 'Définir le prix', timedelta(hours=2))
        for d in base_qs.filter(statut='EN_ATTENTE').order_by('date_demande')[:QUEUE_LIMIT]
    ]
    assign = [
        _queue_item(d, now, 'Assigner', timedelta(hours=1))
        for d in base_qs.filter(statut='VALIDATION_LIVREUR', coursier__isnull=True).order_by('date_demande')[:QUEUE_LIMIT]
    ]
    facturer = [
        _queue_item(d, now, 'Créer la facture', timedelta(days=3))
        for d in base_qs.filter(
            statut='TERMINEE', cout_livraison__isnull=False,
            numero_proforma__isnull=True, numero_facture__isnull=True,
        ).order_by('date_demande')[:QUEUE_LIMIT]
    ]
    proformas = [
        dict(_queue_item(d, now, 'Valider', timedelta(days=3), since=d.date_proforma), ref=d.numero_proforma)
        for d in base_qs.filter(numero_proforma__isnull=False, numero_facture__isnull=True)
        .order_by('date_proforma')[:QUEUE_LIMIT]
    ]
    registre_url = reverse('Gestionnaire:livraisons_manuelles_liste') + '?facture=non'
    for lv in LivraisonManuelle.objects.filter(numero_facture__isnull=True).order_by('date_creation')[:QUEUE_LIMIT]:
        since = lv.date_proforma or lv.date_creation
        proformas.append({
            'ref': lv.numero_proforma or 'Registre',
            'client': lv.client_nom,
            'trajet': f"{lv.lieu_depart} → {lv.lieu_arrivee}",
            'montant': lv.montant,
            'age': _age(since, now),
            'hot': (now - since) > timedelta(days=3),
            'express': False,
            'url': registre_url,
            'cta': 'Valider',
            'since': since,
        })
    proformas = sorted(proformas, key=lambda it: it['since'])[:QUEUE_LIMIT]

    queue = [
        {'key': 'prix', 'label': 'Prix à définir', 'icon': 'bi-currency-exchange',
         'count': kpi['st_EN_ATTENTE'], 'items': prix,
         'more_url': reverse('Gestionnaire:liste_demandes_gestionnaire') + '?statut=EN_ATTENTE'},
        {'key': 'assign', 'label': 'Livreur à assigner', 'icon': 'bi-person-plus-fill',
         'count': kpi['a_assigner'], 'items': assign,
         'more_url': reverse('Gestionnaire:liste_demandes_gestionnaire') + '?statut=VALIDATION_LIVREUR'},
        {'key': 'facturer', 'label': 'À facturer', 'icon': 'bi-receipt',
         'count': kpi['a_facturer'], 'items': facturer,
         'more_url': reverse('Gestionnaire:liste_demandes_gestionnaire') + '?statut=TERMINEE'},
        {'key': 'proformas', 'label': 'Proformas à valider', 'icon': 'bi-file-earmark-check',
         'count': kpi['proformas'] + lm['proformas'], 'items': proformas,
         'more_url': registre_url},
    ]
    queue_total = sum(q['count'] for q in queue)
    queue_active = next((q['key'] for q in queue if q['count']), 'prix')

    # ── Pipeline des courses ─────────────────────────────────────────────────
    pipeline_max = max([kpi[f"st_{code}"] for code, _, _ in PIPELINE] + [1])
    liste_url = reverse('Gestionnaire:liste_demandes_gestionnaire')
    pipeline = [
        {
            'label': label, 'color': color, 'count': kpi[f"st_{code}"],
            'pct': round(kpi[f"st_{code}"] / pipeline_max * 100),
            'url': f"{liste_url}?statut={code}",
        }
        for code, label, color in PIPELINE
    ]

    # ── Livreurs ─────────────────────────────────────────────────────────────
    livreurs_qs = list(Livreur.objects.select_related('user').order_by('is_available', 'user__first_name'))
    livreurs_libres = sum(1 for lv in livreurs_qs if lv.is_available == 'LIBRE')
    livreurs = [
        {
            'nom': lv.user.get_full_name() or lv.user.username,
            'initiale': (lv.user.first_name or lv.user.username or '?')[:1].upper(),
            'libre': lv.is_available == 'LIBRE',
            'en_ligne': getattr(lv.user, 'is_online', False),
            'vu': _age(lv.date_mise_a_jour_coordonnees, now) if lv.date_mise_a_jour_coordonnees else '',
        }
        for lv in livreurs_qs[:6]
    ]

    # ── Dernières demandes ───────────────────────────────────────────────────
    dernieres_demandes = (
        DCL.objects.select_related('client', 'client_invite', 'coursier').order_by('-date_demande')[:8]
    )

    livraisons_mois = kpi['livrees_mois'] + lm['livraisons_mois']
    demandes_mois = kpi['demandes_mois']
    mois = {
        'livraisons': livraisons_mois,
        'livraisons_delta': _delta(kpi['livrees_mois'], kpi['livrees_mois_prec']),
        'panier_moyen': (ca_mois / livraisons_mois) if livraisons_mois else None,
        'factures': kpi['factures_mois'] + lm['factures_mois'],
        'part_express': round(kpi['express_mois'] / demandes_mois * 100) if demandes_mois else None,
        'part_invites': round(kpi['invites_mois'] / demandes_mois * 100) if demandes_mois else None,
        'demandes': demandes_mois,
        'annulees_30': kpi['annulees_30'],
    }

    context = {
        'now': local_now,
        'mois': mois,
        'kpis': kpis,
        'queue': queue,
        'queue_total': queue_total,
        'queue_active': queue_active,
        'pipeline': pipeline,
        'en_cours': kpi['en_cours'],
        'livreurs': livreurs,
        'livreurs_total': len(livreurs_qs),
        'livreurs_libres': livreurs_libres,
        'livreurs_occupes': len(livreurs_qs) - livreurs_libres,
        'livreurs_libres_pct': round(livreurs_libres / len(livreurs_qs) * 100) if livreurs_qs else 0,
        'total_demandes': kpi['total'],
        'dernieres_demandes': dernieres_demandes,
        'chart': {
            'labels': [d.strftime('%d/%m') for d in days],
            'demandes': demandes_par_jour,
            'ca': ca_par_jour,
        },
    }
    return render(request, 'pages/dashbord_gestionnaire.html', context)
