"""Entretien mené depuis troistiers.space : sources transmises (document, lien, texte collé), enquêtes proposées
à l'ouverture, garde-fous (format, signature, taille, adresses internes, quota, propriétaire).
Base SQLite temporaire, agent et extraction simulés.

Usage : python3 -m tests.test_api_entretien_sources
"""

import base64
import io
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from src import sso
from src.api import app as api_app
from src.api import entretien_api as ent
from src.db.sqlite_store import SqliteStore

ECHECS = []


def check(nom, ok):
    print(("[OK ] " if ok else "[KO ] ") + nom)
    if not ok:
        ECHECS.append(nom)


class Handler:
    def execute(self, nom, params):
        if nom == "get_current_section":
            return {"module_id": "m", "fields": []}
        raise KeyError(nom)

    def campagne_completion(self):
        return None


class FauxAgent:
    recus = []

    def __init__(self, store, conv, user_id):
        self.messages = list(conv.get("messages") or [])
        self.tool_handler = Handler()

    def send(self, texte):
        FauxAgent.recus.append(texte)
        self.messages.append({"role": "user", "content": texte})
        self.messages.append({"role": "assistant", "content": [{"type": "text", "text": "Merci, je range cela."}]})
        return "Merci, je range cela."


EXTRAITS = []


def faux_extraire(store, lieu_id, nom_lieu, texte, label):
    EXTRAITS.append((nom_lieu, texte, label))
    return "" if "RIEN" in texte else f"Résumé : {texte[:40]}"


def docx_minimal(texte: str) -> bytes:
    import docx
    d = docx.Document()
    d.add_paragraph(texte)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def b64(octets: bytes) -> str:
    return base64.b64encode(octets).decode()


