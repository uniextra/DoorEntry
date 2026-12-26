"""
Implementación ligera RFC 3711 (SRTP / SRTCP AES_CM_128_HMAC_SHA1_80),
RFC 4585 (RTCP PLI) y códecs G.711 (PCMA / PCMU) en Python puro usando `cryptography`.
No requiere libsrtp ni compilación nativa (compatible con Windows, Linux amd64 y arm64).
"""

import base64
import hashlib
import hmac
import struct
import threading
from typing import Optional

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

SRTP_MASTER_KEY_LEN = 16
SRTP_MASTER_SALT_LEN = 14
SRTP_INLINE_KEY_LEN = SRTP_MASTER_KEY_LEN + SRTP_MASTER_SALT_LEN  # 30 bytes
SRTP_AUTH_TAG_LEN = 10  # HMAC-SHA1-80

LABEL_RTP_ENC = 0
LABEL_RTP_AUTH = 1
LABEL_RTP_SALT = 2
LABEL_RTCP_ENC = 3
LABEL_RTCP_AUTH = 4
LABEL_RTCP_SALT = 5


def _aes_cm_keystream(key: bytes, iv: bytes, length: int) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.CTR(iv))
    encryptor = cipher.encryptor()
    return encryptor.update(b"\x00" * length) + encryptor.finalize()


def _aes_cm_crypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.CTR(iv))
    encryptor = cipher.encryptor()
    return encryptor.update(data) + encryptor.finalize()


def _derive_session_key(master_key: bytes, master_salt: bytes, label: int, out_len: int) -> bytes:
    """RFC 3711 Section 4.3.1 PRF_n using AES-128-CM with key_derivation_rate=0."""
    key_id = bytearray(14)
    key_id[7] = label
    x = bytes(a ^ b for a, b in zip(master_salt[:14], key_id))
    iv = x + b"\x00\x00"  # 128-bit counter block
    return _aes_cm_keystream(master_key, iv, out_len)


def decode_sdes_key(inline_b64: str) -> tuple[bytes, bytes]:
    """Decodifica una clave SDES Base64 de 30 bytes en (master_key[16], master_salt[14])."""
    raw = base64.b64decode(inline_b64.strip())
    if len(raw) < SRTP_INLINE_KEY_LEN:
        raise ValueError(f"Clave SDES demasiado corta: {len(raw)} bytes (esperados {SRTP_INLINE_KEY_LEN})")
    return raw[:SRTP_MASTER_KEY_LEN], raw[SRTP_MASTER_KEY_LEN:SRTP_INLINE_KEY_LEN]


