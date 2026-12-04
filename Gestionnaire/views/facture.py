"""Facturation : proforma (modifiable) → facture définitive (figée).

Cycle de vie (commun aux DCL et aux livraisons manuelles, voir
Demande.models.FacturableMixin) :

1. Création de la facture → **proforma** numérotée PRO-AAAA-MM-NNNN. Document
   provisoire : désignation et montant restent modifiables.
2. Validation → **facture définitive** numérotée FACT-AAAA-MM-NNNN (séquence
   légale continue, partagée par tous les documents facturables). Plus aucune
   modification possible.

Les vues PDF (GET) n'attribuent jamais de numéro de facture définitive : seule
la validation explicite (POST) le fait.
"""
import io
from datetime import date
from decimal import Decimal, InvalidOperation
from xml.sax.saxutils import escape

from django.shortcuts import get_object_or_404, redirect
from django.http import HttpResponse, Http404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import transaction
from django.views.decorators.http import require_POST
from django.utils import timezone
from Demande.models import DCL, date_de_facturation
from Gestionnaire.models import LivraisonManuelle
from Client.decorators import role_required
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.lib.enums import TA_RIGHT

# Informations légales de l'émetteur — voir templates/layouts/base_site.html pour les coordonnées publiques
EMETTEUR = {
    'nom': 'Mon Livreur Pro',
    'adresse': "Cité AGD, Modeste, Grand-Bassam, Côte d'Ivoire",
    'telephone': '+225 01 50 20 05 09',
    'email': 'infos@mon-livreur-pro.com',
    'rccm': 'CI-ABJ-03-2023-B12-06135',
    'cc': '2304865G',
}

DESIGNATION_MAX_LENGTH = 255

PRIMARY = colors.HexColor('#000080')
LIGHT_GREY = colors.HexColor('#F8FAFC')
MID_GREY = colors.HexColor('#64748B')
DARK = colors.HexColor('#1E293B')
SUCCESS = colors.HexColor('#16A34A')
BORDER = colors.HexColor('#E2E8F0')
PROFORMA_BG = colors.HexColor('#FFF7ED')
PROFORMA_BORDER = colors.HexColor('#FDBA74')
PROFORMA_TEXT = colors.HexColor('#9A3412')


# ═════════════════════════════════════════════════════════════════════════════
# Génération PDF
# ═════════════════════════════════════════════════════════════════════════════

def _fmt_date(dt):
    return timezone.localtime(dt).strftime('%d/%m/%Y') if dt else '–'


def _draw_page_decor(canvas_obj, doc_obj, numero, proforma):
    """Pied de page légal ancré en bas de chaque page (indépendant de la longueur
    du contenu) + filigrane « PROFORMA » pour les documents provisoires."""
    canvas_obj.saveState()
    page_width, page_height = doc_obj.pagesize

    if proforma:
        canvas_obj.saveState()
        canvas_obj.setFillColor(PRIMARY)
        canvas_obj.setFillAlpha(0.06)
        canvas_obj.setFont('Helvetica-Bold', 96)
        canvas_obj.translate(page_width / 2, page_height / 2)
        canvas_obj.rotate(40)
        canvas_obj.drawCentredString(0, 0, 'PROFORMA')
        canvas_obj.restoreState()

    y_line = 16 * mm
    canvas_obj.setStrokeColor(BORDER)
    canvas_obj.setLineWidth(0.5)
    canvas_obj.line(20 * mm, y_line, page_width - 20 * mm, y_line)

    canvas_obj.setFillColor(MID_GREY)
    canvas_obj.setFont('Helvetica', 8)
    canvas_obj.drawCentredString(
        page_width / 2, y_line - 5 * mm,
        f"{EMETTEUR['nom']} · RCCM {EMETTEUR['rccm']} · CC {EMETTEUR['cc']} · TVA non applicable",
    )
    generated_at = timezone.localtime().strftime('%d/%m/%Y à %H:%M')
    if proforma:
        mention = f"Facture proforma n° {numero} — document provisoire, sans valeur comptable — générée le {generated_at}"
    else:
        mention = f"Facture définitive n° {numero} — générée le {generated_at}"
    canvas_obj.drawCentredString(page_width / 2, y_line - 9 * mm, mention)
    canvas_obj.restoreState()


