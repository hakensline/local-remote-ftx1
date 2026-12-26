#!/usr/bin/env bash
# LOCAL REMOTE FTX-1 — lancement à la main (pour voir les messages en direct).
# En temps normal, c'est le service « ftx1 » qui tourne (installé par installer.sh).
cd "$(dirname "${BASH_SOURCE[0]}")"
if [ ! -x .venv/bin/python ]; then
    echo "Premier lancement : bash installer.sh"
    exit 1
fi
if systemctl is-active --quiet ftx1 2>/dev/null; then
    echo "Le service ftx1 tourne déjà (le poste ne peut pas être ouvert deux fois)."
    echo "  Voir ses messages :  journalctl -u ftx1 -f"
    echo "  L'arrêter d'abord :  sudo systemctl stop ftx1"
    exit 1
fi
[ -f ftx1.env ] && set -a && . ./ftx1.env && set +a
exec .venv/bin/python server.py
