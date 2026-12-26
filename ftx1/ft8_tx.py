"""
Encodeur FT8 (émission) pour LOCAL REMOTE FTX-1 — Python pur, sans dépendance.

Message texte -> 77 bits -> CRC-14 -> LDPC(174,91) -> 79 tons -> audio GFSK.
Constantes (matrice LDPC, Costas, Gray) et algorithme repris de ft8_lib
(Kārlis Goba, licence MIT, https://github.com/kgoba/ft8_lib).
Messages gérés : standards (CQ, CQ DX, appel+locator, rapports, R-rapports, RRR, RR73, 73),
indicatifs standards avec /P ou /R éventuels.
"""
import math

import numpy as np

NN = 79
SYMBOL_S = 0.160
TONE_SPACING = 6.25
BT = 2.0
COSTAS = (3, 1, 4, 0, 6, 5, 2)
GRAY = (0, 1, 3, 2, 5, 6, 4, 7)
CRC_POLY = 0x2757
NTOKENS = 2063592
MAX22 = 4194304
MAXGRID4 = 32400
GFSK_K = math.pi * math.sqrt(2.0 / math.log(2.0))

_GEN_HEX = (
    "8329ce11bf31eaf509f27fc0", "761c264e25c2593354931320", "dc265902fb277c6410a1bdc0", "1b3f417858cd2dd33ec7f620",
    "09fda4fee04195fd034783a0", "077cccc11b8873ed5c3d48a0", "29b62afe3ca036f4fe1a9da0", "6054faf5f35d96d3b0c8c3e0",
    "e20798e4310eed27884ae900", "775c9c08e80e26ddae563180", "b0b811028c2bf997213487c0", "18a0c9231fc60adf5c5ea320",
    "76471e8302a0721e01b12b80", "ffbccb80ca8341fafb47b2e0", "66a72a158f9325a2bf671700", "c4243689fe85b1c51363a180",
    "0dff739414d1a1b34b1c2700", "15b48830636c8b99894972e0", "29a89c0d3de81d665489b0e0", "4f126f37fa51cbe61bd6b940",
    "99c47239d0d97d3c84e09400", "1919b75119765621bb4f1e80", "09db12d731faee0b86df6b80", "488fc33df43fbdeea4eafb40",
    "827423ee40b675f756eb5fe0", "abe197c484cb74757144a9a0", "2b500e4bc0ec5a6d2bdbdd00", "c474aa53d702187616693600",
    "8eba1a13db3390bd6718cec0", "753844673a27782cc42012e0", "06ff83a145c37035a5c12680", "3b37417858cc2dd33ec3f620",
    "9a4a5a28ee17ca9c324842c0", "bc29f465309c977e89610a40", "2663ae6ddf8b5ce2bb294880", "46f231efe457034c18144180",
    "3fb2ce85abe9b0c72e06fbe0", "de87481f282c153971a0a2e0", "fcd7ccf23c69fa99bba14120", "f0261447e9490ca8e474cec0",
    "4410115818196f95cdd70120", "088fc31df4bfbde2a4eafb40", "b8fef1b6307729fb0a078c00", "5afea7acccb77bbc9d99a900",
    "49a7016ac653f65ecdc90760", "1944d085be4e7da8d6cc7d00", "251f62adc4032f0ee7140020", "56471f8702a0721e00b12b80",
    "2b8e4923f2dd51e2d537fa00", "6b550a40a66f4755de95c260", "a18ad28d4e27fe92a4f6c840", "10c2e586388cb82a3d807580",
    "ef34a41817ee02133db2eb00", "7e9c0c54325a9c15836e0000", "3693e572d1fde4cdf079e860", "bfb2cec5abe1b0c72e07fbe0",
    "7ee18230c583cccc57d4b080", "a066cb2fedafc9f526641260", "bb23725abc47cc5f4cc4cd20", "ded9dba3bee40c59b5609b40",
    "d9a7016ac653e6decdc90360", "9ad46aed5f707f280ab5fc40", "e5921c77822587316d7d3c20", "4f14da8242a8b86dca733520",
    "8b8b507ad467d4441df770e0", "22831c9cf1169467ad04b680", "213b838fe2ae54c38ee71800", "5d926b6dd71f085181a4e120",
    "66ab79d4b29ee6e69509e560", "958148682d748a38dd68baa0", "b8ce020cf069c32a723ab140", "f4331d6d461607e957527460",
    "6da23ba424b9596133cf9c80", "a636bcbc7b30c5fbeae67fe0", "5cb0d86a07df654a9089a200", "f11f106848780fc9ecdd80a0",
    "1fbb5364fb8d2c9d730d5ba0", "fcb86bc70a50c9d02a5d0340", "a534433029eac15f322e34c0", "c989d9c7c3d3b8c55d751300",
    "7bb38b2f0186d46643ae9620", "2644ebadeb44b9467d1f42c0", "608cc857594bfbb55d696000",
)
_GEN = [int(h, 16) >> 5 for h in _GEN_HEX]          # 91 bits utiles par ligne