def _build_document_pdf(*, numero, proforma, references, client_rows, depart, arrivee, designation, montant):
    """Construit le PDF d'une facture (proforma ou définitive).

    - `references` : liste de (libellé, valeur) affichée sous l'en-tête
      (numéro, date, référence course…).
    - `client_rows` : liste de (libellé, valeur) pour le bloc « Facturé à ».
    """
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=20 * mm,
        leftMargin=20 * mm,
        topMargin=20 * mm,
        bottomMargin=20 * mm,
    )

    style_label = ParagraphStyle('label', fontSize=8, fontName='Helvetica', textColor=MID_GREY)
    style_value = ParagraphStyle('value', fontSize=10, fontName='Helvetica-Bold', textColor=DARK)
    style_small = ParagraphStyle('small', fontSize=8, fontName='Helvetica', textColor=MID_GREY)
    style_section = ParagraphStyle('section', fontSize=11, fontName='Helvetica-Bold', textColor=PRIMARY, spaceBefore=8, spaceAfter=4)

    story = []

    # ─── Header ──────────────────────────────────────────────────────────────
    titre = 'FACTURE PROFORMA' if proforma else 'FACTURE'
    header_data = [[
        Paragraph(
            f"<b>{EMETTEUR['nom']}</b><br/><font size=8>{EMETTEUR['adresse']}</font>"
            f"<br/><font size=8>Tél: {EMETTEUR['telephone']} · {EMETTEUR['email']}</font>",
            ParagraphStyle('logo', fontSize=15, fontName='Helvetica-Bold', textColor=colors.white, leading=13),
        ),
        Paragraph(
            f"{titre}<br/><font size=11>{numero}</font>",
            ParagraphStyle('rh', fontSize=16, leading=20, fontName='Helvetica-Bold', textColor=colors.white, alignment=TA_RIGHT),
        ),
    ]]
    header_table = Table(header_data, colWidths=['62%', '38%'])
    header_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), PRIMARY),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 14),
        ('RIGHTPADDING', (0, 0), (-1, -1), 14),
        ('TOPPADDING', (0, 0), (-1, -1), 14),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 14),
    ]))
    story.append(header_table)
    story.append(Spacer(1, 3 * mm))

    # ─── Mentions légales de l'émetteur ─────────────────────────────────────
    story.append(Paragraph(
        f"RCCM : {EMETTEUR['rccm']} · Compte Contribuable (CC) : {EMETTEUR['cc']}",
        style_small,
    ))
    story.append(Spacer(1, 5 * mm))

    # ─── Avertissement proforma ─────────────────────────────────────────────
    if proforma:
        notice = Table([[Paragraph(
            "<b>Facture proforma — document provisoire.</b> Les informations ci-dessous peuvent "
            "encore être modifiées. Seule la facture définitive, émise après validation, "
            "a valeur comptable.",
            ParagraphStyle('notice', fontSize=8.5, leading=11, fontName='Helvetica', textColor=PROFORMA_TEXT),
        )]], colWidths=['100%'])
        notice.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), PROFORMA_BG),
            ('BOX', (0, 0), (-1, -1), 0.75, PROFORMA_BORDER),
            ('TOPPADDING', (0, 0), (-1, -1), 7),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
            ('LEFTPADDING', (0, 0), (-1, -1), 10),
            ('RIGHTPADDING', (0, 0), (-1, -1), 10),
        ]))
        story.append(notice)
        story.append(Spacer(1, 5 * mm))

    # ─── Numéro / Date / Références ─────────────────────────────────────────
    col_width = f"{100 / len(references):.2f}%"
    info_data = [
        [Paragraph(label, style_label) for label, _ in references],
        [Paragraph(escape(str(value)), style_value) for _, value in references],
    ]
    info_table = Table(info_data, colWidths=[col_width] * len(references))
    info_style = [
        ('BACKGROUND', (0, 0), (-1, -1), LIGHT_GREY),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
        ('RIGHTPADDING', (0, 0), (-1, -1), 10),
        ('BOX', (0, 0), (-1, -1), 0.5, BORDER),
    ]
    for i in range(len(references) - 1):
        info_style.append(('LINEAFTER', (i, 0), (i, -1), 0.5, BORDER))
    info_table.setStyle(TableStyle(info_style))
    story.append(info_table)
    story.append(Spacer(1, 5 * mm))

    # ─── Facturé à ───────────────────────────────────────────────────────────
    story.append(Paragraph('Facturé à', style_section))
    client_data = [
        [Paragraph(label, style_label), Paragraph(escape(value) if value else '–', style_value)]
        for label, value in client_rows
    ]
    client_table = Table(client_data, colWidths=['30%', '70%'])
    client_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), LIGHT_GREY),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
        ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ('LINEBELOW', (0, 0), (-1, -2), 0.5, BORDER),
        ('BOX', (0, 0), (-1, -1), 0.5, BORDER),
    ]))
    story.append(client_table)
    story.append(Spacer(1, 6 * mm))

    # ─── Itinéraire ──────────────────────────────────────────────────────────
    story.append(Paragraph('Itinéraire', style_section))
    itineraire_data = [
        [Paragraph('Départ', style_label), Paragraph('Destination', style_label)],
        [Paragraph(escape(depart), style_value), Paragraph(escape(arrivee), style_value)],
    ]
    itineraire_table = Table(itineraire_data, colWidths=['50%', '50%'])
    itineraire_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), LIGHT_GREY),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
        ('RIGHTPADDING', (0, 0), (-1, -1), 10),
        ('BOX', (0, 0), (-1, -1), 0.5, BORDER),
        ('LINEAFTER', (0, 0), (0, -1), 0.5, BORDER),
    ]))
    story.append(itineraire_table)
    story.append(Spacer(1, 6 * mm))

    # ─── Prestation ──────────────────────────────────────────────────────────
    story.append(Paragraph('Détail de la prestation', style_section))
    montant = montant or 0

    presta_header = ['Désignation', 'Qté', 'Prix unitaire', 'Montant']
    presta_row = [Paragraph(escape(designation), style_small), '1', f"{montant} FCFA", f"{montant} FCFA"]
    presta_table = Table(
        [presta_header, presta_row],
        colWidths=['52%', '10%', '19%', '19%'],
    )
    presta_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), PRIMARY),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 9),
        ('FONTNAME', (0, 1), (-1, 1), 'Helvetica'),
        ('FONTSIZE', (0, 1), (-1, 1), 9),
        ('ALIGN', (1, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 7),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
        ('LEFTPADDING', (0, 0), (-1, -1), 8),
        ('BOX', (0, 0), (-1, -1), 0.5, BORDER),
        ('LINEBELOW', (0, 0), (-1, 0), 0.5, BORDER),
    ]))
    story.append(presta_table)
    story.append(Spacer(1, 5 * mm))

    # ─── Total ───────────────────────────────────────────────────────────────
    total_data = [
        [Paragraph('Total HT', style_label), Paragraph(f"{montant} FCFA", style_value)],
        [Paragraph('TVA', style_label), Paragraph('Non applicable', style_value)],
        [
            Paragraph('Total TTC', ParagraphStyle('ttcl', fontSize=11, fontName='Helvetica-Bold', textColor=PRIMARY)),
            Paragraph(f"{montant} FCFA", ParagraphStyle('ttcv', fontSize=13, fontName='Helvetica-Bold', textColor=SUCCESS, alignment=TA_RIGHT)),
        ],
    ]
    total_table = Table(total_data, colWidths=['70%', '30%'])
    total_table.setStyle(TableStyle([
        ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
        ('RIGHTPADDING', (0, 0), (-1, -1), 10),
        ('LINEABOVE', (0, 2), (-1, 2), 0.75, PRIMARY),
        ('BOX', (0, 0), (-1, -1), 0.5, BORDER),
    ]))
    story.append(total_table)
    story.append(Spacer(1, 10 * mm))

    # ─── Signature ───────────────────────────────────────────────────────────
    story.append(Paragraph('Signature et cachet', style_section))
    signature_box = Table([['']], colWidths=['100%'], rowHeights=[22 * mm])
    signature_box.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.75, colors.HexColor('#CBD5E1')),
        ('BACKGROUND', (0, 0), (-1, -1), LIGHT_GREY),
    ]))
    story.append(signature_box)

    doc.build(
        story,
        onFirstPage=lambda c, d: _draw_page_decor(c, d, numero, proforma),
        onLaterPages=lambda c, d: _draw_page_decor(c, d, numero, proforma),
    )
    buffer.seek(0)
    return buffer


