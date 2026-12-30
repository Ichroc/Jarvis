"""Entrée/sortie audio avec sounddevice (PortAudio).

Le micro est lu en blocs de 80 ms (1280 échantillons à 16 kHz) : c'est la
taille attendue par le détecteur de mot d'activation. Le rappel audio ne fait
que copier le bloc dans une file : on ne bloque jamais le fil temps réel.
"""

from __future__ import annotations

import contextlib
import logging
import math
import queue
import threading
import time
from typing import Callable, Iterable

import numpy as np

log = logging.getLogger("jarvis.audio")

FREQ = 16000
BLOC = 1280


class AudioIndisponible(RuntimeError):
    pass


def _sounddevice():
    try:
        import sounddevice as sd
    except ImportError as e:
        raise AudioIndisponible("Le module sounddevice n'est pas installé (uv sync).") from e
    except OSError as e:
        raise AudioIndisponible(
            "PortAudio est introuvable. Sur Linux : sudo apt install libportaudio2 ; sur Mac, réinstalle sounddevice."
        ) from e
    return sd


def niveau(bloc: np.ndarray) -> float:
    """Niveau sonore perçu entre 0 et 1 (échelle en décibels, de -60 dB à -10 dB)."""
    if bloc.size == 0:
        return 0.0
    x = bloc.astype(np.float32)
    if bloc.dtype == np.int16:
        x /= 32768.0
    rms = float(np.sqrt(np.mean(x * x))) + 1e-9
    db = 20 * math.log10(rms)
    return max(0.0, min(1.0, (db + 60) / 50))


def peripheriques() -> dict:
    sd = _sounddevice()
    entree, sortie = sd.default.device
    liste = sd.query_devices()
    return {
        "entree": liste[entree]["name"] if entree is not None and entree >= 0 else None,
        "sortie": liste[sortie]["name"] if sortie is not None and sortie >= 0 else None,
        "tous": [d["name"] for d in liste],
    }


class Micro:
    """Le micro, lu en blocs de 1280 échantillons à 16 kHz.

    Sur Mac, CoreAudio refuse parfois d'ouvrir le micro (« Unspecified Audio Hardware
    Error », PortAudio -9986), surtout juste après le démarrage ou quand un autre
    programme vient de s'en servir. On réessaie donc, à 16 kHz puis à la fréquence
    native du micro (souvent 48 kHz, réduite ensuite à 16 kHz), en réinitialisant
    PortAudio entre deux essais.
    """

    ESSAIS = 3

    def __init__(self, peripherique: str = "") -> None:
        self.peripherique = int(peripherique) if peripherique.isdigit() else (peripherique or None)
        self.file: queue.Queue[np.ndarray] = queue.Queue(maxsize=250)
        self._flux = None
        self.freq_native = FREQ

    @property
    def actif(self) -> bool:
        return self._flux is not None

    def demarrer(self) -> None:
        if self._flux is not None:  # déjà ouvert (Jarvis l'ouvre tôt, sur le fil principal)
            return
        sd = _sounddevice()
        derniere: Exception | None = None
        for essai in range(self.ESSAIS):
            if essai:
                log.info("Ouverture du micro, nouvel essai (%s)", derniere)
                time.sleep(0.6 * essai)
                with contextlib.suppress(Exception):  # repart d'un PortAudio neuf
                    sd._terminate()
                    sd._initialize()
            for freq in self._frequences(sd):
                try:
                    self._ouvrir(sd, freq)
                    if freq != FREQ:
                        log.info("Micro ouvert à %d Hz, ramené à 16 kHz", freq)
                    return
                except Exception as e:
                    derniere = e
                    self._fermer_sans_erreur()
        raise AudioIndisponible(
            f"le micro refuse de s'ouvrir ({derniere}). Ferme les applications qui l'utilisent "
            "(visio, dictée), vérifie Réglages Système > Son > Entrée, puis relance Jarvis.")

    def _frequences(self, sd) -> list[int]:
        frequences = [FREQ]
        with contextlib.suppress(Exception):
            native = int(sd.query_devices(self.peripherique, "input")["default_samplerate"])
            if native and native != FREQ:
                frequences.append(native)
        return frequences

    def _ouvrir(self, sd, freq: int) -> None:
        self.freq_native = freq
        self._flux = sd.InputStream(samplerate=freq, channels=1, dtype="int16",
                                    blocksize=round(BLOC * freq / FREQ), device=self.peripherique,
                                    callback=self._rappel)
        self._flux.start()

    def _rappel(self, donnees, frames, temps, statut) -> None:  # fil temps réel : aucune attente ici
        bloc = donnees[:, 0]
        if self.freq_native != FREQ:
            bloc = ramener_a_16k(bloc, self.freq_native)
        try:
            self.file.put_nowait(bloc.copy())
        except queue.Full:
            pass

    def lire(self, delai: float = 0.5) -> np.ndarray | None:
        try:
            return self.file.get(timeout=delai)
        except queue.Empty:
            return None

    def vider(self) -> None:
        while True:
            try:
                self.file.get_nowait()
            except queue.Empty:
                return

    def _fermer_sans_erreur(self) -> None:
        if self._flux is not None:
            with contextlib.suppress(Exception):
                self._flux.close()
            self._flux = None

    def arreter(self) -> None:
        if self._flux is not None:
            with contextlib.suppress(Exception):
                self._flux.stop()
            self._fermer_sans_erreur()


