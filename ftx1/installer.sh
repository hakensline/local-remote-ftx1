#!/usr/bin/env bash
# =============================================================================
#  LOCAL REMOTE FTX-1 — installation sous Linux (Debian, Ubuntu, Mint, Raspberry Pi OS…)
#
#  Dans le dossier du logiciel :   bash installer.sh
#
#  Ce script :
#    1. installe les paquets système nécessaires (Python, PortAudio, OpenSSL)
#    2. crée l'environnement Python du projet (.venv) et installe les bibliothèques
#    3. vous ajoute aux groupes « dialout » (port série du poste) et « audio »
#    4. crée un certificat HTTPS si cert.pem / key.pem sont absents
#    5. si le bureau utilise PipeWire : lui fait laisser la carte son du poste au serveur
#    6. installe le service « ftx1 » (démarrage automatique, redémarrage si plantage)
#    7. lance la vérification (verifier.py)
#  Relançable sans risque (pour une mise à jour, par exemple).
# =============================================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$APP_DIR/.venv"
SERVICE=ftx1
RUN_USER="${SUDO_USER:-$USER}"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"

say()  { printf '\n\033[1;32m== %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m!! %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mXX %s\033[0m\n' "$*"; exit 1; }

[ "$(id -u)" -eq 0 ] && [ -z "${SUDO_USER:-}" ] && die "Lancez ce script avec votre utilisateur habituel (pas en root) : bash installer.sh"
cd "$APP_DIR"
[ -f server.py ] || die "server.py introuvable : lancez le script depuis le dossier du logiciel"

# -----------------------------------------------------------------------------
say "1/7  Paquets système"
if command -v apt-get >/dev/null; then
    sudo apt-get update -qq
    sudo apt-get install -y python3 python3-venv python3-dev build-essential libportaudio2 openssl alsa-utils
else
    warn "Ce n'est pas une distribution de type Debian/Ubuntu (pas d'apt)."
    warn "Installez vous-même : python3 (3.11 à 3.14) + venv, gcc, portaudio, openssl, alsa-utils, puis relancez."
    read -r -p "Continuer quand même ? [o/N] " r; [[ "$r" =~ ^[oOyY]$ ]] || exit 1
fi

PY=python3
PYV="$($PY -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
case "$PYV" in
    3.11|3.12|3.13|3.14) echo "Python $PYV : OK" ;;
    *) warn "Python $PYV : le décodeur ft8lib demande Python 3.11 à 3.14 (il sera peut-être compilé, ou absent)." ;;
esac

# -----------------------------------------------------------------------------
say "2/7  Environnement Python du projet ($VENV)"
if [ -x "$VENV/bin/python" ] && ! "$VENV/bin/python" -c 'import sys' >/dev/null 2>&1; then
    rm -rf "$VENV"
fi
[ -x "$VENV/bin/python" ] || $PY -m venv "$VENV"
"$VENV/bin/python" -m pip install --upgrade pip --disable-pip-version-check -q
"$VENV/bin/python" -m pip install -r requirements.txt --disable-pip-version-check

# -----------------------------------------------------------------------------
say "3/7  Droits sur le port série et l'audio"
NEED_RELOGIN=0
for g in dialout audio; do
    if ! id -nG "$RUN_USER" | tr ' ' '\n' | grep -qx "$g"; then
        sudo usermod -aG "$g" "$RUN_USER"
        echo "Ajouté au groupe $g"
        NEED_RELOGIN=1
    fi
done
echo "Ports série vus :"; ls -l /dev/serial/by-id/ 2>/dev/null || ls /dev/ttyUSB* /dev/ttyACM* 2>/dev/null || echo "  (aucun : poste éteint ou câble USB débranché ?)"

# -----------------------------------------------------------------------------
say "4/7  Certificat HTTPS"
if [ -f cert.pem ] && [ -f key.pem ]; then
    echo "cert.pem / key.pem déjà présents : conservés"