def _numero_et_date(obj):
    """(proforma?, numéro, date d'émission, libellés) du document courant de `obj`."""
    if obj.numero_facture:
        return False, obj.numero_facture, obj.date_facture, ('N° de facture', 'Date de facturation')
    return True, obj.numero_proforma, obj.date_proforma, ('N° de proforma', 'Date de la proforma')


def _build_facture_pdf(demande):
    """Facture (proforma ou définitive selon l'état) d'une demande DCL."""
    proforma, numero, date_emission, (label_numero, label_date) = _numero_et_date(demande)

    if demande.client:
        client_name = f"{demande.client.first_name} {demande.client.last_name}".strip() or demande.client.username
        client_phone = demande.client.Contact
        client_email = demande.client.email
    elif demande.client_invite:
        client_name = f"{demande.client_invite.prenom} {demande.client_invite.nom}"
        client_phone = demande.client_invite.telephone
        client_email = demande.client_invite.email
    else:
        client_name, client_phone, client_email = 'Inconnu', None, None

    return _build_document_pdf(
        numero=numero,
        proforma=proforma,
        references=[
            (label_numero, numero),
            (label_date, _fmt_date(date_emission)),
            ('Référence course', demande.ref),
        ],
        client_rows=[('Nom', client_name), ('Téléphone', client_phone), ('Email', client_email)],
        depart=demande.adresse_depart,
        arrivee=demande.adresse_destination,
        designation=demande.designation_facture or demande.get_default_designation_facture(),
        montant=demande.cout_livraison,
    )