_A_SP = " 0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_AN = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_N = "0123456789"
_L_SP = " ABCDEFGHIJKLMNOPQRSTUVWXYZ"


class Ft8EncodeError(ValueError):
    pass


def _pack_basecall(call: str) -> int:
    n = len(call)
    if n <= 2:
        return -1
    if call.startswith("3DA0") and 4 < n <= 7:
        c6 = ("3D0" + call[4:]).ljust(6)
    elif call.startswith("3X") and n <= 7 and call[2].isalpha():
        c6 = ("Q" + call[2:]).ljust(6)
    elif call[2].isdigit() and n <= 6:
        c6 = call.ljust(6)
    elif call[1].isdigit() and n <= 5:
        c6 = (" " + call).ljust(6)
    else:
        return -1
    try:
        i0, i1, i2 = _A_SP.index(c6[0]), _AN.index(c6[1]), _N.index(c6[2])
        i3, i4, i5 = _L_SP.index(c6[3]), _L_SP.index(c6[4]), _L_SP.index(c6[5])
    except ValueError:
        return -1
    return ((((i0 * 36 + i1) * 10 + i2) * 27 + i3) * 27 + i4) * 27 + i5


def _cq_modifier(tag: str) -> int:
    if len(tag) == 3 and tag.isdigit():
        return int(tag)
    if 1 <= len(tag) <= 4 and tag.isalpha():
        m = 0
        for ch in tag:
            m = 27 * m + (ord(ch) - 64)
        return 1000 + m
    return -1


def _pack28(tok: str) -> tuple[int, int]:
    """Retourne (n28, ip). ip = 1 pour un suffixe /P ou /R."""
    if tok == "DE":
        return 0, 0
    if tok == "QRZ":
        return 1, 0
    if tok == "CQ":
        return 2, 0
    if tok.startswith("CQ "):
        v = _cq_modifier(tok[3:])
        if v < 0:
            raise Ft8EncodeError(f"CQ « {tok[3:]} » non pris en charge")
        return 3 + v, 0
    ip, base = 0, tok
    if tok.endswith("/P") or tok.endswith("/R"):
        ip, base = 1, tok[:-2]
    n = _pack_basecall(base)
    if n < 0:
        raise Ft8EncodeError(f"Indicatif « {tok} » non standard (non géré en émission)")
    return NTOKENS + MAX22 + n, ip


def _pack_extra(extra: str) -> int:
    if not extra:
        return MAXGRID4 + 1
    if extra == "RRR":
        return MAXGRID4 + 2
    if extra == "RR73":
        return MAXGRID4 + 3
    if extra == "73":
        return MAXGRID4 + 4
    if len(extra) == 4 and "A" <= extra[0] <= "R" and "A" <= extra[1] <= "R" and extra[2:].isdigit():
        return ((ord(extra[0]) - 65) * 18 + (ord(extra[1]) - 65)) * 100 + int(extra[2:])
    r = extra[1:] if extra.startswith("R") else extra
    if len(r) >= 2 and r[0] in "+-" and r[1:].isdigit():
        dd = max(-30, min(30, int(r)))     # plage FT8 : -30 à +30 dB (WSJT-X limite pareil)
        v = MAXGRID4 + 35 + dd
        return v | 0x8000 if extra.startswith("R") else v
    raise Ft8EncodeError(f"« {extra} » n'est ni un locator ni un rapport")