class SrtpSession:
    """Sesión unidireccional SRTP/SRTCP AES_CM_128_HMAC_SHA1_80 (RFC 3711)."""

    def __init__(self, inline_b64: str):
        master_key, master_salt = decode_sdes_key(inline_b64)
        self._rtp_enc_key = _derive_session_key(master_key, master_salt, LABEL_RTP_ENC, 16)
        self._rtp_auth_key = _derive_session_key(master_key, master_salt, LABEL_RTP_AUTH, 20)
        self._rtp_salt = _derive_session_key(master_key, master_salt, LABEL_RTP_SALT, 14)

        self._rtcp_enc_key = _derive_session_key(master_key, master_salt, LABEL_RTCP_ENC, 16)
        self._rtcp_auth_key = _derive_session_key(master_key, master_salt, LABEL_RTCP_AUTH, 20)
        self._rtcp_salt = _derive_session_key(master_key, master_salt, LABEL_RTCP_SALT, 14)

        self._lock = threading.Lock()
        self._roc = 0
        self._s_l: Optional[int] = None
        self._srtcp_index = 0

    def _estimate_index(self, seq: int) -> int:
        if self._s_l is None:
            return seq
        s_l = self._s_l
        roc = self._roc
        if s_l < 32768:
            if seq - s_l > 32768:
                v = (roc - 1) & 0xFFFFFFFF
            else:
                v = roc
        else:
            if s_l - 32768 > seq:
                v = (roc + 1) & 0xFFFFFFFF
            else:
                v = roc
        return (v << 16) | seq

    def _update_roc(self, seq: int):
        if self._s_l is None:
            self._s_l = seq
            return
        if seq > self._s_l and seq - self._s_l < 32768:
            self._s_l = seq
        elif seq < self._s_l and self._s_l - seq > 32768:
            self._roc = (self._roc + 1) & 0xFFFFFFFF
            self._s_l = seq

    @staticmethod
    def _build_iv(salt: bytes, ssrc: int, packet_index: int) -> bytes:
        salt_int = int.from_bytes(salt + b"\x00\x00", "big")
        ssrc_term = ssrc << 64
        index_term = packet_index << 16
        iv_int = (salt_int ^ ssrc_term ^ index_term) & ((1 << 128) - 1)
        return iv_int.to_bytes(16, "big")

    @staticmethod
    def _rtp_header_len(packet: bytes) -> int:
        if len(packet) < 12 or (packet[0] & 0xC0) != 0x80:
            return -1
        cc = packet[0] & 0x0F
        hdr_len = 12 + cc * 4
        if len(packet) < hdr_len:
            return -1
        if packet[0] & 0x10:  # Extension header
            if len(packet) < hdr_len + 4:
                return -1
            ext_words = struct.unpack("!H", packet[hdr_len + 2:hdr_len + 4])[0]
            hdr_len += 4 + ext_words * 4
            if len(packet) < hdr_len:
                return -1
        return hdr_len

    def protect_rtp(self, packet: bytes) -> bytes:
        """Cifra y autentica un paquete RTP plano -> SRTP."""
        hdr_len = self._rtp_header_len(packet)
        if hdr_len < 0:
            raise ValueError("Paquete RTP inválido")
        seq = struct.unpack("!H", packet[2:4])[0]
        ssrc = struct.unpack("!I", packet[8:12])[0]
        with self._lock:
            idx = self._estimate_index(seq)
            roc = (idx >> 16) & 0xFFFFFFFF
            self._update_roc(seq)
        iv = self._build_iv(self._rtp_salt, ssrc, idx)
        encrypted_payload = _aes_cm_crypt(self._rtp_enc_key, iv, packet[hdr_len:])
        protected = packet[:hdr_len] + encrypted_payload
        mac = hmac.new(self._rtp_auth_key, protected + struct.pack("!I", roc), hashlib.sha1).digest()
        return protected + mac[:SRTP_AUTH_TAG_LEN]

    def unprotect_rtp(self, srtp_packet: bytes) -> Optional[bytes]:
        """Verifica HMAC y descifra un paquete SRTP -> RTP plano."""
        if len(srtp_packet) < 12 + SRTP_AUTH_TAG_LEN:
            return None
        body = srtp_packet[:-SRTP_AUTH_TAG_LEN]
        tag = srtp_packet[-SRTP_AUTH_TAG_LEN:]
        hdr_len = self._rtp_header_len(body)
        if hdr_len < 0:
            return None
        seq = struct.unpack("!H", body[2:4])[0]
        ssrc = struct.unpack("!I", body[8:12])[0]
        with self._lock:
            idx = self._estimate_index(seq)
            roc = (idx >> 16) & 0xFFFFFFFF
        expected = hmac.new(self._rtp_auth_key, body + struct.pack("!I", roc), hashlib.sha1).digest()[:SRTP_AUTH_TAG_LEN]
        if not hmac.compare_digest(tag, expected):
            return None
        with self._lock:
            self._update_roc(seq)
        iv = self._build_iv(self._rtp_salt, ssrc, idx)
        payload = _aes_cm_crypt(self._rtp_enc_key, iv, body[hdr_len:])
        return body[:hdr_len] + payload

    def protect_rtcp(self, rtcp_packet: bytes) -> bytes:
        """Cifra y autentica un paquete RTCP plano -> SRTCP (con flag E=1)."""
        if len(rtcp_packet) < 8:
            raise ValueError("Paquete RTCP inválido")
        ssrc = struct.unpack("!I", rtcp_packet[4:8])[0]
        with self._lock:
            idx = self._srtcp_index & 0x7FFFFFFF
            self._srtcp_index = (self._srtcp_index + 1) & 0x7FFFFFFF
        iv = self._build_iv(self._rtcp_salt, ssrc, idx)
        encrypted_payload = _aes_cm_crypt(self._rtcp_enc_key, iv, rtcp_packet[8:])
        e_index = struct.pack("!I", 0x80000000 | idx)
        auth_part = rtcp_packet[:8] + encrypted_payload + e_index
        mac = hmac.new(self._rtcp_auth_key, auth_part, hashlib.sha1).digest()
        return auth_part + mac[:SRTP_AUTH_TAG_LEN]

    def unprotect_rtcp(self, srtcp_packet: bytes) -> Optional[bytes]:
        """Verifica HMAC y descifra un paquete SRTCP -> RTCP plano."""
        if len(srtcp_packet) < 8 + 4 + SRTP_AUTH_TAG_LEN:
            return None
        auth_part = srtcp_packet[:-SRTP_AUTH_TAG_LEN]
        tag = srtcp_packet[-SRTP_AUTH_TAG_LEN:]
        expected = hmac.new(self._rtcp_auth_key, auth_part, hashlib.sha1).digest()[:SRTP_AUTH_TAG_LEN]
        if not hmac.compare_digest(tag, expected):
            return None
        hdr = auth_part[:8]
        e_index = struct.unpack("!I", auth_part[-4:])[0]
        encrypted = bool(e_index & 0x80000000)
        idx = e_index & 0x7FFFFFFF
        body = auth_part[8:-4]
        if encrypted:
            ssrc = struct.unpack("!I", hdr[4:8])[0]
            iv = self._build_iv(self._rtcp_salt, ssrc, idx)
            body = _aes_cm_crypt(self._rtcp_enc_key, iv, body)
        return hdr + body