def _build_facture_livraison_manuelle_pdf(livraison):
    """Facture (proforma ou définitive selon l'état) d'une ligne du registre des
    livraisons manuelles (clients récurrents/B2B hors workflow DCL)."""
    proforma, numero, date_emission, (label_numero, label_date) = _numero_et_date(livraison)

    return _build_document_pdf(
        numero=numero,
        proforma=proforma,
        references=[
            (label_numero, numero),
            (label_date, _fmt_date(date_emission)),
        ],
        client_rows=[('Nom', livraison.client_nom), ('Téléphone', livraison.client_telephone)],
        depart=livraison.lieu_depart,
        arrivee=livraison.lieu_arrivee,
        designation=livraison.get_designation_facture(),
        montant=livraison.montant,
    )


def _pdf_response(buffer, numero):
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{numero}.pdf"'
    return response


def _clean_designation(request):
    """Retourne (désignation, message d'erreur)."""
    designation = request.POST.get('designation', '').strip()
    if not designation:
        return None, "Veuillez préciser la désignation du colis."
    if len(designation) > DESIGNATION_MAX_LENGTH:
        return None, f"La désignation ne doit pas dépasser {DESIGNATION_MAX_LENGTH} caractères."
    return designation, None


def _clean_date_facturation(request):
    """Retourne (datetime aware, message d'erreur) pour la date de facturation
    saisie (format AAAA-MM-JJ). Absente → aujourd'hui."""
    raw = (request.POST.get('date_facturation') or '').strip()
    if not raw:
        return timezone.now(), None
    try:
        jour = date.fromisoformat(raw)
    except ValueError:
        return None, "La date de facturation n'est pas valide."
    if jour > timezone.localdate():
        return None, "La date de facturation ne peut pas être dans le futur."
    return date_de_facturation(jour), None


