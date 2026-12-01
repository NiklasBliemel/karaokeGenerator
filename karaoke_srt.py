#!/usr/bin/env python3
"""Abkürzung für den kompletten Durchlauf (prepare + render), damit die
bisherigen Befehle weiter funktionieren:

  uv run karaoke_srt.py "https://youtu.be/..." songname -l de [--reuse]

entspricht  uv run karaoke.py run "https://youtu.be/..." songname -l de [--reuse]
"""
import sys

from karaoke.cli import main

if __name__ == "__main__":
    main(["run"] + sys.argv[1:])
