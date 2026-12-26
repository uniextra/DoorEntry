"""
Puente de audio bidireccional SRTP G.711 (PCMA/PCMU 8 kHz, tramas de 20 ms)
para videoporteros Legrand / BTicino Classe 100X.

Replica el comportamiento de VctLinphoneService / media_bridge.c:
- Dos sesiones SRTP independientes (local -> remoto con clave local, remoto -> local con clave remota).
- Transmisión continua cada 20 ms (160 muestras): voz del micrófono durante PTT o silencio cifrado SRTP.
- SRTCP Receiver Report cada 1.0 s al puerto de control remoto (remote_audio_port + 1).
- Entrega de audio descifrado (PCM16 LE 8 kHz) a los clientes WebSocket del navegador.
"""

import asyncio
import logging
import queue
import random
import socket
import struct
import threading
import time
from typing import Optional

from srtp_crypto import (
    SrtpSession,
    build_rtcp_rr,
    pcma_to_pcm16,
    pcm16_to_pcma,
    pcmu_to_pcm16,
    pcm16_to_pcmu,
)

logger = logging.getLogger("audio_bridge")

AUDIO_FRAME_SAMPLES = 160       # 20 ms @ 8 kHz
AUDIO_PACKET_INTERVAL = 0.020   # 20 ms
AUDIO_RTCP_INTERVAL = 1.0       # 1 s
SILENCE_PCMA = b"\xd5" * AUDIO_FRAME_SAMPLES
SILENCE_PCMU = b"\xff" * AUDIO_FRAME_SAMPLES