def _clean_montant(request):
    """Retourne (montant Decimal, message d'erreur)."""
    raw = (request.POST.get('montant') or '').strip().replace(' ', '').replace(',', '.')
    try:
        montant = Decimal(raw)
    except InvalidOperation:
        return None, "Le montant saisi n'est pas valide."
    if not montant.is_finite() or montant < 0:
        return None, "Le montant saisi n'est pas valide."
    if montant >= Decimal('100000000'):  # limite du champ (max_digits=10, decimal_places=2)
        return None, "Le montant saisi est trop élevé."
    return montant, None


# ═════════════════════════════════════════════════════════════════════════════
# Demandes DCL
# ═════════════════════════════════════════════════════════════════════════════

@login_required
@role_required("gestionnaire")
def facture_pdf(request, pk):
    """Imprime le document de facturation courant de la demande : la facture
    définitive si elle a été validée, sinon la proforma. N'attribue jamais de
    numéro — la validation se fait uniquement via `valider_facture` (POST)."""
    demande = get_object_or_404(DCL, id=pk)

    if not demande.numero_facture and not demande.numero_proforma:
        raise Http404("Aucune facture n'a encore été créée pour cette demande.")

    numero = demande.numero_facture or demande.numero_proforma
    return _pdf_response(_build_facture_pdf(demande), numero)


@login_required
@role_required("gestionnaire")
@require_POST
def creer_proforma(request, pk):
    """Crée la facture de la demande, en proforma : enregistre la désignation
    saisie dans le popup et attribue un numéro PRO-AAAA-MM-NNNN. La proforma
    reste modifiable jusqu'à sa validation."""
    demande = get_object_or_404(DCL, id=pk)

    if demande.numero_facture or demande.numero_proforma:
        messages.info(request, "Une facture existe déjà pour cette demande.")
        return redirect('Gestionnaire:detail_demande', pk=pk)

    if demande.cout_livraison is None:
        messages.error(request, "Définissez d'abord le prix de la livraison avant de créer la facture.")
        return redirect('Gestionnaire:detail_demande', pk=pk)

    designation, erreur = _clean_designation(request)
    if not erreur:
        date_facturation, erreur = _clean_date_facturation(request)
    if erreur:
        messages.error(request, erreur)
        return redirect('Gestionnaire:detail_demande', pk=pk)

    demande.designation_facture = designation
    demande.date_proforma = date_facturation
    demande.save(update_fields=['designation_facture', 'date_proforma'])
    demande.get_or_create_numero_proforma()  # conserve la date saisie

    messages.success(
        request,
        f"Facture proforma {demande.numero_proforma} créée. "
        f"Elle reste modifiable jusqu'à sa validation en facture définitive.",
    )
    return redirect('Gestionnaire:detail_demande', pk=pk)