else
    IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
    SAN="DNS:$(hostname),DNS:$(hostname).local,DNS:localhost,IP:127.0.0.1"
    [ -n "$IP" ] && SAN="$SAN,IP:$IP"
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -keyout key.pem -out cert.pem \
        -subj "/CN=LOCAL REMOTE FTX-1" -addext "subjectAltName=$SAN" 2>/dev/null
    chmod 600 key.pem
    echo "Certificat créé (valable 10 ans) pour : $SAN"
fi

# -----------------------------------------------------------------------------
say "5/7  Carte son du poste (PipeWire)"
# Sous Linux, une carte son ouverte en direct ne sert qu'à un seul programme. Si le bureau (PipeWire)
# la garde, le serveur ne peut pas l'ouvrir : on demande à WirePlumber de laisser celle du poste.
# Cartes son USB branchées (/proc/asound/cards : « 1 [CODEC ]: USB-Audio - USB Audio CODEC »)
mapfile -t USB_CARDS < <(grep -E 'USB-Audio - ' /proc/asound/cards 2>/dev/null | sed -E 's/.*USB-Audio - //' || true)
CARD=""
if [ "${#USB_CARDS[@]}" -eq 1 ]; then
    CARD="${USB_CARDS[0]}"
elif [ "${#USB_CARDS[@]}" -gt 1 ]; then
    echo "Plusieurs cartes son USB :"
    for i in "${!USB_CARDS[@]}"; do echo "  $((i+1)) = ${USB_CARDS[$i]}"; done
    read -r -p "Numéro de la carte du FTX-1 : " n
    if [[ "$n" =~ ^[0-9]+$ ]] && [ "$n" -ge 1 ] && [ "$n" -le "${#USB_CARDS[@]}" ]; then
        CARD="${USB_CARDS[$((n-1))]}"
    fi
fi
if [ -z "$CARD" ]; then
    warn "Carte son du poste non trouvée (poste éteint ? câble USB ?). Relancez installer.sh poste allumé."
elif command -v wireplumber >/dev/null || [ -d /usr/share/wireplumber ]; then
    echo "Carte du poste : « $CARD »"
    WPV="$(wireplumber --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+' | head -1 || true)"
    rm -f "$RUN_HOME/.config/wireplumber/wireplumber.conf.d/51-ftx1-laisser-carte-du-poste.conf" \
          "$RUN_HOME/.config/wireplumber/main.lua.d/51-ftx1-laisser-carte-du-poste.lua"
    if [ -n "$WPV" ] && [ "$(printf '%s\n0.5\n' "$WPV" | sort -V | head -1)" = "0.5" ]; then
        D="$RUN_HOME/.config/wireplumber/wireplumber.conf.d"
        mkdir -p "$D"
        cat > "$D/51-ftx1-laisser-carte-du-poste.conf" <<EOF
# LOCAL REMOTE FTX-1 : le bureau n'utilise pas la carte son USB du poste (elle est au serveur).
# Pour annuler : supprimer ce fichier puis  systemctl --user restart wireplumber
monitor.alsa.rules = [
  {
    matches = [ { api.alsa.card.name = "$CARD" } ]
    actions = { update-props = { device.disabled = true } }
  }
]
EOF
    else
        D="$RUN_HOME/.config/wireplumber/main.lua.d"
        mkdir -p "$D"
        cat > "$D/51-ftx1-laisser-carte-du-poste.lua" <<EOF
-- LOCAL REMOTE FTX-1 : le bureau n'utilise pas la carte son USB du poste (elle est au serveur).
-- Pour annuler : supprimer ce fichier puis  systemctl --user restart wireplumber
table.insert(alsa_monitor.rules, {
  matches = { { { "api.alsa.card.name", "equals", "$CARD" } } },
  apply_properties = { ["device.disabled"] = true },
})
EOF
    fi
    chown -R "$RUN_USER": "$RUN_HOME/.config/wireplumber" 2>/dev/null || true
    echo "Règle WirePlumber installée : $D"
    if sudo -u "$RUN_USER" XDG_RUNTIME_DIR="/run/user/$(id -u "$RUN_USER")" systemctl --user restart wireplumber 2>/dev/null; then
        echo "WirePlumber redémarré"
    else
        echo "(sera pris en compte à la prochaine connexion)"
    fi
