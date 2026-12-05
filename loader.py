#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lanceur générique : récupère le programme sur le serveur privé, l'exécute pour N saisons, renvoie les données,
puis passe la main à l'exécution suivante SANS trou (elle est lancée à l'avance et attend le verrou du serveur).
Ce dépôt est public : aucune logique métier ici, et rien du programme n'est affiché dans les journaux GitHub."""
import io, os, re, sys, time, signal, zipfile, subprocess, threading, shutil
from pathlib import Path

import requests
from cryptography.fernet import Fernet

URL = os.environ.get('WISP_URL', '').rstrip('/')
TOKEN = os.environ.get('WISP_TOKEN', '')
CLE = os.environ.get('WISP_KEY', '')
SAISONS_PAR_RUN = os.environ.get('SAISONS_PAR_RUN', '4')              # 4 x 1h20 = 5h20 < 6 h
DUREE_TOTALE_MIN = float(os.environ.get('DUREE_TOTALE_MIN', 345))     # depuis le début du lanceur, attente du verrou comprise (job max 360)
LANCER_SUIVANT_MIN = float(os.environ.get('LANCER_SUIVANT_MIN', 310)) # secours horaire ; normalement lancé à J30 de la dernière saison du run (voir lire())
ATTENTE_VERROU_MIN = float(os.environ.get('ATTENTE_VERROU_MIN', 25))
EVENT = os.environ.get('GITHUB_EVENT_NAME', '')
RUN_ID = os.environ.get('GITHUB_RUN_ID', str(int(time.time())))
RACINE = Path(os.environ.get('RUNNER_TEMP', '/tmp')) / 'travail'
CODE_DIR, DATA_DIR = RACINE / 'code', RACINE / 'data'
T_LANCEUR = time.time()


def sortie(msg):
    print(msg, flush=True)


if not (URL and TOKEN and CLE):
    sortie('Secrets WISP_URL / WISP_TOKEN / WISP_KEY manquants.')
    sys.exit(1)

F = Fernet(CLE.encode())
S = requests.Session()
S.headers['Authorization'] = f'Bearer {TOKEN}'


def appel(methode, chemin, data=None, essais=4, tolere_404=False):
    for i in range(essais):
        try:
            r = S.request(methode, URL + chemin, data=data, timeout=90)
            if r.status_code == 200:
                return r.content
            if r.status_code == 404 and tolere_404:
                return None
            sortie(f'serveur : HTTP {r.status_code} sur {methode} {chemin.split("?")[0]} (essai {i + 1})')
        except requests.RequestException as e:
            sortie(f'serveur injoignable ({type(e).__name__}), essai {i + 1}')
        time.sleep(5 * (i + 1))
    return None


def prendre_verrou(attendre: bool) -> str:
    """Une seule exécution active à la fois. Le run lancé à l'avance attend ici la fin (sauvegarde comprise) du précédent.
    Rend 'ok', 'occupe' (une autre exécution est active), 'injoignable' (serveur arrêté / mauvaise adresse) ou 'refuse' (clé refusée)."""
    fin = time.time() + (ATTENTE_VERROU_MIN * 60 if attendre else 0)
    annonce, cause, detail = False, 'injoignable', ''
    while True:
        try:
            r = S.post(f'{URL}/verrou?run={RUN_ID}', timeout=30)
            if r.status_code == 200:
                return 'ok'
            cause = 'occupe' if r.status_code == 409 else 'refuse' if r.status_code == 404 else 'injoignable'
            detail = f'HTTP {r.status_code}'
        except requests.RequestException as e:
            cause, detail = 'injoignable', type(e).__name__
        if time.time() >= fin:
            return cause
        if not annonce:
            sortie('En attente de la fin de l\'exécution précédente.' if cause == 'occupe' else
                   f'Clé refusée par le serveur ({detail}) : WISP_TOKEN de GitHub différent de celui de Wispbyte ? Nouvel essai…' if cause == 'refuse' else
                   f'Serveur injoignable ({detail}) : WISP_URL (IP:port) incorrecte ou serveur arrêté ? Nouvel essai…')
            annonce = True
        time.sleep(2)


def lancer_suivant() -> bool:
    repo, tok = os.environ.get('GITHUB_REPOSITORY'), os.environ.get('GH_TOKEN')
    if not (repo and tok):
        return False
    try:
        r = requests.post(f'https://api.github.com/repos/{repo}/actions/workflows/bot.yml/dispatches',
                          headers={'Authorization': f'Bearer {tok}', 'Accept': 'application/vnd.github+json'},
                          json={'ref': os.environ.get('GITHUB_REF_NAME', 'main')}, timeout=30)
        return r.status_code == 204
    except requests.RequestException:
        return False


def extraire(octets, cible: Path):
    cible.mkdir(parents=True, exist_ok=True)
    cible_r = cible.resolve()
    with zipfile.ZipFile(io.BytesIO(octets)) as z:
        for info in z.infolist():
            dest = (cible_r / info.filename).resolve()
            if cible_r not in dest.parents:
                raise ValueError('chemin interdit')
            if not info.is_dir():
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(z.read(info))


def zipper(dossier: Path) -> bytes:
    t = io.BytesIO()
    with zipfile.ZipFile(t, 'w', zipfile.ZIP_DEFLATED) as z:
        for p in sorted(dossier.rglob('*')):
            if p.is_file() and p.suffix != '.tmp' and '__pycache__' not in p.parts and 'captures' not in p.relative_to(dossier).parts:
                z.write(p, p.relative_to(dossier).as_posix())
    return t.getvalue()