# =============================================================================
# CONSTRUCTORES RTCP (RFC 3550 Receiver Report & RFC 4585 PLI)
# =============================================================================

def build_rtcp_rr(sender_ssrc: int) -> bytes:
    """Construye un RTCP Receiver Report vacío (PT=201, length=1 palabra)."""
    return struct.pack("!BBHI", 0x80, 201, 1, sender_ssrc & 0xFFFFFFFF)


def build_rtcp_pli(sender_ssrc: int, media_ssrc: int) -> bytes:
    """Construye un RTCP Picture Loss Indication (RFC 4585, PT=206, FMT=1)."""
    return struct.pack(
        "!BBHII",
        0x81,  # V=2, P=0, FMT=1 (PLI)
        206,   # PT=PSFB
        2,     # Length in 32-bit words minus 1
        sender_ssrc & 0xFFFFFFFF,
        media_ssrc & 0xFFFFFFFF,
    )


# =============================================================================
# CÓDECS G.711 PCMA (A-law) y PCMU (μ-law) — Tablas precomputadas (sin audioop)
# =============================================================================

def _make_alaw_decode_table() -> list[int]:
    table = []
    for a_val in range(256):
        v = a_val ^ 0x55
        t = (v & 0x0F) << 4
        seg = (v & 0x70) >> 4
        if seg == 0:
            t += 8
        elif seg == 1:
            t += 0x108
        else:
            t += 0x108
            t <<= (seg - 1)
        table.append(t if (v & 0x80) else -t)
    return table


def _make_ulaw_decode_table() -> list[int]:
    table = []
    for u_val in range(256):
        v = ~u_val & 0xFF
        t = ((v & 0x0F) << 3) + 0x84
        t <<= (v & 0x70) >> 4
        table.append((0x84 - t) if (v & 0x80) else (t - 0x84))
    return table


_ALAW_DECODE = _make_alaw_decode_table()
_ULAW_DECODE = _make_ulaw_decode_table()


def _linear_to_alaw(sample: int) -> int:
    sign = 0x80 if sample >= 0 else 0x00
    if sample < 0:
        sample = -sample - 1
    if sample > 32767:
        sample = 32767
    if sample >= 256:
        exp = 7
        mask = 0x4000
        while exp > 1 and not (sample & mask):
            exp -= 1
            mask >>= 1
        mant = (sample >> (exp + 3)) & 0x0F
        aval = (exp << 4) | mant
    else:
        aval = sample >> 4
    return (aval | sign) ^ 0x55


def _linear_to_ulaw(sample: int) -> int:
    sign = 0x80 if sample < 0 else 0x00
    if sample < 0:
        sample = -sample - 1
    sample = min(sample, 32635) + 0x84
    exp = 7
    mask = 0x4000
    while exp > 0 and not (sample & mask):
        exp -= 1
        mask >>= 1
    mant = (sample >> (exp + 3)) & 0x0F
    return (~(sign | (exp << 4) | mant)) & 0xFF


def pcma_to_pcm16(data: bytes) -> bytes:
    """Convierte bytes G.711 A-law (PCMA) a PCM16 little-endian."""
    samples = [_ALAW_DECODE[b] for b in data]
    return struct.pack(f"<{len(samples)}h", *samples)


def pcm16_to_pcma(pcm_bytes: bytes) -> bytes:
    """Convierte PCM16 little-endian a bytes G.711 A-law (PCMA)."""
    count = len(pcm_bytes) // 2
    samples = struct.unpack(f"<{count}h", pcm_bytes[:count * 2])
    return bytes(_linear_to_alaw(s) for s in samples)


def pcmu_to_pcm16(data: bytes) -> bytes:
    """Convierte bytes G.711 μ-law (PCMU) a PCM16 little-endian."""
    samples = [_ULAW_DECODE[b] for b in data]
    return struct.pack(f"<{len(samples)}h", *samples)


def pcm16_to_pcmu(pcm_bytes: bytes) -> bytes:
    """Convierte PCM16 little-endian a bytes G.711 μ-law (PCMU)."""
    count = len(pcm_bytes) // 2
    samples = struct.unpack(f"<{count}h", pcm_bytes[:count * 2])
    return bytes(_linear_to_ulaw(s) for s in samples)
