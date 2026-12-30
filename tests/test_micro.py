"""Ouverture du micro : essais successifs et repli sur la fréquence native (sans vrai matériel)."""

import sys
import types

import numpy as np
import pytest

from jarvis.voice import audio
from jarvis.voice.audio import BLOC, AudioIndisponible, Micro, ramener_a_16k


class FauxSD(types.ModuleType):
    """Imite sounddevice : CoreAudio refuse certaines fréquences, ou tout, un certain nombre de fois."""

    def __init__(self, refus_16k=0, refus_total=0, native=48000):
        super().__init__("sounddevice")
        self.refus_16k, self.refus_total, self.native = refus_16k, refus_total, native
        self.ouvertures, self.reinitialisations, self.flux = [], 0, []
        sd = self

        class InputStream:
            def __init__(self, samplerate, channels, dtype, blocksize, device, callback):
                sd.ouvertures.append((samplerate, blocksize))
                if sd.refus_total > 0:
                    sd.refus_total -= 1
                    raise RuntimeError("Error starting stream: Internal PortAudio error [PaErrorCode -9986]")
                if samplerate == 16000 and sd.refus_16k > 0:
                    sd.refus_16k -= 1
                    raise RuntimeError("Internal PortAudio error [PaErrorCode -9986]")
                self.callback, self.ouvert = callback, False
                sd.flux.append(self)

            def start(self):
                self.ouvert = True

            def stop(self):
                self.ouvert = False

            def close(self):
                self.ouvert = False

        self.InputStream = InputStream

    def query_devices(self, device=None, kind=None):
        return {"default_samplerate": float(self.native)}

    def _terminate(self):
        self.reinitialisations += 1

    def _initialize(self):
        pass


@pytest.fixture
def sd(monkeypatch):
    def installer(**kw):
        faux = FauxSD(**kw)
        monkeypatch.setitem(sys.modules, "sounddevice", faux)
        monkeypatch.setattr(audio.time, "sleep", lambda s: None)
        return faux
    return installer


def test_micro_a_16k_du_premier_coup(sd):
    faux = sd()
    micro = Micro()
    micro.demarrer()
    micro.demarrer()  # déjà ouvert : rien ne se passe
    assert faux.ouvertures == [(16000, BLOC)] and micro.actif
    faux.flux[0].callback(np.ones((BLOC, 1), dtype=np.int16), BLOC, None, None)
    assert micro.lire(0.1).shape == (BLOC,)
    micro.arreter()
    assert not micro.actif and not faux.flux[0].ouvert


def test_repli_sur_48k_ramene_a_16k(sd):
    faux = sd(refus_16k=5)
    micro = Micro()
    micro.demarrer()
    assert faux.ouvertures == [(16000, BLOC), (48000, 3 * BLOC)] and micro.freq_native == 48000
    t = np.arange(3 * BLOC) / 48000
    faux.flux[0].callback((np.sin(2 * np.pi * 440 * t) * 10000).astype(np.int16)[:, None], 3 * BLOC, None, None)
    bloc = micro.lire(0.1)
    assert bloc.shape == (BLOC,) and bloc.dtype == np.int16 and 6000 < np.abs(bloc).max() <= 10000


def test_nouvel_essai_apres_une_erreur_coreaudio(sd):
    faux = sd(refus_total=2)  # les deux fréquences refusées au premier essai, puis ça passe
    micro = Micro()
    micro.demarrer()
    assert micro.actif and faux.reinitialisations == 1


def test_message_clair_si_le_micro_refuse_toujours(sd):
    sd(refus_total=99)
    with pytest.raises(AudioIndisponible, match="Réglages Système > Son > Entrée"):
        Micro().demarrer()


def test_ramener_a_16k_autres_frequences():
    assert ramener_a_16k(np.zeros(3528, dtype=np.int16), 44100).shape == (BLOC,)
    assert ramener_a_16k(np.full(3 * BLOC, 300, dtype=np.int16), 48000).tolist() == [300] * BLOC