@login_required
@role_required("gestionnaire")
@require_POST
def modifier_proforma(request, pk):
    """Modifie la désignation et le montant d'une proforma. Refusé une fois la
    facture validée (définitive)."""
    designation, erreur = _clean_designation(request)
    if not erreur:
        montant, erreur = _clean_montant(request)
    if not erreur:
        date_facturation, erreur = _clean_date_facturation(request)
    if erreur:
        messages.error(request, erreur)
        return redirect('Gestionnaire:detail_demande', pk=pk)

    with transaction.atomic():
        # Verrou de ligne : empêche une validation concurrente de passer entre
        # la vérification ci-dessous et l'enregistrement.
        demande = get_object_or_404(DCL.objects.select_for_update(), id=pk)

        if demande.numero_facture:
            messages.error(request, "Cette facture a déjà été validée (facture définitive) : elle ne peut plus être modifiée.")
            return redirect('Gestionnaire:detail_demande', pk=pk)
        if not demande.numero_proforma:
            messages.error(request, "Aucune proforma à modifier pour cette demande.")
            return redirect('Gestionnaire:detail_demande', pk=pk)

        demande.designation_facture = designation
        demande.cout_livraison = montant
        demande.date_proforma = date_facturation
        demande.save(update_fields=['designation_facture', 'cout_livraison', 'date_proforma'])

    messages.success(request, f"Proforma {demande.numero_proforma} mise à jour.")
    return redirect('Gestionnaire:detail_demande', pk=pk)


@login_required
@role_required("gestionnaire")
@require_POST
def valider_facture(request, pk):
    """Valide la proforma : elle devient une facture définitive (numéro
    FACT-AAAA-MM-NNNN attribué une seule fois), figée à partir de ce moment."""
    demande = get_object_or_404(DCL, id=pk)

    if demande.numero_facture:
        messages.info(request, f"Cette facture est déjà validée ({demande.numero_facture}).")
        return redirect('Gestionnaire:detail_demande', pk=pk)
    if not demande.numero_proforma:
        messages.error(request, "Créez d'abord la facture proforma avant de la valider.")
        return redirect('Gestionnaire:detail_demande', pk=pk)
    if demande.cout_livraison is None:
        messages.error(request, "Le montant de la facture n'est pas défini.")
        return redirect('Gestionnaire:detail_demande', pk=pk)

    demande.get_or_create_numero_facture()

    messages.success(
        request,
        f"Proforma {demande.numero_proforma} validée : facture définitive {demande.numero_facture} émise, "
        f"datée du {timezone.localtime(demande.date_facture):%d/%m/%Y}. "
        f"Elle ne peut plus être modifiée.",
    )
    return redirect('Gestionnaire:detail_demande', pk=pk)


# ═════════════════════════════════════════════════════════════════════════════
# Livraisons manuelles
# ═════════════════════════════════════════════════════════════════════════════

@login_required
@role_required("gestionnaire")
def facture_livraison_manuelle_pdf(request, pk):
    """Imprime la facture d'une ligne du registre : la facture définitive si elle
    a été validée, sinon la proforma (désignation et montant déjà connus depuis
    la création de la ligne). N'attribue jamais de numéro de facture définitive."""
    livraison = get_object_or_404(LivraisonManuelle, pk=pk)

    if not livraison.numero_facture:
        livraison.sync_date_facturation()
        # Lignes créées avant l'introduction des proformas : numéro attribué à la volée.
        livraison.get_or_create_numero_proforma()

    numero = livraison.numero_facture or livraison.numero_proforma
    return _pdf_response(_build_facture_livraison_manuelle_pdf(livraison), numero)


@login_required
@role_required("gestionnaire")
@require_POST
def valider_facture_livraison_manuelle(request, pk):
    """Valide la proforma d'une ligne du registre : facture définitive émise,
    la ligne devient non modifiable et non supprimable."""
    livraison = get_object_or_404(LivraisonManuelle, pk=pk)

    if livraison.numero_facture:
        messages.info(request, f"Cette facture est déjà validée ({livraison.numero_facture}).")
        return redirect('Gestionnaire:livraisons_manuelles_liste')

    livraison.sync_date_facturation()  # la facture prend la date saisie sur la ligne
    livraison.get_or_create_numero_proforma()
    livraison.get_or_create_numero_facture()

    messages.success(
        request,
        f"Proforma {livraison.numero_proforma} validée : facture définitive {livraison.numero_facture} émise, "
        f"datée du {timezone.localtime(livraison.date_facture):%d/%m/%Y}.",
    )
    return redirect('Gestionnaire:livraisons_manuelles_liste')
