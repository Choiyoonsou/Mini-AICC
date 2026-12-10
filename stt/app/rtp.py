"""ExternalMedia RTP 수신기: 소스 포트로 스트림(통화/화자)을 식별"""
import asyncio
import logging
import struct

import numpy as np

from . import metrics

log = logging.getLogger("rtp")


def parse_rtp(data: bytes):
    """RTP 헤더 파싱 -> (seq, timestamp, ssrc, payload)"""
    if len(data) < 12:
        return None
    b0, _, seq, ts, ssrc = struct.unpack("!BBHII", data[:12])
    if b0 >> 6 != 2:
        return None
    off = 12 + (b0 & 0x0F) * 4                      # CSRC
    if b0 & 0x10:                                   # header extension
        if len(data) < off + 4:
            return None
        ext_len = struct.unpack("!H", data[off + 2:off + 4])[0]
        off += 4 + ext_len * 4
    end = len(data)
    if b0 & 0x20:                                   # padding
        end -= data[-1]
    return seq, ts, ssrc, data[off:end]


class RtpReceiver(asyncio.DatagramProtocol):
    def __init__(self):
        # (PBX IP, Asterisk 송신 포트) -> Stream
        # 포트만으로 구분하면 PBX 이중화 시 pbx1/pbx2 가 같은 포트를 쓸 때 스트림이 섞인다
        self.streams = {}
        self.unknown = 0

    def register(self, src: tuple, stream):
        self.streams[src] = stream

    def unregister(self, src: tuple):
        self.streams.pop(src, None)

    def datagram_received(self, data, addr):
        stream = self.streams.get((addr[0], addr[1]))
        if stream is None:
            self.unknown += 1
            if self.unknown % 500 == 1:
                log.warning("RTP from unregistered source %s:%s", *addr)
            return
        p = parse_rtp(data)
        if p is None:
            return
        seq, _, _, payload = p
        metrics.RTP_PACKETS.inc()
        # 패킷 손실 계산 (seq 16bit wrap 고려)
        if stream.last_seq is not None:
            gap = (seq - stream.last_seq) & 0xFFFF
            if 1 < gap < 1000:
                metrics.RTP_LOST.inc(gap - 1)
                stream.lost += gap - 1
        stream.last_seq = seq
        # slin16 은 RTP 상에서 network byte order(big-endian)
        pcm = np.frombuffer(payload, dtype=">i2").astype(np.int16)
        stream.feed(pcm)