class AudioBridge:
    """Gestiona el canal de audio bidireccional SRTP y la cola hacia/desde WebSocket."""

    def __init__(self, local_port: int = 7076):
        self.local_port = local_port
        self.running = False
        self.remote_ip: Optional[str] = None
        self.remote_port: Optional[int] = None
        self.payload_type: int = 8  # 8 = PCMA, 0 = PCMU

        self._sock: Optional[socket.socket] = None
        self._rtcp_sock: Optional[socket.socket] = None
        self._tx_srtp: Optional[SrtpSession] = None
        self._rx_srtp: Optional[SrtpSession] = None
        self._stop_event = threading.Event()
        self._tx_thread: Optional[threading.Thread] = None
        self._rx_thread: Optional[threading.Thread] = None
        self._rtcp_thread: Optional[threading.Thread] = None

        self._tx_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=50)
        self._subscribers_lock = threading.Lock()
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()

        self.ptt_active = False
        self.packets_sent = 0
        self.packets_received = 0
        self.bytes_sent = 0
        self.bytes_received = 0
        self.srtp_enabled = False

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        """Suscribe una conexión WebSocket para recibir tramas PCM16 8 kHz del exterior."""
        q: asyncio.Queue = asyncio.Queue(maxsize=64)
        with self._subscribers_lock:
            self._subscribers.add((loop, q))
        return q

    def unsubscribe(self, q: asyncio.Queue):
        with self._subscribers_lock:
            self._subscribers = {(lp, sq) for lp, sq in self._subscribers if sq is not q}

    def _broadcast_pcm16(self, pcm_data: bytes):
        with self._subscribers_lock:
            subs = list(self._subscribers)
        for loop, q in subs:
            if loop.is_closed():
                continue

            def _put(target_q=q, data=pcm_data):
                try:
                    if target_q.full():
                        try:
                            target_q.get_nowait()
                        except Exception:
                            pass
                    target_q.put_nowait(data)
                except Exception:
                    pass

            try:
                loop.call_soon_threadsafe(_put)
            except Exception:
                pass

    def push_mic_pcm16(self, pcm16_bytes: bytes):
        """Encola audio del micrófono del navegador (PCM16 LE 8 kHz mono) para envío SRTP."""
        if not self.running or not pcm16_bytes:
            return
        frame_bytes = AUDIO_FRAME_SAMPLES * 2  # 320 bytes = 20 ms PCM16
        for offset in range(0, len(pcm16_bytes), frame_bytes):
            chunk = pcm16_bytes[offset:offset + frame_bytes]
            if len(chunk) < frame_bytes:
                chunk = chunk + b"\x00" * (frame_bytes - len(chunk))
            encoded = pcm16_to_pcmu(chunk) if self.payload_type == 0 else pcm16_to_pcma(chunk)
            try:
                if self._tx_queue.full():
                    self._tx_queue.get_nowait()
                self._tx_queue.put_nowait(encoded)
            except Exception:
                pass

    def clear_mic_buffer(self):
        """Limpia el búfer de micrófono al soltar el botón PTT."""
        while not self._tx_queue.empty():
            try:
                self._tx_queue.get_nowait()
            except Exception:
                break

    def start(
        self,
        remote_ip: str,
        remote_port: int,
        local_crypto_key: Optional[str] = None,
        remote_crypto_key: Optional[str] = None,
        payload_type: int = 8,
    ) -> bool:
        """Inicia los hilos TX (20 ms), RX (descifrado -> WS) y RTCP (1 s)."""
        self.stop()

        self.remote_ip = remote_ip
        self.remote_port = int(remote_port)
        self.payload_type = 0 if payload_type == 0 else 8
        self.packets_sent = 0
        self.packets_received = 0
        self.bytes_sent = 0
        self.bytes_received = 0
        self.srtp_enabled = False
        self._tx_srtp = None
        self._rx_srtp = None

        if local_crypto_key:
            try:
                self._tx_srtp = SrtpSession(local_crypto_key)
                self.srtp_enabled = True
            except Exception as e:
                logger.warning(f"No se pudo inicializar SRTP TX audio: {e}")

        if remote_crypto_key:
            try:
                self._rx_srtp = SrtpSession(remote_crypto_key)
            except Exception as e:
                logger.warning(f"No se pudo inicializar SRTP RX audio: {e}")

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", self.local_port))
        except Exception:
            sock.bind(("0.0.0.0", 0))
        sock.settimeout(0.2)
        self._sock = sock

        rtcp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rtcp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            rtcp_sock.bind(("0.0.0.0", self.local_port + 1))
        except Exception:
            rtcp_sock.bind(("0.0.0.0", 0))
        self._rtcp_sock = rtcp_sock

        self._stop_event = threading.Event()
        self.running = True
        ssrc = random.randint(0x10000000, 0xEFFFFFFF)

        self._tx_thread = threading.Thread(target=self._tx_loop, args=(ssrc,), daemon=True, name="audio_srtp_tx")
        self._rx_thread = threading.Thread(target=self._rx_loop, daemon=True, name="audio_srtp_rx")
        self._rtcp_thread = threading.Thread(target=self._rtcp_loop, args=(ssrc,), daemon=True, name="audio_srtcp")
        self._tx_thread.start()
        self._rx_thread.start()
        self._rtcp_thread.start()

        logger.info(
            f"AudioBridge activo hacia {self.remote_ip}:{self.remote_port} "
            f"(PT={self.payload_type}, SRTP TX={'OK' if self._tx_srtp else 'plain'}, "
            f"RX={'OK' if self._rx_srtp else 'off'})"
        )
        return True

    def _tx_loop(self, ssrc: int):
        seq = random.randint(1000, 50000)
        ts = random.randint(10000, 500000)
        silence = SILENCE_PCMU if self.payload_type == 0 else SILENCE_PCMA
        next_tick = time.monotonic()

        while not self._stop_event.is_set() and self._sock and self.remote_ip and self.remote_port:
            try:
                if self.ptt_active:
                    try:
                        payload = self._tx_queue.get_nowait()
                    except queue.Empty:
                        payload = silence
                else:
                    payload = silence

                rtp_hdr = struct.pack("!BBHII", 0x80, self.payload_type, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc & 0xFFFFFFFF)
                packet = rtp_hdr + payload
                if self._tx_srtp:
                    wire_packet = self._tx_srtp.protect_rtp(packet)
                else:
                    wire_packet = packet

                self._sock.sendto(wire_packet, (self.remote_ip, self.remote_port))
                self.packets_sent += 1
                self.bytes_sent += len(wire_packet)
                seq = (seq + 1) & 0xFFFF
                ts = (ts + AUDIO_FRAME_SAMPLES) & 0xFFFFFFFF
            except Exception as e:
                if self.running:
                    logger.debug(f"Aviso en audio TX SRTP: {e}")

            next_tick += AUDIO_PACKET_INTERVAL
            sleep_for = next_tick - time.monotonic()
            if sleep_for > 0:
                self._stop_event.wait(sleep_for)
            elif sleep_for < -0.2:
                next_tick = time.monotonic()

    def _rx_loop(self):
        while not self._stop_event.is_set() and self._sock:
            try:
                data, _ = self._sock.recvfrom(4096)
                if not data or len(data) < 12:
                    continue
                if self._rx_srtp:
                    plain = self._rx_srtp.unprotect_rtp(data)
                    if not plain:
                        continue
                else:
                    continue

                pt = plain[1] & 0x7F
                cc = plain[0] & 0x0F
                hdr_len = 12 + cc * 4
                if len(plain) <= hdr_len:
                    continue
                payload = plain[hdr_len:]
                self.packets_received += 1
                self.bytes_received += len(data)

                if self._subscribers:
                    pcm = pcmu_to_pcm16(payload) if pt == 0 else pcma_to_pcm16(payload)
                    self._broadcast_pcm16(pcm)
            except socket.timeout:
                continue
            except Exception as e:
                if not self.running:
                    break
                logger.debug(f"Aviso en audio RX SRTP: {e}")

    def _rtcp_loop(self, ssrc: int):
        while not self._stop_event.is_set() and self._rtcp_sock and self.remote_ip and self.remote_port:
            try:
                if self._tx_srtp:
                    rr = build_rtcp_rr(ssrc)
                    srtcp_rr = self._tx_srtp.protect_rtcp(rr)
                    self._rtcp_sock.sendto(srtcp_rr, (self.remote_ip, self.remote_port + 1))
            except Exception as e:
                if self.running:
                    logger.debug(f"Aviso enviando SRTCP audio RR: {e}")
            if self._stop_event.wait(AUDIO_RTCP_INTERVAL):
                break

    def get_stats(self) -> dict:
        with self._subscribers_lock:
            ws_clients = len(self._subscribers)
        return {
            "running": self.running,
            "srtp_enabled": self.srtp_enabled,
            "ptt_active": self.ptt_active,
            "payload_type": self.payload_type,
            "packets_sent": self.packets_sent,
            "packets_received": self.packets_received,
            "bytes_sent": self.bytes_sent,
            "bytes_received": self.bytes_received,
            "ws_clients": ws_clients,
        }

    def stop(self):
        self.running = False
        self.ptt_active = False
        self._stop_event.set()
        self.clear_mic_buffer()

        for t in (self._tx_thread, self._rx_thread, self._rtcp_thread):
            if t and t.is_alive() and threading.current_thread() != t:
                t.join(timeout=0.5)
        self._tx_thread = None
        self._rx_thread = None
        self._rtcp_thread = None

        for s in (self._sock, self._rtcp_sock):
            if s:
                try:
                    s.close()
                except Exception:
                    pass
        self._sock = None
        self._rtcp_sock = None
        self._tx_srtp = None
        self._rx_srtp = None