# ── journal envoyé au serveur (rien n'est écrit dans le journal GitHub) + battement du verrou ──
tampon, verrou, fini = [], threading.Lock(), threading.Event()
etat = {'archives': 0, 'relever': False}     # avancement lu dans la sortie du bot (rien n'est affiché)
a_envoyer = threading.Event()


def envoyer_journal():
    with verrou:
        morceau, tampon[:] = ''.join(tampon), []
    if morceau:
        appel('POST', f'/journal?run={RUN_ID}', F.encrypt(morceau.encode('utf-8', 'replace')), essais=2)


envoyees = set()


def envoyer_captures():
    """Les captures d'ecran du bot partent vers le serveur des qu'elles apparaissent (rien n'est affiche ici)."""
    try:
        for f in sorted((DATA_DIR / 'captures').glob('*.png')):
            if f.name not in envoyees:
                if appel('PUT', f'/capture?nom={f.name}', F.encrypt(f.read_bytes()), essais=2) is not None:
                    envoyees.add(f.name)
    except OSError:
        pass


def boucle_journal():
    while not fini.wait(30):
        envoyer_journal()
        envoyer_captures()
        if a_envoyer.is_set():              # une saison vient d'être archivée : on met les données à l'abri sans attendre la fin du run
            a_envoyer.clear()
            appel('PUT', '/donnees', F.encrypt(zipper(DATA_DIR)), essais=2)
        try:
            S.post(f'{URL}/verrou/battement?run={RUN_ID}', timeout=20)
        except requests.RequestException:
            pass


def main():
    # le cron ne fait que vérifier : si une exécution est déjà active il repart tout de suite
    verrou_etat = prendre_verrou(attendre=(EVENT != 'schedule'))
    if verrou_etat == 'occupe':
        sortie('Une autre exécution est active : rien à faire.')
        return 0
    if verrou_etat != 'ok':      # échec visible (run rouge) : le serveur est arrêté, l'adresse WISP_URL a changé, ou la clé est refusée
        sortie('ÉCHEC : serveur injoignable (arrêté ? WISP_URL changée ?).' if verrou_etat == 'injoignable'
               else 'ÉCHEC : le serveur refuse la clé (WISP_TOKEN différent de celui du serveur ?).')
        return 1
    try:
        return executer()
    finally:
        fini.set()
        try:
            S.delete(f'{URL}/verrou?run={RUN_ID}', timeout=30)
        except requests.RequestException:
            pass
        shutil.rmtree(RACINE, ignore_errors=True)


def executer():
    shutil.rmtree(RACINE, ignore_errors=True)
    brut = appel('GET', '/code')
    if brut is None:
        sortie('Programme introuvable sur le serveur : nouvel essai par le cron.')
        return 1
    extraire(F.decrypt(brut), CODE_DIR)
    d = appel('GET', '/donnees', tolere_404=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if d:
        extraire(F.decrypt(d), DATA_DIR)

    env = dict(os.environ, DATA_ROOT=str(DATA_DIR), UNE_SAISON='1', MAX_SAISONS=SAISONS_PAR_RUN, PYTHONUNBUFFERED='1',
               PLAYWRIGHT_BROWSERS_PATH=str(Path.home() / '.cache' / 'ms-playwright'))
    for k in ('WISP_URL', 'WISP_TOKEN', 'WISP_KEY', 'GH_TOKEN', 'GITHUB_TOKEN'):
        env.pop(k, None)
    t0 = time.time()
    p = subprocess.Popen([sys.executable, '-u', 'bot_client_banque.py'], cwd=CODE_DIR, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, errors='replace')

    def lire():
        for ligne in p.stdout:
            with verrou:
                tampon.append(ligne)
            if 'Archive fin de saison' in ligne:
                etat['archives'] += 1
                a_envoyer.set()
            m = re.search(r'Round J(\d+) réglé', ligne)
            if m and int(m.group(1)) >= 30 and etat['archives'] >= int(SAISONS_PAR_RUN) - 1:
                etat['relever'] = True       # dernière saison du run bientôt finie : on prépare le run suivant
    threading.Thread(target=lire, daemon=True).start()
    threading.Thread(target=boucle_journal, daemon=True).start()
    sortie('Exécution en cours.')

    limite = T_LANCEUR + DUREE_TOTALE_MIN * 60
    prochain_battement, suivant_lance = t0 + 900, False
    while p.poll() is None:
        time.sleep(5)
        if time.time() > prochain_battement:
            sortie(f'… actif depuis {int((time.time() - t0) / 60)} min')
            prochain_battement += 900
        if not suivant_lance and (etat['relever'] or time.time() - t0 > LANCER_SUIVANT_MIN * 60):
            suivant_lance = lancer_suivant()
        if time.time() > limite:
            sortie('Durée maximale atteinte : arrêt propre.')
            p.send_signal(signal.SIGTERM)
            try:
                p.wait(timeout=45)
            except subprocess.TimeoutExpired:
                p.kill()
    code = p.returncode
    time.sleep(1)
    envoyer_journal()
    envoyer_captures()
    # saison sauvegardée par le bot : on renvoie les archives AVANT de libérer le verrou (le suivant les télécharge)
    if appel('PUT', '/donnees', F.encrypt(zipper(DATA_DIR))) is None:
        sortie('Données non renvoyées au serveur.')
    duree = time.time() - t0
    sortie(f'Terminé (code {code}) après {int(duree / 60)} min.')
    if not suivant_lance and duree > 600:      # arrêt normal sans relève préparée ; un arrêt rapide = panne, le cron relancera
        lancer_suivant()
    return 0


if __name__ == '__main__':
    sys.exit(main())