else
    echo "Carte du poste : « $CARD » — pas de PipeWire/WirePlumber : rien à faire (serveur sans bureau)."
fi
echo "Cartes son vues par le système :"; aplay -l 2>/dev/null | grep -i '^carte\|^card' || echo "  (aucune)"

# -----------------------------------------------------------------------------
say "6/7  Service « $SERVICE » (démarrage automatique)"
RUN_UID="$(id -u "$RUN_USER")"
# Les services de session (dont le son du bureau, PipeWire) tournent dès le démarrage du PC,
# même sans personne connecté : le serveur peut alors ouvrir l'audio au boot.
sudo loginctl enable-linger "$RUN_USER" && echo "Services de session actifs dès le démarrage (linger)"
# Serveur de son de session (PortAudio récent en a besoin pour démarrer, même pour la carte du poste)
UXDG="XDG_RUNTIME_DIR=/run/user/$RUN_UID"
for unit in pipewire.socket pipewire-pulse.socket wireplumber.service; do
    sudo -u "$RUN_USER" env "$UXDG" systemctl --user enable --now "$unit" >/dev/null 2>&1 || true
done
sleep 1
if [ -S "/run/user/$RUN_UID/pulse/native" ]; then
    echo "Serveur de son de session : OK"
else
    warn "Pas de serveur de son de session (PipeWire). Sur un serveur sans bureau :"
    warn "    sudo apt install pipewire-pulse wireplumber   puis relancez  bash installer.sh"
fi
sudo tee /etc/systemd/system/$SERVICE.service >/dev/null <<EOF
[Unit]
Description=LOCAL REMOTE FTX-1 (télécommande web du Yaesu FTX-1)
After=network-online.target sound.target user@$RUN_UID.service
Wants=network-online.target user@$RUN_UID.service

[Service]
Type=simple
User=$RUN_USER
SupplementaryGroups=dialout audio
WorkingDirectory=$APP_DIR
ExecStart=$VENV/bin/python $APP_DIR/server.py
Restart=on-failure
RestartSec=5
Environment=PYTHONUNBUFFERED=1
# Serveur de son de la session (PipeWire) : sans lui, PortAudio refuse de démarrer
Environment=XDG_RUNTIME_DIR=/run/user/$RUN_UID
Environment=PULSE_SERVER=unix:/run/user/$RUN_UID/pulse/native
# Mot de passe facultatif (réseau local) :  Environment=REMOTE_TOKEN=...
# Port CAT forcé (sinon détection automatique) :  Environment=FTX_PORT=/dev/ttyUSB0
EnvironmentFile=-$APP_DIR/ftx1.env

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable $SERVICE >/dev/null
if command -v ufw >/dev/null && sudo ufw status 2>/dev/null | grep -q "Status: active"; then
    sudo ufw allow 8000/tcp >/dev/null && echo "Pare-feu : port 8000 ouvert sur le réseau local"
fi

# -----------------------------------------------------------------------------
say "7/7  Vérification"
"$VENV/bin/python" verifier.py || true

sudo systemctl restart $SERVICE
sleep 5
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo
if systemctl is-active --quiet $SERVICE; then
    say "Terminé : le serveur tourne."
    echo "   Page :            https://${IP:-<ip-du-pc>}:8000"
    echo "   Journal :         journalctl -u $SERVICE -f"
    echo "   Arrêter/relancer: sudo systemctl stop|restart $SERVICE"
else
    warn "Le service n'a pas démarré. Voir :  journalctl -u $SERVICE -n 50"
fi
[ "$NEED_RELOGIN" -eq 1 ] && warn "Vous avez été ajouté aux groupes dialout/audio : déconnectez-vous puis reconnectez-vous (le service, lui, en profite déjà)."
exit 0
