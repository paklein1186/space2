"""Import du wiki Movilab (movilab.org) dans la base de connaissances de la
Bibliothèque, à partir d'un export XML MediaWiki (page « Spécial:Exporter »
du wiki, version actuelle des pages seulement).

Pourquoi un export plutôt qu'un crawl : movilab.org protège son site contre
les robots (page « Bot protection » renvoyée aux requêtes automatiques). On
ne la contourne pas : l'export est fait depuis un navigateur, avec l'outil
prévu par le wiki, puis importé ici.

Contenu sous licence CC BY-SA 4.0 : chaque extrait garde dans sa source le
titre de la page, son lien et la licence, pour que la Bibliothèque cite
Movilab quand elle s'en sert.

Chaque page est découpée et vectorisée telle quelle (doc_type
« connaissance_movilab »), comme un document long de la Bibliothèque. Les
identifiants sont stables (titre de la page) : relancer l'import met les
pages à jour au lieu de les dupliquer.

Usage :
    python -m src.ingest.import_movilab export1.xml [export2.xml …]            # aperçu, n'écrit rien
    python -m src.ingest.import_movilab export1.xml [export2.xml …] --ecrire   # vectorise et enregistre
"""

from __future__ import annotations

import html
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

DOC_TYPE = "connaissance_movilab"
LONGUEUR_MIN = 300          # caractères de texte utile : en dessous, page vide ou simple renvoi
URL_PAGE = "https://movilab.org/wiki/{}"

# Préfixes de liens internes sans texte utile (fichiers, catégories, interwikis).
_LIENS_IGNORES = re.compile(r"^\s*(fichier|file|image|média|media|catégorie|category)\s*:", re.I)
# Paramètres de modèles (formulaires sémantiques) sans intérêt pour la lecture.
_PARAMS_IGNORES = re.compile(r"^(logo|image|photo|illustration|picture|url|website|site|chat|forum|pad|wiki|"
                             r"contactemail|contact mail|phone|email|courriel|téléphone|tel|coordonnées géo|main_picture|"
                             r"referent|référent|contributeurs?|contributors?|utilisateur|display ?title|"
                             r"listpropname|tags?|licence|maturite|date|fabriquedeterritoire)$", re.I)


def _fin_bloc(texte: str, debut: int, ouvrant: str, fermant: str) -> int:
    """Indice juste après le bloc équilibré qui commence à `debut` (ex. {{ … }}
    imbriqués), ou len(texte) si le bloc n'est jamais fermé."""
    profondeur, i = 0, debut
    while i < len(texte):
        if texte.startswith(ouvrant, i):
            profondeur += 1
            i += len(ouvrant)
        elif texte.startswith(fermant, i):
            profondeur -= 1
            i += len(fermant)
            if profondeur == 0:
                return i
        else:
            i += 1
    return len(texte)


def _decouper_params(interieur: str) -> list:
    """Sépare les paramètres d'un modèle sur les « | » de premier niveau."""
    parts, courant, profondeur, i = [], "", 0, 0
    while i < len(interieur):
        deux = interieur[i:i + 2]
        if deux in ("{{", "[["):
            profondeur += 1
            courant += deux
            i += 2
        elif deux in ("}}", "]]"):
            profondeur -= 1
            courant += deux
            i += 2
        elif interieur[i] == "|" and profondeur == 0:
            parts.append(courant)
            courant = ""
            i += 1
        else:
            courant += interieur[i]
            i += 1
    parts.append(courant)
    return parts


def _modeles_en_texte(texte: str) -> str:
    """Remplace chaque modèle {{Nom|clé=valeur|…}} par ses valeurs lisibles.
    Les pages Movilab remplies par formulaire portent l'essentiel de leur
    contenu dans ces paramètres (Description, Histoire, Gouvernance…) :
    les supprimer comme du balisage ferait perdre la page entière."""
    sortie, i = [], 0
    while True:
        debut = texte.find("{{", i)
        if debut < 0:
            sortie.append(texte[i:])
            break
        sortie.append(texte[i:debut])
        fin = _fin_bloc(texte, debut, "{{", "}}")
        interieur = texte[debut + 2:fin - 2]
        if interieur.startswith("#") or interieur.startswith("{"):   # fonctions d'analyse, paramètres
            i = fin
            continue
        lignes = []
        for param in _decouper_params(interieur)[1:]:
            cle, egal, valeur = param.partition("=")
            if not egal:
                cle, valeur = "", param
            cle, valeur = cle.strip(), _modeles_en_texte(valeur).strip()
            if not valeur or (cle and _PARAMS_IGNORES.match(cle)):
                continue
            if len(valeur) < 3 or re.fullmatch(r"[\w\s.,;/-]{0,25}", valeur) and not cle:
                continue
            lignes.append(f"{cle} : {valeur}" if cle and not cle.isdigit() else valeur)
        if lignes:
            sortie.append("\n\n" + "\n\n".join(lignes) + "\n\n")
        i = fin
    return "".join(sortie)