def main():
    with tempfile.TemporaryDirectory() as tmp:
        store = SqliteStore(db_path=str(Path(tmp) / "s.sqlite3"))
        lieu = store.get_or_create_tiers_lieu("x", "La Gare d'exemple")
        api_app.get_store = lambda: store
        ent._cache_lieux.clear(); ent._identites.clear(); ent._conversations_dev.lignes.clear(); ent._sources_du_jour.clear()
        for nom in ("ouvrir", "repondre", "lire", "repondre_choix"):
            f = getattr(ent, nom)
            setattr(ent, nom, (lambda f: lambda *a, **k: f(*a, **k, fabrique_agent=FauxAgent))(f))
        f = ent.transmettre_source
        ent.transmettre_source = lambda *a, **k: f(*a, **k, fabrique_agent=FauxAgent, extraire=faux_extraire)
        sso.verifier_jeton_ctg = lambda j: ("pa@exemple.org", "id") if j == "jeton-de-pa-123456" else ("alice@exemple.org", "id2")
        os.environ["SITE_READ_SECRET"] = "cle-site"
        os.environ["CTG_WEBHOOK_SECRET"] = "secret-ctg"
        http = TestClient(api_app.app)
        h = {"X-Webhook-Secret": "cle-site", "X-CTG-Token": "jeton-de-pa-123456"}

        api_app._appels_site.clear()
        conv = http.post("/entretien/conversations", json={"lieu_id": lieu.id, "role": "fondateur"}, headers=h).json()
        url = f"/entretien/conversations/{conv['id']}/sources"

        def source(corps, entetes=h):
            api_app._appels_site.clear()
            return http.post(url, json=corps, headers=entetes)

        r = source({"nature": "document", "fichier_nom": "projet.docx", "fichier_base64": b64(docx_minimal("Notre lieu accueille un repair café."))})
        check("document Word : accepté", r.status_code == 200)
        check("texte extrait puis résumé, rattaché au lieu", EXTRAITS[-1][0] == "La Gare d'exemple" and "repair café" in EXTRAITS[-1][1])
        check("l'agent reçoit le résumé comme un tour", FauxAgent.recus[-1].startswith("[Document transmis par le répondant — le document déposé « projet.docx »]"))
        j = r.json()
        check("conversation : « Document transmis » puis la réponse de l'agent",
              j["historique"][-2] == {"role": "user", "texte": "📎 Document transmis : projet.docx"} and j["historique"][-1]["role"] == "assistant")
        check("apport renvoyé (libellé et résumé)", j["apport"]["label"].endswith("projet.docx") and j["apport"]["resume"].startswith("Résumé"))

        check("format refusé (.exe) → 400", source({"nature": "document", "fichier_nom": "x.exe", "fichier_base64": b64(b"MZ")}).status_code == 400)
        check("faux PDF (signature) → 400", source({"nature": "document", "fichier_nom": "x.pdf", "fichier_base64": b64(b"<html>")}).status_code == 400)
        check("faux docx → 400", source({"nature": "document", "fichier_nom": "x.docx", "fichier_base64": b64(b"pas un zip")}).status_code == 400)
        check("base64 invalide → 400", source({"nature": "document", "fichier_nom": "x.txt", "fichier_base64": "%%%"}).status_code == 400)
        trop = b"a" * (20 * 1024 * 1024 + 1)
        check("plus de 20 Mo → 400", source({"nature": "document", "fichier_nom": "x.txt", "fichier_base64": b64(trop)}).status_code == 400)
        check("lien vers une adresse interne → 400", source({"nature": "lien", "url": "http://127.0.0.1:8000/"}).status_code == 400)

        r = source({"nature": "texte", "texte": "RIEN d'utile ici"})
        check("source sans rien d'exploitable : apport vide, conversation inchangée",
              r.status_code == 200 and r.json()["apport"] is None and len(r.json()["historique"]) == len(j["historique"]))
        r = source({"nature": "texte", "texte": "Nous avons 12 bénévoles et un jardin partagé."})
        check("texte collé : accepté", r.status_code == 200 and r.json()["historique"][-2]["texte"] == "📋 Texte transmis")

        autre = {"X-Webhook-Secret": "cle-site", "X-CTG-Token": "jeton-d-alice-xx"}
        check("une autre personne ne peut pas transmettre → 404", source({"nature": "texte", "texte": "x"}, autre).status_code == 404)

        ent._sources_du_jour.clear()
        for _ in range(ent.MAX_SOURCES_PAR_JOUR):
            ent._compter_source("quota-test")
        try:
            ent._compter_source("quota-test")
            check("quota : 11e source du jour refusée", False)
        except ValueError:
            check("quota : 11e source du jour refusée", True)

        # Enquêtes proposées à l'ouverture
        class C:
            def __init__(self, id, code, titre, description, date_fin, champ_ids):
                self.id, self.code, self.titre, self.description, self.date_fin, self.champ_ids = id, code, titre, description, date_fin, champ_ids
        actives = [C("c1", "KA122", "Erasmus+ KA122", "Une enquête courte. Deuxième phrase.", "2027-01-31", ["milieu"]),
                   C("c2", None, "Gestionnaires", "", None, ["accessible_pmr"])]
        store.get_active_campagnes_prioritaires = lambda: actives
        store.get_campagne_ids_entames = lambda lieu_id: {"c1"}
        import src.questionnaire.resolver as resolver
        reel = resolver.campagne_completion_stats
        resolver.campagne_completion_stats = lambda reponses, ids: {"pourcentage": 50, "repondus": 1, "total": 2}
        lst = http.get(f"/entretien/campagnes?lieu_id={lieu.id}", headers=h).json()["campagnes"]
        resolver.campagne_completion_stats = reel
        check("enquêtes : titre, contexte (1re phrase), date de fin", lst[0]["titre"] == "Erasmus+ KA122" and lst[0]["contexte"] == "Une enquête courte." and lst[0]["date_fin"] == "2027-01-31")
        check("enquête déjà entamée par ce lieu : marquée, avec sa progression", lst[0]["entamee"] and lst[0]["progression"]["pourcentage"] == 50)
        check("enquête non entamée ; code à défaut d'identifiant", not lst[1]["entamee"] and lst[1]["code"] == "c2")
        sans = http.get("/entretien/campagnes", headers=h).json()["campagnes"]
        check("sans lieu : aucune n'est marquée entamée", not any(c["entamee"] for c in sans))
        sso.verifier_jeton_ctg = lambda j: (_ for _ in ()).throw(sso.JetonInvalide("x"))
        ent._identites.clear()
        check("sans jeton CTG → refusé", http.get("/entretien/campagnes", headers={"X-Webhook-Secret": "cle-site"}).status_code in (401, 403))

        for k in ("SITE_READ_SECRET", "CTG_WEBHOOK_SECRET"):
            os.environ.pop(k, None)
    if ECHECS:
        print(f"{len(ECHECS)} échec(s)")
        sys.exit(1)
    print("Tous les tests passent.")


if __name__ == "__main__":
    main()
