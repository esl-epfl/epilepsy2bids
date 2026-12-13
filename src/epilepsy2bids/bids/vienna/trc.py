"""Micromed (.TRC) EEG reader for the Vienna dataset using neo.io.MicromedIO."""

import datetime
import inspect
import warnings
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pyedflib
import resampy
from neo.io import MicromedIO

from ...eeg import Eeg

# EDF/EDF+ valid date range is 1985-2084; anonymized Vienna TRC files may omit
# recording date metadata or store sentinel years (e.g. 1900).
DEFAULT_START_DATETIME = datetime.datetime(2000, 1, 1, 0, 0, 0)

_UNIT_TO_UV_SCALE = {
    "nv": 1e-3,
    "uv": 1.0,
    "mv": 1e3,
    "v": 1e6,
}


def _supports_stream_index(reader: MicromedIO) -> bool:
    """Return True for Neo >= 0.10 readers that expose signal_streams / stream_index."""
    header = getattr(reader, "header", None)
    if isinstance(header, dict) and "signal_streams" in header:
        return True
    sig = inspect.signature(reader.get_analogsignal_chunk)
    return "stream_index" in sig.parameters


def get_signal_sampling_rate(reader: MicromedIO) -> float:
    """Version-safe wrapper around reader.get_signal_sampling_rate (Neo 0.9-0.14+)."""
    if _supports_stream_index(reader):
        return float(reader.get_signal_sampling_rate(stream_index=0))
    return float(reader.get_signal_sampling_rate())


def get_signal_size(reader: MicromedIO, seg_index: int = 0) -> int:
    """Version-safe wrapper around reader.get_signal_size (Neo 0.9-0.14+)."""
    if _supports_stream_index(reader):
        return int(reader.get_signal_size(block_index=0, seg_index=seg_index, stream_index=0))
    return int(reader.get_signal_size(block_index=0, seg_index=seg_index))


def extract_rec_datetime(
    reader: MicromedIO,
    seg_index: int = 0,
    default: datetime.datetime = DEFAULT_START_DATETIME,
) -> datetime.datetime:
    """Safely extract segment start datetime from MicromedIO, falling back to an anonymized EDF-safe default."""
    rec_dt: datetime.datetime | None = None
    raw_ann = getattr(reader, "raw_annotations", None)
    if isinstance(raw_ann, dict):
        blocks = raw_ann.get("blocks")
        if isinstance(blocks, list) and len(blocks) > 0 and isinstance(blocks[0], dict):
            candidate = blocks[0].get("rec_datetime")
            if isinstance(candidate, datetime.datetime):
                rec_dt = candidate
            else:
                segments = blocks[0].get("segments")
                if (
                    isinstance(segments, list)
                    and seg_index < len(segments)
                    and isinstance(segments[seg_index], dict)
                ):
                    seg_candidate = segments[seg_index].get("rec_datetime")
                    if isinstance(seg_candidate, datetime.datetime):
                        rec_dt = seg_candidate

    if rec_dt is None or not (1985 <= rec_dt.year <= 2084):
        rec_dt = default

    try:
        seg_t_start = float(reader.segment_t_start(block_index=0, seg_index=seg_index))
    except Exception:
        seg_t_start = 0.0

    return rec_dt + datetime.timedelta(seconds=seg_t_start)


def _unit_scale_to_uv(unit: str) -> float:
    """Return multiplicative scale factor to convert a Neo channel unit string to uV."""
    normalized = str(unit).strip().lower()
    return _UNIT_TO_UV_SCALE.get(normalized, 1.0)


