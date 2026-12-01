"""Karaoke Generator: aus YouTube-Link bzw. Video-/Audiodatei und Lyrics ein
Karaoke-Video mit wortgenau eingefärbtem Text erzeugen.

Ablauf in drei Schritten:
  prepare  – Download, Gesangstrennung, Ausrichtung → work/<song>/project.json
  (edit)   – Wortzeiten von Hand prüfen und nachbessern (Oberfläche, folgt)
  render   – Karaoke-Video aus der Projektdatei rendern
"""