def wikitexte_en_texte(wikitexte: str) -> str:
    t = re.sub(r"<!--.*?-->", "", wikitexte, flags=re.S)
    t = re.sub(r"<ref[^>]*/>|<ref[^>]*>.*?</ref>", "", t, flags=re.S | re.I)
    t = re.sub(r"<(gallery|syntaxhighlight|source|pre|code|math|score)[^>]*>.*?</\1>", "", t, flags=re.S | re.I)
    t = re.sub(r"__[A-ZÉ_]+__", "", t)
    t = _modeles_en_texte(t)

    def lien_interne(m):
        cible, _, texte_lien = m.group(1).partition("|")
        if _LIENS_IGNORES.match(cible):
            return ""
        return (texte_lien or cible).strip()
    # Liens externes d'abord : ils se trouvent souvent dans la légende d'une
    # image ([[Fichier:x.png|thumb|[http://… source]]]), qui ne serait sinon
    # jamais reconnue comme lien interne.
    t = re.sub(r"\[(https?://[^\s\]]+)\s+([^\]]+)\]", r"\2", t)
    t = re.sub(r"\[(https?://[^\s\]]+)\]", "", t)
    for _ in range(3):   # liens internes, imbrication simple
        t = re.sub(r"\[\[([^\[\]]*)\]\]", lien_interne, t)
    # Tableaux : une ligne par cellule.
    t = re.sub(r"^\s*\{\|.*$|^\s*\|\}.*$|^\s*\|-.*$", "", t, flags=re.M)
    t = re.sub(r"^\s*[|!]\s*", "", t, flags=re.M)
    t = re.sub(r"\s*(\|\||!!)\s*", " · ", t)
    t = re.sub(r"^(=+)\s*(.*?)\s*\1\s*$", r"\n\2\n", t, flags=re.M)      # titres
    t = re.sub(r"'{2,}", "", t)                                              # gras / italique
    t = re.sub(r"^[ \t]*[*#:;]+\s*", "- ", t, flags=re.M)                          # listes
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    t = html.unescape(t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n\s*\n\s*(\n\s*)+", "\n\n", t)
    return t.strip()


def lire_export(chemin: Path):
    """(titre, wikitexte) des pages de contenu (espace principal) d'un export
    XML MediaWiki — dernière révision, redirections exclues."""
    for _, elem in ET.iterparse(chemin, events=("end",)):
        if not elem.tag.endswith("}page") and elem.tag != "page":
            continue
        ns = {"x": elem.tag[1:].split("}")[0]} if elem.tag.startswith("{") else {}
        def trouver(chemin_xml):
            if ns:
                chemin_xml = "/".join(f"x:{p}" for p in chemin_xml.split("/"))
            return elem.find(chemin_xml, ns)
        titre_el, ns_el = trouver("title"), trouver("ns")
        revisions = elem.findall("x:revision" if ns else "revision", ns)
        texte_el = revisions[-1].find("x:text" if ns else "text", ns) if revisions else None
        redirection = trouver("redirect") is not None
        if (titre_el is not None and texte_el is not None and not redirection
                and (ns_el is None or ns_el.text == "0")):
            wikitexte = texte_el.text or ""
            if not re.match(r"\s*#(redirect|redirection)", wikitexte, re.I):
                yield titre_el.text, wikitexte
        elem.clear()


def source_de(titre: str) -> str:
    url = URL_PAGE.format(quote(titre.replace(" ", "_"), safe="/:'(),"))
    return f"Movilab — « {titre} » ({url}), licence CC BY-SA 4.0"


def preparer(chemins: list) -> list:
    """Pages retenues de un ou plusieurs fichiers d'export (une page présente
    dans deux lots n'est gardée qu'une fois)."""
    pages, vus = [], set()
    for chemin in chemins:
        for titre, wikitexte in lire_export(Path(chemin)):
            if titre in vus:
                continue
            vus.add(titre)
            texte = wikitexte_en_texte(wikitexte)
            if len(texte) >= LONGUEUR_MIN:
                pages.append((titre, f"{titre}\n\n{texte}"))
    return pages


def main(argv: list) -> None:
    from dotenv import load_dotenv

    if not argv:
        print(__doc__)
        sys.exit(1)
    ecrire = "--ecrire" in argv
    pages = preparer([a for a in argv if a != "--ecrire"])
    total = sum(len(t) for _, t in pages)
    print(f"{len(pages)} pages retenues (≥ {LONGUEUR_MIN} caractères), {total:,} caractères "
          f"(~{total // 4:,} tokens à vectoriser, ~{total // 850:,} extraits)".replace(",", " "))
    if not ecrire:
        for titre, texte in pages[:5]:
            print(f"\n--- {titre} ---\n{texte[:600]}")
        print("\nAperçu seulement : relancer avec --ecrire pour vectoriser et enregistrer.")
        return

    load_dotenv()
    from src.agent.web_crawl import ajouter_connaissance_longue
    from src.db.factory import get_admin_store

    store = get_admin_store()
    ok = extraits = 0
    erreurs = []
    for i, (titre, texte) in enumerate(pages, 1):
        resultat = ajouter_connaissance_longue(store, texte, source_de(titre), doc_type=DOC_TYPE)
        if "erreur" in resultat:
            erreurs.append(f"{titre} : {resultat['erreur']}")
            time.sleep(5)
        else:
            ok += 1
            extraits += resultat["chunks"]
        if i % 50 == 0:
            print(f"{i}/{len(pages)} pages, {extraits} extraits, {len(erreurs)} erreurs")
    print(f"Terminé : {ok} pages, {extraits} extraits enregistrés, {len(erreurs)} erreurs.")
    for e in erreurs[:20]:
        print("  ", e)


if __name__ == "__main__":
    main(sys.argv[1:])