def pack77(text: str) -> int:
    toks = text.upper().split()
    if not toks:
        raise Ft8EncodeError("Message vide")
    if toks[0] == "CQ" and len(toks) >= 3 and _cq_modifier(toks[1]) >= 0 and len(toks) <= 4 \
            and not (len(toks) == 3 and _pack_basecall(toks[1]) >= 0):
        toks = ["CQ " + toks[1]] + toks[2:]
    if len(toks) < 2 or len(toks) > 3:
        raise Ft8EncodeError("Format de message non géré (2 ou 3 mots attendus)")
    to, de = toks[0], toks[1]
    extra = toks[2] if len(toks) == 3 else ""
    n28a, ipa = _pack28(to)
    n28b, ipb = _pack28(de)
    i3 = 2 if (to.endswith("/P") or de.endswith("/P")) else 1
    g = _pack_extra(extra)
    ir, g15 = (g >> 15) & 1, g & 0x7FFF
    v = n28a
    v = (v << 1) | ipa
    v = (v << 28) | n28b
    v = (v << 1) | ipb
    v = (v << 1) | ir
    v = (v << 15) | g15
    v = (v << 3) | i3
    return v


def crc14(bits82: int) -> int:
    """CRC-14 sur 82 bits (77 bits + 5 zéros), comme ft8_lib (calcul sur 96-14 bits)."""
    rem = 0
    for i in range(81, -1, -1):
        bit = (bits82 >> i) & 1
        top = (rem >> 13) & 1
        rem = ((rem << 1) & 0x3FFF)
        if top ^ bit:
            rem ^= CRC_POLY
    return rem


def _crc_ft8lib(payload77: int) -> int:
    # ft8_lib : octets a91[0..11] avec les 77 bits puis des zéros, CRC sur 82 bits
    data = payload77 << 5                     # 82 bits
    nbytes = 11
    buf = (data << (nbytes * 8 - 82)).to_bytes(nbytes, "big")
    rem = 0
    idx = 0
    for ib in range(82):
        if ib % 8 == 0:
            rem ^= buf[idx] << 6
            idx += 1
        if rem & 0x2000:
            rem = ((rem << 1) ^ CRC_POLY)
        else:
            rem = rem << 1
    return rem & 0x3FFF


def tones(text: str) -> list[int]:
    p77 = pack77(text)
    a91 = (p77 << 14) | _crc_ft8lib(p77)
    parity = 0
    for row in _GEN:
        parity = (parity << 1) | (bin(a91 & row).count("1") & 1)
    cw = (a91 << 83) | parity                    # 174 bits
    out = list(COSTAS)
    data = []
    for k in range(58):
        b3 = (cw >> (174 - 3 * (k + 1))) & 7
        data.append(GRAY[b3])
    out += data[:29] + list(COSTAS) + data[29:] + list(COSTAS)
    return out


def check_tones(t: list[int]) -> bool:
    return len(t) == NN and tuple(t[0:7]) == COSTAS and tuple(t[36:43]) == COSTAS and tuple(t[72:79]) == COSTAS \
        and all(0 <= x <= 7 for x in t)


def synth(tone_list: list[int], f0: float, fs: int = 48000) -> np.ndarray:
    """Audio GFSK (float32, crête 1.0) de 12,64 s, f0 = fréquence du ton 0."""
    nsps = int(round(fs * SYMBOL_S))
    nsym = len(tone_list)
    nwave = nsym * nsps
    t = np.arange(3 * nsps) / nsps - 1.5
    from math import erf
    erf_v = np.vectorize(erf)
    pulse = (erf_v(GFSK_K * BT * (t + 0.5)) - erf_v(GFSK_K * BT * (t - 0.5))) / 2.0
    dphi_peak = 2 * math.pi / nsps
    dphi = np.full(nwave + 2 * nsps, 2 * math.pi * f0 / fs)
    for i, s in enumerate(tone_list):
        if s:
            dphi[i * nsps:i * nsps + 3 * nsps] += dphi_peak * s * pulse
    dphi[:2 * nsps] += dphi_peak * pulse[nsps:] * tone_list[0]
    dphi[nsym * nsps:nsym * nsps + 2 * nsps] += dphi_peak * pulse[:2 * nsps] * tone_list[-1]
    phi = np.concatenate(([0.0], np.cumsum(dphi[nsps:nsps + nwave - 1])))
    sig = np.sin(phi)
    nramp = nsps // 8
    env = (1 - np.cos(2 * math.pi * np.arange(nramp) / (2 * nramp))) / 2
    sig[:nramp] *= env
    sig[nwave - nramp:] *= env[::-1]
    return sig.astype(np.float32)


def build_audio(text: str, f0: float, fs: int = 48000) -> np.ndarray:
    t = tones(text)
    if not check_tones(t):
        raise Ft8EncodeError("Erreur interne d'encodage")
    return synth(t, f0, fs)
