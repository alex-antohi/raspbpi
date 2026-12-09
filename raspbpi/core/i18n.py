"""Translations for text the Pi itself writes (alerts / phone notifications).

The dashboard translates its own text in the browser; this covers messages
generated on the server. Language comes from ``server.language`` in the config.

    tr("{name} crashed", name="music")  ->  "music s-a oprit neașteptat"   (language "ro")
"""

from __future__ import annotations

from typing import Any

_language = "en"

RO: dict[str, str] = {
    # module supervision
    "{name} failed to start": "{name} nu a pornit",
    "{name} crashed": "{name} s-a oprit neașteptat",
    "{name} is running again": "{name} funcționează din nou",
    "Retrying in {seconds}s.": "Reîncerc în {seconds}s.",
    "Not retrying: fix the problem, then start it from the dashboard.":
        "Nu mai reîncerc: rezolvă problema, apoi pornește-l din aplicație.",
    "unknown error": "eroare necunoscută",
    # startup
    "Pi restarted unexpectedly": "Pi-ul a repornit neașteptat",
    "raspbpi restarted after a crash": "raspbpi a repornit după o eroare",
    "Pi is up": "Pi-ul a pornit",
    "raspbpi restarted": "raspbpi a repornit",
    "Power cut or crash? ": "Pană de curent sau eroare? ",
    "Running: {names}": "Rulează: {names}",
    "Failed: {names}": "Eșuate: {names}",
    "nothing": "nimic",
    # health
    "Pi is hot: {temp} °C": "Pi-ul e fierbinte: {temp} °C",
    "Above your {limit} °C limit. Check airflow or add a heatsink; the Pi slows itself down at 80-85 °C.":
        "Peste limita ta de {limit} °C. Verifică ventilația sau pune un radiator; Pi-ul încetinește singur la 80-85 °C.",
    "Under-voltage detected": "Tensiune de alimentare prea mică",
    "The power supply can't keep up. Use a proper 5 V / 2.5 A supply and a short, thick cable: "
    "under-voltage causes crashes and SD card corruption.":
        "Alimentatorul nu face față. Folosește un alimentator bun de 5 V / 2,5 A și un cablu scurt și gros: "
        "tensiunea mică provoacă blocări și strică cardul SD.",
    "SD card almost full: {free} GB free": "Cardul SD e aproape plin: {free} GB liberi",
    "Free up space (e.g. sudo apt clean, sudo journalctl --vacuum-size=100M).":
        "Eliberează spațiu (ex. sudo apt clean, sudo journalctl --vacuum-size=100M).",
    "Pi is low on memory: {mem} MB left": "Pi-ul are puțină memorie: {mem} MB rămași",
    "Things may slow down or get killed. Large blocklists and many music servers use the most.":
        "Totul poate merge greu sau se pot opri programe. Listele mari de blocare și multe servere de muzică consumă cel mai mult.",
    # DNS / internet
    "Internet/DNS looks down": "Internetul/DNS-ul pare picat",
    "None of the upstream DNS servers answered in the last minute ({errors}). "
    "Devices on your network can't open websites until it's back.":
        "Niciun server DNS extern n-a răspuns în ultimul minut ({errors}). "
        "Dispozitivele din rețea nu pot deschide site-uri până revine.",
    "no answer": "niciun răspuns",
    "DNS is working again": "DNS-ul funcționează din nou",
    "Upstream DNS servers are answering again.": "Serverele DNS externe răspund din nou.",
    # notify
    "Test from raspbpi": "Test de la raspbpi",
    "Notifications work! Tap to open the dashboard.": "Notificările merg! Apasă ca să deschizi aplicația.",
    "test notification sent": "notificare de test trimisă",
}

CATALOGS = {"ro": RO}


def set_language(language: str | None) -> None:
    global _language
    _language = (language or "en").lower()[:2]


def get_language() -> str:
    return _language


def tr(text: str, **values: Any) -> str:
    template = CATALOGS.get(_language, {}).get(text, text)
    return template.format(**values) if values else template
