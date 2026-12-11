"""Dossier d'un lieu pour une campagne (ex. candidature Spaces for Life KA122),
en PDF : les questions de la campagne dans leur ordre, avec les réponses
enregistrées pour ce lieu — ce qu'un répondant veut transmettre à son
collectif après avoir rempli la campagne dans l'entretien.

Demandé par un lieu (Ferme de Boingt, 11/12/2026) : « pourriez-vous nous
envoyer notre dossier de candidature en PDF ? ». Téléchargeable depuis
l'entretien (le lieu qui répond) et depuis l'administration des campagnes.

Module à part plutôt que dans app.py ou i18n.py : sur Streamlit Community
Cloud, un module déjà importé n'est pas rechargé au déploiement — un nom
nouveau demandé à un module existant fait planter la page jusqu'au
« Reboot app ». D'où aussi les libellés des boutons ici, et pas dans i18n.

Contenu : réponses structurées du lieu, tous contributeurs confondus (hors
contributeurs bloqués), et réponses aux questions libres de la campagne
(enregistrées en note « question → réponse »). Jamais les autres notes de
l'entretien : elles peuvent être internes. reportlab, comme l'export des
questions d'une campagne (pur Python, rien à installer sur le serveur)."""

from __future__ import annotations

import io
import re
from datetime import date
from typing import Optional
from xml.sax.saxutils import escape

from src.questionnaire.resolver import field_is_active
from src.questionnaire.schema import field_label, get_field

# Section des notes où l'entretien range les réponses aux questions
# « libre:: » d'une campagne (voir CollecteToolHandler.save_answer).
SECTION_NOTES_LIBRES = "__priorite__"

LIBELLES = {
    "preparer": {"fr": "📄 Préparer notre dossier (PDF)", "en": "📄 Prepare our application (PDF)"},
    "telecharger": {"fr": "Télécharger le dossier (PDF)", "en": "Download the application (PDF)"},
    "aide": {"fr": "Les questions de cette campagne et vos réponses, à transmettre à votre collectif.",
             "en": "This campaign's questions and your answers, to share with your team."},
}


def libelle(cle: str) -> str:
    try:
        from src.i18n import _lang
        langue = _lang()
    except Exception:
        langue = "fr"
    return LIBELLES[cle].get(langue) or LIBELLES[cle]["fr"]


def _valeur_lisible(valeur) -> str:
    if isinstance(valeur, list):
        return " · ".join(str(v) for v in valeur if v not in (None, ""))
    if valeur is True:
        return "Oui"
    if valeur is False:
        return "Non"
    if isinstance(valeur, float) and valeur.is_integer():
        valeur = int(valeur)
    if isinstance(valeur, int):
        return f"{valeur:,}".replace(",", " ")
    texte = str(valeur).strip()
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", texte)
    return f"{m.group(3)}/{m.group(2)}/{m.group(1)}" if m else texte


def _reponses_libres(notes: list) -> dict:
    """{question: réponse} depuis les notes « question\\n→ réponse » ; la plus
    récente l'emporte si la question a été répondue plusieurs fois."""
    out: dict = {}
    for n in notes:
        if n.get("section_id") != SECTION_NOTES_LIBRES:
            continue
        question, sep, reponse = (n.get("texte") or "").partition("\n→ ")
        if sep:
            out[question.strip()] = reponse.strip()
    return out


def questions_reponses(store, tiers_lieu_id: str, campagne) -> list:
    """[(question, réponse ou None)] dans l'ordre de la campagne. Une question
    conditionnelle qui ne s'applique pas au lieu (ex. levée de fonds quand
    rien ne coince côté financement) est omise, comme dans l'entretien."""
    reponses: dict = {}
    for par_champ in store.get_all_answers_by_contributeur(tiers_lieu_id).values():
        for champ_id, valeur in par_champ.items():
            if valeur not in (None, "", []):
                reponses[champ_id] = valeur
    libres = _reponses_libres(store.get_free_text_notes(tiers_lieu_id))
    lignes = []
    for champ_id in campagne.champ_ids:
        question = field_label(champ_id)
        if champ_id.startswith("libre::"):
            lignes.append((question, libres.get(question)))
            continue
        if champ_id in reponses:
            lignes.append((question, _valeur_lisible(reponses[champ_id])))
            continue
        f = get_field(champ_id)
        if f is not None and field_is_active(f, reponses, None):
            lignes.append((question, None))
    return lignes


def dossier_campagne_pdf(store, tiers_lieu_id: str, nom_lieu: str, campagne,
                         genere_le: Optional[date] = None) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    # Même palette que l'export des questions d'une campagne (thème clair de l'app).
    ENCRE = colors.HexColor("#122016")
    ATTENUE = colors.HexColor("#4B5D50")
    ACCENT = colors.HexColor("#1FA555")
    TRAIT = colors.HexColor("#CFD8CF")

    s_titre = ParagraphStyle("titre", fontName="Helvetica-Bold", fontSize=20, leading=24, textColor=ENCRE)
    s_sous = ParagraphStyle("sous", fontName="Helvetica", fontSize=10.5, leading=14, textColor=ATTENUE)
    s_question = ParagraphStyle("q", fontName="Helvetica-Bold", fontSize=10, leading=13.5,
                                textColor=ENCRE, spaceBefore=9)
    s_reponse = ParagraphStyle("r", fontName="Helvetica", fontSize=10.5, leading=15, textColor=ENCRE,
                               spaceBefore=2)
    s_vide = ParagraphStyle("vide", parent=s_reponse, fontName="Helvetica-Oblique", textColor=ATTENUE)

    genere_le = genere_le or date.today()
    elements = [
        Paragraph(escape(f"{nom_lieu} — dossier"), s_titre),
        Spacer(1, 4),
        Paragraph(escape(campagne.titre), s_sous),
        Paragraph(f"Généré le {genere_le.strftime('%d/%m/%Y')} depuis Space2", s_sous),
        Spacer(1, 8),
        Table([[""]], colWidths=[17 * cm], rowHeights=[2],
              style=TableStyle([("BACKGROUND", (0, 0), (-1, -1), ACCENT)])),
    ]
    for question, reponse in questions_reponses(store, tiers_lieu_id, campagne):
        corps = (Paragraph(escape(reponse).replace("\n", "<br/>"), s_reponse) if reponse
                 else Paragraph("Pas encore de réponse", s_vide))
        elements.append(KeepTogether([Paragraph(escape(question), s_question), corps]))

    pied_texte = f"{nom_lieu} — {campagne.titre}"

    def pied(canvas, doc):
        canvas.saveState()
        canvas.setStrokeColor(TRAIT)
        canvas.line(2 * cm, 1.5 * cm, A4[0] - 2 * cm, 1.5 * cm)
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(ATTENUE)
        canvas.drawString(2 * cm, 1.05 * cm, pied_texte[:110])
        canvas.drawRightString(A4[0] - 2 * cm, 1.05 * cm, f"Page {doc.page}")
        canvas.restoreState()

    tampon = io.BytesIO()
    SimpleDocTemplate(
        tampon, pagesize=A4, leftMargin=2 * cm, rightMargin=2 * cm, topMargin=2 * cm, bottomMargin=2.2 * cm,
        title=f"{nom_lieu} — {campagne.titre}", author="Space2",
    ).build(elements, onFirstPage=pied, onLaterPages=pied)
    return tampon.getvalue()


def nom_fichier(nom_lieu: str, campagne) -> str:
    base = re.sub(r"[^\w-]+", "-", f"{nom_lieu}_{campagne.code or campagne.titre}", flags=re.UNICODE)
    return base.strip("-")[:80] + ".pdf"
