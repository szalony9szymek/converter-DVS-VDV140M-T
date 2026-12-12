#!/usr/bin/env python3
"""Convert DVS-VDV140M-T `.media` recordings to playable QuickTime `.mov` (and optional `.wav`/`.h265`/`.mp4`).

Binary `.media` layout (reverse-engineered from DVS-VDV140M-T recordings):
- Sequence of packets, each prefixed by a 24-byte little-endian header `<IIQQ`:
    - `pkt_type` (uint32): 1 = video IDR keyframe, 0 = video inter-frame, 3 = G.711 A-law audio (8 kHz mono)
    - `payload_size` (uint32): payload byte length immediately following the header
    - `utc_ms` (uint64): wall-clock timestamp in milliseconds since Unix epoch
    - `pts_us` (uint64): presentation timestamp in microseconds
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from typing import Dict, List, Optional, Tuple
import wave

PACKET_HEADER = struct.Struct("<IIQQ")
AUDIO_SAMPLE_RATE = 8000
QT_EPOCH_OFFSET = 2082844800  # Seconds between 1904-01-01 and 1970-01-01
UNITY_MATRIX = struct.pack(">9i", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)


def _build_alaw_decode_table() -> Tuple[bytes, ...]:
    """Return a 256-entry lookup table mapping G.711 A-law bytes to 16-bit LE PCM."""
    table = []
    for a in range(256):
        x = a ^ 0x55
        sign = x & 0x80
        seg = (x & 0x70) >> 4
        data = x & 0x0F
        sample = (data << 4) + 8
        if seg > 0:
            sample = (sample + 0x100) << (seg - 1)
        if sign == 0:
            sample = -sample
        table.append(struct.pack("<h", sample))
    return tuple(table)


_ALAW_TO_PCM16 = _build_alaw_decode_table()


def decode_alaw(data: bytes) -> bytes:
    """Decode G.711 A-law bytes into signed 16-bit little-endian linear PCM."""
    return b"".join(_ALAW_TO_PCM16[b] for b in data)


@dataclass
class VideoFrame:
    is_keyframe: bool
    utc_ms: int
    pts_us: int
    annexb_nals: List[bytes]


@dataclass
class AudioChunk:
    utc_ms: int
    pts_us: int
    alaw_data: bytes


@dataclass
class HevcSpsInfo:
    width: int
    height: int
    ptl_bytes: bytes
    chroma_format_idc: int
    bit_depth_luma_minus8: int
    bit_depth_chroma_minus8: int
    max_sub_layers_minus1: int
    temporal_id_nesting_flag: int


@dataclass
class MediaStream:
    video_frames: List[VideoFrame] = field(default_factory=list)
    audio_chunks: List[AudioChunk] = field(default_factory=list)
    vps: Optional[bytes] = None
    sps: Optional[bytes] = None
    pps: Optional[bytes] = None
    other_packet_counts: Dict[int, int] = field(default_factory=dict)

    @property
    def start_utc_ms(self) -> int:
        ts = []
        if self.video_frames:
            ts.append(self.video_frames[0].utc_ms)
        if self.audio_chunks:
            ts.append(self.audio_chunks[0].utc_ms)
        return min(ts) if ts else 0


class _BitReader:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._bitpos = 0

    def read_bits(self, n: int) -> int:
        val = 0
        for _ in range(n):
            byte_idx = self._bitpos >> 3
            if byte_idx >= len(self._data):
                raise ValueError("Unexpected end of SPS bitstream")
            bit_idx = 7 - (self._bitpos & 7)
            val = (val << 1) | ((self._data[byte_idx] >> bit_idx) & 1)
            self._bitpos += 1
        return val

    def read_ue(self) -> int:
        zeros = 0
        while self.read_bits(1) == 0:
            zeros += 1
        if zeros == 0:
            return 0
        return (1 << zeros) - 1 + self.read_bits(zeros)


def _remove_emulation_prevention(nal: bytes) -> bytes:
    out = bytearray()
    i = 0
    n = len(nal)
    while i < n:
        if i + 2 < n and nal[i] == 0 and nal[i + 1] == 0 and nal[i + 2] == 3:
            out.extend((0, 0))
            i += 3
        else:
            out.append(nal[i])
            i += 1
    return bytes(out)


def parse_hevc_sps(sps_nal: bytes) -> HevcSpsInfo:
    """Parse key HEVC SPS fields required to build the ISO BMFF `hvcC` box."""
    if len(sps_nal) < 16:
        raise ValueError("HEVC SPS NAL unit is too short")
    rbsp = _remove_emulation_prevention(sps_nal[2:])
    br = _BitReader(rbsp)
    br.read_bits(4)  # sps_video_parameter_set_id
    max_sub_layers_minus1 = br.read_bits(3)
    temporal_id_nesting_flag = br.read_bits(1)
    ptl_bytes = bytes(br.read_bits(8) for _ in range(12))

    if max_sub_layers_minus1 > 0:
        sub_flags = [(br.read_bits(1), br.read_bits(1)) for _ in range(max_sub_layers_minus1)]
        for _ in range(max_sub_layers_minus1, 8):
            br.read_bits(2)
        for has_profile, has_level in sub_flags:
            if has_profile:
                br.read_bits(88)
            if has_level:
                br.read_bits(8)

    br.read_ue()  # sps_seq_parameter_set_id
    chroma_format_idc = br.read_ue()
    if chroma_format_idc == 3:
        br.read_bits(1)  # separate_colour_plane_flag
    width = br.read_ue()
    height = br.read_ue()

    if br.read_bits(1):  # conformance_window_flag
        left = br.read_ue()
        right = br.read_ue()
        top = br.read_ue()
        bottom = br.read_ue()
        sub_width_c = 2 if chroma_format_idc in (1, 2) else 1
        sub_height_c = 2 if chroma_format_idc == 1 else 1
        width -= sub_width_c * (left + right)
        height -= sub_height_c * (top + bottom)

    bit_depth_luma_minus8 = br.read_ue()
    bit_depth_chroma_minus8 = br.read_ue()
    return HevcSpsInfo(
        width=width,
        height=height,
        ptl_bytes=ptl_bytes,
        chroma_format_idc=chroma_format_idc,
        bit_depth_luma_minus8=bit_depth_luma_minus8,
        bit_depth_chroma_minus8=bit_depth_chroma_minus8,
        max_sub_layers_minus1=max_sub_layers_minus1,
        temporal_id_nesting_flag=temporal_id_nesting_flag,
    )


def split_annexb_nals(data: bytes) -> List[bytes]:
    """Split an Annex B byte stream (3- or 4-byte start codes) into raw NAL units."""
    n = len(data)
    starts: List[Tuple[int, int]] = []
    i = 0
    while i < n - 2:
        if data[i] == 0 and data[i + 1] == 0:
            if data[i + 2] == 1:
                starts.append((i, i + 3))
                i += 3
                continue
            if i + 3 < n and data[i + 2] == 0 and data[i + 3] == 1:
                starts.append((i, i + 4))
                i += 4
                continue
        i += 1

    if not starts:
        return [data] if data else []

    nals = []
    for idx, (_, nal_start) in enumerate(starts):
        nal_end = starts[idx + 1][0] if idx + 1 < len(starts) else n
        if nal_end > nal_start:
            nals.append(data[nal_start:nal_end])
    return nals


def parse_media_file(path: Path) -> MediaStream:
    """Parse a `.media` file into video frames and audio chunks."""
    raw = path.read_bytes()
    stream = MediaStream()
    pos = 0
    total = len(raw)

    while pos + PACKET_HEADER.size <= total:
        pkt_type, payload_size, utc_ms, pts_us = PACKET_HEADER.unpack_from(raw, pos)
        payload_start = pos + PACKET_HEADER.size
        payload_end = payload_start + payload_size
        if payload_end > total:
            print(
                f"Warning: {path.name} truncated at byte {pos} "
                f"(needed {payload_size} bytes, {total - payload_start} available)",
                file=sys.stderr,
            )
            break

        payload = raw[payload_start:payload_end]
        if pkt_type in (0, 1):
            nals = split_annexb_nals(payload)
            for nal in nals:
                nal_type = (nal[0] >> 1) & 0x3F
                if nal_type == 32 and stream.vps is None:
                    stream.vps = nal
                elif nal_type == 33 and stream.sps is None:
                    stream.sps = nal
                elif nal_type == 34 and stream.pps is None:
                    stream.pps = nal
            stream.video_frames.append(
                VideoFrame(
                    is_keyframe=(pkt_type == 1),
                    utc_ms=utc_ms,
                    pts_us=pts_us,
                    annexb_nals=nals,
                )
            )
        elif pkt_type == 3:
            stream.audio_chunks.append(
                AudioChunk(utc_ms=utc_ms, pts_us=pts_us, alaw_data=payload)
            )
        else:
            stream.other_packet_counts[pkt_type] = stream.other_packet_counts.get(pkt_type, 0) + 1

        pos = payload_end

    if pos != total:
        print(
            f"Warning: {path.name} has {total - pos} trailing bytes ignored",
            file=sys.stderr,
        )
    return stream


def merge_streams(streams: List[MediaStream]) -> MediaStream:
    """Merge multiple chronological MediaStreams into one continuous MediaStream."""
    if not streams:
        raise ValueError("No streams to merge")
    if len(streams) == 1:
        return streams[0]

    merged = MediaStream()
    v_offset_us = 0
    a_offset_us = 0
    prev_v_end_us: Optional[int] = None
    prev_a_end_us: Optional[int] = None

    for s in streams:
        if merged.vps is None and s.vps is not None:
            merged.vps = s.vps
        if merged.sps is None and s.sps is not None:
            merged.sps = s.sps
        if merged.pps is None and s.pps is not None:
            merged.pps = s.pps
        for k, v in s.other_packet_counts.items():
            merged.other_packet_counts[k] = merged.other_packet_counts.get(k, 0) + v

        if s.video_frames:
            first_v = s.video_frames[0].pts_us
            if prev_v_end_us is not None:
                gap = first_v - prev_v_end_us
                # Keep exact PTS when chunks are contiguous (within 0.5s), otherwise stitch seamlessly
                if gap < -1000 or gap > 500_000:
                    v_offset_us = prev_v_end_us - first_v
                else:
                    v_offset_us = 0

            v_deltas = [
                s.video_frames[i + 1].pts_us - s.video_frames[i].pts_us
                for i in range(len(s.video_frames) - 1)
                if s.video_frames[i + 1].pts_us > s.video_frames[i].pts_us
            ]
            avg_v_delta = round(sum(v_deltas) / len(v_deltas)) if v_deltas else 66667

            for vf in s.video_frames:
                merged.video_frames.append(
                    VideoFrame(
                        is_keyframe=vf.is_keyframe,
                        utc_ms=vf.utc_ms,
                        pts_us=vf.pts_us + v_offset_us,
                        annexb_nals=vf.annexb_nals,
                    )
                )
            prev_v_end_us = merged.video_frames[-1].pts_us + avg_v_delta

        if s.audio_chunks:
            first_a = s.audio_chunks[0].pts_us
            if prev_a_end_us is not None:
                gap = first_a - prev_a_end_us
                if gap < -1000 or gap > 500_000:
                    a_offset_us = prev_a_end_us - first_a
                else:
                    a_offset_us = 0

            for ac in s.audio_chunks:
                merged.audio_chunks.append(
                    AudioChunk(
                        utc_ms=ac.utc_ms,
                        pts_us=ac.pts_us + a_offset_us,
                        alaw_data=ac.alaw_data,
                    )
                )
            last_dur_us = round(len(s.audio_chunks[-1].alaw_data) * 1_000_000 / AUDIO_SAMPLE_RATE)
            prev_a_end_us = merged.audio_chunks[-1].pts_us + last_dur_us

    return merged


def _box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), box_type) + payload


def _fullbox(box_type: bytes, version: int, flags: int, payload: bytes) -> bytes:
    return _box(box_type, struct.pack(">I", (version << 24) | flags) + payload)


def _rle_stts(deltas: List[int]) -> bytes:
    runs: List[List[int]] = []
    for d in deltas:
        if runs and runs[-1][1] == d:
            runs[-1][0] += 1
        else:
            runs.append([1, d])
    return _fullbox(
        b"stts",
        0,
        0,
        struct.pack(">I", len(runs)) + b"".join(struct.pack(">II", c, d) for c, d in runs),
    )


def _chunk_offset_box(offsets: List[int]) -> bytes:
    if offsets and max(offsets) > 0xFFFFFFFF:
        return _fullbox(
            b"co64",
            0,
            0,
            struct.pack(">I", len(offsets)) + b"".join(struct.pack(">Q", o) for o in offsets),
        )
    return _fullbox(
        b"stco",
        0,
        0,
        struct.pack(">I", len(offsets)) + b"".join(struct.pack(">I", o) for o in offsets),
    )


def _build_hvcc_box(vps: bytes, sps: bytes, pps: bytes, info: HevcSpsInfo) -> bytes:
    cfg = bytearray()
    cfg.append(1)  # configurationVersion
    cfg.append(info.ptl_bytes[0])
    cfg.extend(info.ptl_bytes[1:11])
    cfg.append(info.ptl_bytes[11])
    cfg.extend(struct.pack(">H", 0xF000))  # min_spatial_segmentation_idc
    cfg.append(0xFC)  # parallelismType
    cfg.append(0xFC | (info.chroma_format_idc & 0x03))
    cfg.append(0xF8 | (info.bit_depth_luma_minus8 & 0x07))
    cfg.append(0xF8 | (info.bit_depth_chroma_minus8 & 0x07))
    cfg.extend(struct.pack(">H", 0))  # avgFrameRate (unspecified)
    num_tl = (info.max_sub_layers_minus1 + 1) & 0x07
    tid_nest = (info.temporal_id_nesting_flag & 1) << 2
    cfg.append((num_tl << 3) | tid_nest | 3)  # lengthSizeMinusOne = 3 (4-byte NAL length)

    arrays = ((32, vps), (33, sps), (34, pps))
    cfg.append(len(arrays))
    for ntype, nal in arrays:
        cfg.append(0x80 | (ntype & 0x3F))  # array_completeness = 1
        cfg.extend(struct.pack(">HH", 1, len(nal)))
        cfg.extend(nal)
    return _box(b"hvcC", bytes(cfg))


def _build_edts(delay_ms: int, media_dur_ms: int) -> bytes:
    entries = []
    if delay_ms > 0:
        entries.append((delay_ms, -1, 0x00010000))
    entries.append((media_dur_ms, 0, 0x00010000))
    return _box(
        b"edts",
        _fullbox(
            b"elst",
            0,
            0,
            struct.pack(">I", len(entries))
            + b"".join(struct.pack(">IiI", d, m, r) for d, m, r in entries),
        ),
    )


def write_mov(stream: MediaStream, out_path: Path) -> None:
    """Write a standard QuickTime `.mov` file (HEVC `hvc1` video + 16-bit PCM `sowt` audio)."""
    if not stream.video_frames and not stream.audio_chunks:
        raise ValueError("Media stream contains neither video nor audio packets")

    has_video = bool(stream.video_frames)
    has_audio = bool(stream.audio_chunks)

    if has_video and (stream.vps is None or stream.sps is None or stream.pps is None):
        raise ValueError("Missing HEVC VPS/SPS/PPS parameter sets in video stream")

    ftyp = _box(b"ftyp", b"qt  " + struct.pack(">I", 0x20050300) + b"qt  ")
    mdat_payload_start = len(ftyp) + 8
    mdat_data = bytearray()

    qt_ctime = (stream.start_utc_ms // 1000 + QT_EPOCH_OFFSET) if stream.start_utc_ms else 0
    movie_ts = 1000

    # Timeline origin across tracks
    t0_candidates = []
    if has_video:
        t0_candidates.append(stream.video_frames[0].pts_us)
    if has_audio:
        t0_candidates.append(stream.audio_chunks[0].pts_us)
    t0_us = min(t0_candidates)

    dref = _fullbox(b"dref", 0, 0, struct.pack(">I", 1) + _fullbox(b"url ", 0, 1, b""))
    dinf = _box(b"dinf", dref)

    tracks: List[bytes] = []
    track_durations_ms: List[int] = []
    next_track_id = 1

    if has_video:
        assert stream.vps and stream.sps and stream.pps
        sps_info = parse_hevc_sps(stream.sps)
        w, h = sps_info.width, sps_info.height

        v_offsets: List[int] = []
        v_sizes: List[int] = []
        sync_samples: List[int] = []

        for idx, vf in enumerate(stream.video_frames):
            # Parameter sets live in hvcC for hvc1; strip them from sample payload
            sample_nals = [
                nal for nal in vf.annexb_nals if ((nal[0] >> 1) & 0x3F) not in (32, 33, 34)
            ]
            hvcc_sample = b"".join(struct.pack(">I", len(nal)) + nal for nal in sample_nals)
            v_offsets.append(mdat_payload_start + len(mdat_data))
            v_sizes.append(len(hvcc_sample))
            mdat_data.extend(hvcc_sample)
            if vf.is_keyframe:
                sync_samples.append(idx + 1)

        v_deltas = [
            max(1, stream.video_frames[i + 1].pts_us - stream.video_frames[i].pts_us)
            for i in range(len(stream.video_frames) - 1)
        ]
        last_v_delta = round(sum(v_deltas) / len(v_deltas)) if v_deltas else 66667
        v_deltas.append(last_v_delta)
        v_dur_us = sum(v_deltas)
        v_dur_ms = round(v_dur_us / 1000)
        v_delay_ms = round((stream.video_frames[0].pts_us - t0_us) / 1000)
        track_durations_ms.append(v_delay_ms + v_dur_ms)

        v_tkhd = _fullbox(
            b"tkhd",
            0,
            0x0F,
            struct.pack(
                ">IIIIIIIhhHH36sII",
                qt_ctime,
                qt_ctime,
                next_track_id,
                0,
                v_delay_ms + v_dur_ms,
                0,
                0,
                0,
                0,
                0,
                0,
                UNITY_MATRIX,
                w << 16,
                h << 16,
            ),
        )
        next_track_id += 1

        v_edts = _build_edts(v_delay_ms, v_dur_ms) if v_delay_ms > 0 else b""
        v_mdhd = _fullbox(
            b"mdhd", 0, 0, struct.pack(">IIIIHH", qt_ctime, qt_ctime, 1_000_000, v_dur_us, 0x55C4, 0)
        )
        v_hdlr = _fullbox(
            b"hdlr",
            0,
            0,
            struct.pack(">4s4sIII", b"mhlr", b"vide", 0, 0, 0) + b"\x0cVideoHandler\x00",
        )
        v_vmhd = _fullbox(b"vmhd", 0, 1, struct.pack(">HHHH", 0, 0, 0, 0))

        hvcc = _build_hvcc_box(stream.vps, stream.sps, stream.pps, sps_info)
        hvc1_entry = struct.pack(
            ">6sH16sHHIIIH32sHh",
            b"\x00" * 6,
            1,
            b"\x00" * 16,
            w,
            h,
            0x00480000,
            0x00480000,
            0,
            1,
            b"\x00" * 32,
            24,
            -1,
        )
        hvc1 = _box(b"hvc1", hvc1_entry + hvcc)
        v_stsd = _fullbox(b"stsd", 0, 0, struct.pack(">I", 1) + hvc1)
        v_stts = _rle_stts(v_deltas)
        v_stss = _fullbox(
            b"stss",
            0,
            0,
            struct.pack(">I", len(sync_samples))
            + b"".join(struct.pack(">I", s) for s in sync_samples),
        )
        v_stsc = _fullbox(b"stsc", 0, 0, struct.pack(">IIII", 1, 1, 1, 1))
        v_stsz = _fullbox(
            b"stsz",
            0,
            0,
            struct.pack(">II", 0, len(v_sizes)) + b"".join(struct.pack(">I", s) for s in v_sizes),
        )
        v_stco = _chunk_offset_box(v_offsets)
        v_stbl = _box(b"stbl", v_stsd + v_stts + v_stss + v_stsc + v_stsz + v_stco)
        v_minf = _box(b"minf", v_vmhd + dinf + v_stbl)
        v_mdia = _box(b"mdia", v_mdhd + v_hdlr + v_minf)
        tracks.append(_box(b"trak", v_tkhd + v_edts + v_mdia))

    if has_audio:
        a_offsets: List[int] = []
        a_counts: List[int] = []

        for ac in stream.audio_chunks:
            pcm = decode_alaw(ac.alaw_data)
            a_offsets.append(mdat_payload_start + len(mdat_data))
            a_counts.append(len(ac.alaw_data))
            mdat_data.extend(pcm)

        a_total_samples = sum(a_counts)
        a_dur_ms = round(a_total_samples * 1000 / AUDIO_SAMPLE_RATE)
        a_delay_ms = round((stream.audio_chunks[0].pts_us - t0_us) / 1000)
        track_durations_ms.append(a_delay_ms + a_dur_ms)

        a_tkhd = _fullbox(
            b"tkhd",
            0,
            0x0F,
            struct.pack(
                ">IIIIIIIhhHH36sII",
                qt_ctime,
                qt_ctime,
                next_track_id,
                0,
                a_delay_ms + a_dur_ms,
                0,
                0,
                0,
                0,
                0x0100,
                0,
                UNITY_MATRIX,
                0,
                0,
            ),
        )
        next_track_id += 1

        a_edts = _build_edts(a_delay_ms, a_dur_ms) if a_delay_ms > 0 else b""
        a_mdhd = _fullbox(
            b"mdhd",
            0,
            0,
            struct.pack(">IIIIHH", qt_ctime, qt_ctime, AUDIO_SAMPLE_RATE, a_total_samples, 0x55C4, 0),
        )
        a_hdlr = _fullbox(
            b"hdlr",
            0,
            0,
            struct.pack(">4s4sIII", b"mhlr", b"soun", 0, 0, 0) + b"\x0cSoundHandler\x00",
        )
        a_smhd = _fullbox(b"smhd", 0, 0, struct.pack(">HH", 0, 0))
        sowt_entry = struct.pack(
            ">6sHHHIHHhHIIIII",
            b"\x00" * 6,
            1,
            1,
            0,
            0,
            1,
            16,
            0,
            0,
            AUDIO_SAMPLE_RATE << 16,
            1,
            2,
            2,
            2,
        )
        sowt = _box(b"sowt", sowt_entry)
        a_stsd = _fullbox(b"stsd", 0, 0, struct.pack(">I", 1) + sowt)
        a_stts = _fullbox(b"stts", 0, 0, struct.pack(">III", 1, a_total_samples, 1))

        stsc_entries: List[Tuple[int, int, int]] = []
        for idx, cnt in enumerate(a_counts):
            if not stsc_entries or stsc_entries[-1][1] != cnt:
                stsc_entries.append((idx + 1, cnt, 1))
        a_stsc = _fullbox(
            b"stsc",
            0,
            0,
            struct.pack(">I", len(stsc_entries))
            + b"".join(struct.pack(">III", fc, spc, sdi) for fc, spc, sdi in stsc_entries),
        )
        a_stsz = _fullbox(b"stsz", 0, 0, struct.pack(">II", 2, a_total_samples))
        a_stco = _chunk_offset_box(a_offsets)
        a_stbl = _box(b"stbl", a_stsd + a_stts + a_stsc + a_stsz + a_stco)
        a_minf = _box(b"minf", a_smhd + dinf + a_stbl)
        a_mdia = _box(b"mdia", a_mdhd + a_hdlr + a_minf)
        tracks.append(_box(b"trak", a_tkhd + a_edts + a_mdia))

    movie_dur_ms = max(track_durations_ms)
    mvhd = _fullbox(
        b"mvhd",
        0,
        0,
        struct.pack(
            ">IIIIIhHII36s24sI",
            qt_ctime,
            qt_ctime,
            movie_ts,
            movie_dur_ms,
            0x00010000,
            0x0100,
            0,
            0,
            0,
            UNITY_MATRIX,
            b"\x00" * 24,
            next_track_id,
        ),
    )

    if len(mdat_data) + 8 > 0xFFFFFFFF:
        mdat = struct.pack(">I4sQ", 1, b"mdat", 16 + len(mdat_data)) + bytes(mdat_data)
    else:
        mdat = _box(b"mdat", bytes(mdat_data))

    moov = _box(b"moov", mvhd + b"".join(tracks))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as f:
        f.write(ftyp)
        f.write(mdat)
        f.write(moov)


def write_wav(stream: MediaStream, out_path: Path) -> None:
    """Write decoded 8 kHz 16-bit mono PCM audio to a `.wav` file."""
    if not stream.audio_chunks:
        raise ValueError("Media stream contains no audio packets")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(AUDIO_SAMPLE_RATE)
        for chunk in stream.audio_chunks:
            wf.writeframes(decode_alaw(chunk.alaw_data))


def write_h265(stream: MediaStream, out_path: Path) -> None:
    """Write raw Annex B HEVC elementary video bitstream to `.h265`."""
    if not stream.video_frames:
        raise ValueError("Media stream contains no video packets")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as f:
        for vf in stream.video_frames:
            for nal in vf.annexb_nals:
                f.write(b"\x00\x00\x00\x01")
                f.write(nal)


def remux_mov_to_mp4(mov_path: Path, mp4_path: Path) -> None:
    """Remux a `.mov` to `.mp4` using ffmpeg (copying HEVC video, encoding audio to AAC)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "ffmpeg is required for --format mp4 (install via `brew install ffmpeg`), "
            "or use the default `--format mov` which works without ffmpeg."
        )
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(mov_path),
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-movflags",
        "+faststart",
        str(mp4_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed:\n{res.stderr}")


def convert_stream(stream: MediaStream, base_out: Path, fmt: str) -> List[Path]:
    """Export a parsed MediaStream to the requested output format(s)."""
    written: List[Path] = []
    if fmt in ("mov", "all"):
        p = base_out.with_suffix(".mov")
        write_mov(stream, p)
        written.append(p)
    if fmt in ("wav", "all") and stream.audio_chunks:
        p = base_out.with_suffix(".wav")
        write_wav(stream, p)
        written.append(p)
    if fmt in ("h265", "all") and stream.video_frames:
        p = base_out.with_suffix(".h265")
        write_h265(stream, p)
        written.append(p)
    if fmt == "mp4":
        tmp_mov = base_out.with_suffix(".tmp.mov")
        p = base_out.with_suffix(".mp4")
        try:
            write_mov(stream, tmp_mov)
            remux_mov_to_mp4(tmp_mov, p)
        finally:
            if tmp_mov.exists():
                tmp_mov.unlink()
        written.append(p)
    return written


def _collect_inputs(inputs: List[str]) -> List[Path]:
    if not inputs:
        return sorted(Path.cwd().glob("*.media"))
    files: List[Path] = []
    for raw in inputs:
        p = Path(raw)
        if p.is_dir():
            files.extend(sorted(p.glob("*.media")))
        elif p.is_file():
            files.append(p)
        else:
            raise FileNotFoundError(f"Input path not found: {raw}")
    return files


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert DVS-VDV140M-T `.media` files into playable `.mov` (and optional `.wav`/`.h265`/`.mp4`)."
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        help="Input `.media` file(s) or directory (defaults to all `*.media` in current directory).",
    )
    parser.add_argument(
        "-f",
        "--format",
        choices=("mov", "mp4", "wav", "h265", "all"),
        default="mov",
        help="Output format (default: mov — pure Python, plays natively in QuickTime/VLC).",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=None,
        help="Directory for converted files (defaults to each input file's directory).",
    )
    parser.add_argument(
        "--merge",
        action="store_true",
        help="Merge all input `.media` files chronologically into a single output file.",
    )
    parser.add_argument(
        "--merge-name",
        default="merged",
        help="Base filename (without extension) when using --merge (default: merged).",
    )
    args = parser.parse_args(argv)

    try:
        files = _collect_inputs(args.inputs)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if not files:
        print("No `.media` files found.", file=sys.stderr)
        return 1

    if args.merge:
        streams = [parse_media_file(p) for p in files]
        merged = merge_streams(streams)
        out_dir = args.output_dir if args.output_dir else files[0].parent
        base_out = out_dir / args.merge_name
        written = convert_stream(merged, base_out, args.format)
        print(
            f"Merged {len(files)} files ({len(merged.video_frames)} video frames, "
            f"{len(merged.audio_chunks)} audio chunks) -> {', '.join(str(p) for p in written)}"
        )
        return 0

    for media_path in files:
        stream = parse_media_file(media_path)
        out_dir = args.output_dir if args.output_dir else media_path.parent
        base_out = out_dir / media_path.stem
        written = convert_stream(stream, base_out, args.format)
        print(
            f"Converted {media_path.name} ({len(stream.video_frames)} video frames, "
            f"{len(stream.audio_chunks)} audio chunks) -> {', '.join(p.name for p in written)}"
        )
        if stream.other_packet_counts:
            print(f"  Skipped unknown packet types: {stream.other_packet_counts}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