def ramener_a_16k(bloc: np.ndarray, freq: int) -> np.ndarray:
    """Ramène un bloc audio à 16 kHz, en 1280 échantillons. Pour 48 kHz, moyenne de
    3 échantillons (filtre anti-repliement simple) ; sinon, interpolation linéaire."""
    if freq % FREQ == 0 and len(bloc) == BLOC * (freq // FREQ):
        r = freq // FREQ
        return bloc.reshape(BLOC, r).astype(np.int32).mean(axis=1).astype(np.int16)
    x = np.linspace(0, len(bloc), BLOC, endpoint=False)
    return np.interp(x, np.arange(len(bloc)), bloc.astype(np.float32)).astype(np.int16)


def _doubler_frequence(x: np.ndarray) -> np.ndarray:
    """24 kHz -> 48 kHz par interpolation linéaire (si la carte son refuse 24 kHz)."""
    if x.size == 0:
        return x
    y = np.empty(x.size * 2, dtype=np.float32)
    xf = x.astype(np.float32)
    y[0::2] = xf
    y[1::2] = np.concatenate([(xf[:-1] + xf[1:]) / 2, xf[-1:]])
    return y.astype(np.int16)


class HautParleur:
    """Joue un flux d'échantillons int16 au fur et à mesure de leur arrivée."""

    def __init__(self, freq: int = 24000) -> None:
        self.freq = freq

    def jouer(self, morceaux: Iterable[np.ndarray], stop: threading.Event,
              sur_niveau: Callable[[float], None] | None = None) -> bool:
        sd = _sounddevice()
        doubler = False
        try:
            flux = sd.OutputStream(samplerate=self.freq, channels=1, dtype="int16")
        except Exception:
            flux = sd.OutputStream(samplerate=self.freq * 2, channels=1, dtype="int16")
            doubler = True
        pas = self.freq // 10  # écrit par tranches de 100 ms : l'interruption reste immédiate
        with flux:
            for morceau in morceaux:
                for i in range(0, len(morceau), pas):
                    if stop.is_set():
                        flux.abort()
                        return False
                    part = morceau[i:i + pas]
                    if sur_niveau:
                        sur_niveau(niveau(part))
                    flux.write((_doubler_frequence(part) if doubler else part).reshape(-1, 1))
            if stop.is_set():
                flux.abort()
                return False
        return True


def carillon(freq: int = 24000) -> np.ndarray:
    """Petit son d'activation (deux notes douces), généré mathématiquement."""
    morceaux = []
    for note, duree in ((880.0, 0.07), (1318.5, 0.11)):
        t = np.arange(int(freq * duree)) / freq
        enveloppe = np.minimum(1, t * 120) * np.exp(-t * 18)
        morceaux.append(0.22 * np.sin(2 * np.pi * note * t) * enveloppe)
    return (np.concatenate(morceaux) * 32767).astype(np.int16)