def _resolve_electrode_channels(
    all_channels: Sequence[str],
    electrodes: Sequence[str] | None,
    trc_file: str | Path,
) -> tuple[list[int | None], list[str]]:
    """Map requested electrode names to channel indices in a TRC file.

    Returns:
        channel_indices: List of TRC channel indices (or None if missing) in requested order.
        channel_names: List of matched channel names (or requested name if missing).
    """
    if electrodes is None:
        return list(range(len(all_channels))), list(all_channels)

    channel_indices: list[int | None] = []
    channel_names: list[str] = []
    for electrode in electrodes:
        try:
            idx = Eeg._findChannelIndex(all_channels, electrode, Eeg.Montage.UNIPOLAR)
            channel_indices.append(idx)
            channel_names.append(all_channels[idx])
        except ValueError:
            warnings.warn(
                f"Missing electrode {electrode} in file {trc_file}; replacing with zeros.",
                stacklevel=2,
            )
            channel_indices.append(None)
            channel_names.append(electrode)

    return channel_indices, channel_names


def _read_scaled_chunk(
    reader: MicromedIO,
    seg_index: int,
    i_start: int,
    i_stop: int,
    channel_indexes: list[int],
    use_stream_index: bool,
) -> np.ndarray:
    """Read and rescale a chunk of raw Micromed samples into float64."""
    if use_stream_index:
        raw_chunk = reader.get_analogsignal_chunk(
            block_index=0,
            seg_index=seg_index,
            i_start=i_start,
            i_stop=i_stop,
            stream_index=0,
            channel_indexes=channel_indexes,
        )
        return reader.rescale_signal_raw_to_float(
            raw_chunk,
            dtype="float64",
            stream_index=0,
            channel_indexes=channel_indexes,
        )

    raw_chunk = reader.get_analogsignal_chunk(
        block_index=0,
        seg_index=seg_index,
        i_start=i_start,
        i_stop=i_stop,
        channel_indexes=channel_indexes,
    )
    return reader.rescale_signal_raw_to_float(
        raw_chunk,
        dtype="float64",
        channel_indexes=channel_indexes,
    )


