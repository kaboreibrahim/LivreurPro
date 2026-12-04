from django.shortcuts import get_object_or_404, redirect
from django.contrib import messages
from Demande.models import DCL
 

def modifier_prix(request, pk):
    if not request.user.is_authenticated or not request.user.is_staff:
        messages.error(request, "Vous n'avez pas la permission d'effectuer cette action.")
        return redirect('Gestionnaire:liste_demandes_gestionnaire')

    if request.method == 'POST':
        demande = get_object_or_404(DCL, pk=pk)
        nouveau_prix = request.POST.get('prix')
        nouveau_statut = request.POST.get('nouveau_statut')
        
        if demande.numero_facture:
            messages.error(
                request,
                f"La facture définitive {demande.numero_facture} a été émise : le prix ne peut plus être modifié.",
            )
            return redirect('Gestionnaire:detail_demande', pk=demande.pk)

        if not nouveau_prix:
            messages.error(request, "Veuillez saisir un prix valide.")
            return redirect('Gestionnaire:detail_demande', pk=demande.pk)

        # Une demande invité n'a pas de client pour valider le prix : on saute
        # directement à VALIDATION_LIVREUR, quel que soit le statut posté par le formulaire.
        if nouveau_statut == 'VALIDATION_CLIENT' and demande.client_id is None:
            nouveau_statut = 'VALIDATION_LIVREUR'

        try:
            # Mettre à jour le prix
            demande.cout_livraison = float(nouveau_prix)
            
            # Mettre à jour le statut si fourni
            if nouveau_statut:
                ancien_statut = demande.get_statut_display()
                demande.statut = nouveau_statut
                demande.save()
                
                messages.success(
                    request,
                    f"Le prix de la livraison a été défini à {demande.cout_livraison} FCFA. "
                    f"Le statut est maintenant : {demande.get_statut_display()}"
                )
            else:
                demande.save()
                messages.success(request, f"Le prix de la livraison a été mis à jour à {demande.cout_livraison} FCFA.")
                
        except (ValueError, TypeError):
            messages.error(request, "Le prix saisi n'est pas valide.")
        
        return redirect('Gestionnaire:detail_demande', pk=demande.pk)
    
    return redirect('Gestionnaire:liste_demandes_gestionnaire')