def _read_and_resample_segment(
    reader: MicromedIO,
    seg_index: int,
    found_indices: list[int],
    unit_scales: np.ndarray,
    src_fs: float,
    target_fs: int | None,
    chunk_duration_s: float,
) -> np.ndarray:
    """Read selected channels from a Micromed segment and optionally resample in chunks.

    Chunked reading with overlap-trimming keeps memory bounded on large (0.4-1.9 GB)
    2048 Hz TRC files while avoiding resampling edge artifacts at chunk boundaries.

    Returns:
        np.ndarray of shape (len(found_indices), n_out_samples) in uV.
    """
    n_samples = get_signal_size(reader, seg_index=seg_index)
    if n_samples == 0 or len(found_indices) == 0:
        return np.zeros((len(found_indices), 0), dtype=np.float64)

    use_stream_index = _supports_stream_index(reader)
    do_resample = target_fs is not None and not np.isclose(src_fs, float(target_fs))
    chunk_samples = max(1, int(round(chunk_duration_s * src_fs)))

    # Single-pass path when recording fits in one chunk or no resampling is requested
    if not do_resample or n_samples <= chunk_samples:
        phys = _read_scaled_chunk(
            reader,
            seg_index=seg_index,
            i_start=0,
            i_stop=n_samples,
            channel_indexes=found_indices,
            use_stream_index=use_stream_index,
        )
        data = phys.T * unit_scales[:, np.newaxis]
        if do_resample:
            data = resampy.resample(data, src_fs, target_fs, axis=-1)
        return data

    # Chunked read + overlap-trimmed resample for large recordings
    ratio = float(target_fs) / src_fs
    expected_out_samples = int(round(n_samples * ratio))
    overlap_samples = min(int(round(1.0 * src_fs)), chunk_samples // 4)

    output = np.empty((len(found_indices), expected_out_samples), dtype=np.float64)
    out_cursor = 0

    for start in range(0, n_samples, chunk_samples):
        stop = min(start + chunk_samples, n_samples)
        read_start = max(0, start - overlap_samples)
        read_stop = min(n_samples, stop + overlap_samples)

        phys = _read_scaled_chunk(
            reader,
            seg_index=seg_index,
            i_start=read_start,
            i_stop=read_stop,
            channel_indexes=found_indices,
            use_stream_index=use_stream_index,
        )
        chunk_data = phys.T * unit_scales[:, np.newaxis]
        resampled = resampy.resample(chunk_data, src_fs, target_fs, axis=-1)

        trim_left = int(round((start - read_start) * ratio))
        if stop == n_samples:
            chunk_out_len = expected_out_samples - out_cursor
        else:
            chunk_out_len = int(round((stop - start) * ratio))
        trim_right = trim_left + chunk_out_len

        segment_slice = resampled[:, trim_left:trim_right]
        actual_len = segment_slice.shape[1]
        output[:, out_cursor : out_cursor + actual_len] = segment_slice
        out_cursor += actual_len

    return output[:, :out_cursor]


def load_trc_segments(
    trc_file: str | Path,
    electrodes: Sequence[str] | None = Eeg.ELECTRODES_10_20,
    target_fs: int | None = 256,
    chunk_duration_s: float = 300.0,
    reader: MicromedIO | None = None,
) -> list[Eeg]:
    """Load EEG segments from a Micromed .TRC file using neo.io.MicromedIO.

    Args:
        trc_file: Path to the Micromed .TRC file.
        electrodes: Ordered list of unipolar electrode names to extract.
            Defaults to the 19 standard 10-20 electrodes (Eeg.ELECTRODES_10_20).
            If None, all channels in the TRC file are loaded.
        target_fs: Target sampling frequency in Hz for chunked downsampling.
            Defaults to 256 Hz. Pass None to keep the native sampling rate.
        chunk_duration_s: Chunk size in seconds used when downsampling large files.
        reader: Optional pre-initialized MicromedIO reader for trc_file.

    Returns:
        List of Eeg instances (one per Micromed segment), in microvolts (uV).
    """
    trc_path = Path(trc_file)
    if reader is None:
        reader = MicromedIO(filename=str(trc_path))

    sig_channels = reader.header["signal_channels"]
    all_channels = [str(name) for name in sig_channels["name"]]
    src_fs = get_signal_sampling_rate(reader)
    out_fs = int(round(target_fs if target_fs is not None else src_fs))

    channel_indices, channel_names = _resolve_electrode_channels(
        all_channels, electrodes, trc_path
    )
    found_positions = [pos for pos, idx in enumerate(channel_indices) if idx is not None]
    found_indices = [channel_indices[pos] for pos in found_positions]

    if len(found_indices) == 0:
        return []

    unit_scales = np.array(
        [_unit_scale_to_uv(sig_channels["units"][idx]) for idx in found_indices],
        dtype=np.float64,
    )

    nb_segments = int(reader.header["nb_segment"][0])

    segments: list[Eeg] = []
    for seg_index in range(nb_segments):
        found_data = _read_and_resample_segment(
            reader=reader,
            seg_index=seg_index,
            found_indices=found_indices,
            unit_scales=unit_scales,
            src_fs=src_fs,
            target_fs=target_fs,
            chunk_duration_s=chunk_duration_s,
        )

        # Assemble full channel array, filling any missing electrodes with zeros
        n_out_samples = found_data.shape[1]
        if len(found_positions) == len(channel_names):
            data = found_data
        else:
            data = np.zeros((len(channel_names), n_out_samples), dtype=np.float64)
            for src_row, dst_row in enumerate(found_positions):
                data[dst_row] = found_data[src_row]

        seg_start_dt = extract_rec_datetime(reader, seg_index=seg_index)
        file_header = pyedflib.highlevel.make_header(
            startdate=seg_start_dt,
            equipment="Micromed",
        )
        signal_header = Eeg.DEFAULT_SIGNAL_HEADER.copy()
        signal_header["dimension"] = "uV"
        signal_header["sample_frequency"] = out_fs

        eeg = Eeg(
            data=data,
            channels=list(channel_names),
            fs=out_fs,
            montage=Eeg.Montage.UNIPOLAR,
            signalHeader=signal_header,
            fileHeader=file_header,
        )
        segments.append(eeg)

    return segments
