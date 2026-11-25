"""Load seizure annotations embedded in Vienna Micromed (.TRC) recordings or an optional external table."""

import inspect
import re
from collections.abc import Sequence
from pathlib import Path

import pandas as pd
from neo.io import MicromedIO

from ..annotations import Annotation, Annotations, EventType, SeizureType
from ..bids.vienna.trc import (
    extract_rec_datetime,
    get_signal_sampling_rate,
    get_signal_size,
)

# Patterns for German & English clinical seizure notes in Micromed TRC files.
_NEGATION_RE = re.compile(
    r"\b(kein(?:e[nr]?)?|nicht|no|non[- ]?epilep|pnes|pseudo[- ]?anfall)\b",
    re.IGNORECASE,
)
_SEIZURE_START_RE = re.compile(
    r"\b(anfalls?beginn|anfall\b|eeg[- ]?anfall|seizure|sz\b|iktal|ictal)",
    re.IGNORECASE,
)
_SEIZURE_END_RE = re.compile(
    r"\b(anfalls?ende|anfall\b.*\bende|ende\b|sz\s*end|seizure\s*end|post[- ]?iktal|post[- ]?ictal)\b",
    re.IGNORECASE,
)
_SUBCLINICAL_RE = re.compile(
    r"\bsubklin(?:isch|\.)?\b",
    re.IGNORECASE,
)

_FILE_COLUMNS = ("file", "filename", "trc_file", "recording", "eeg_file")
_ONSET_COLUMNS = ("onset", "start", "start_time", "seizure_start", "onset_s")
_DURATION_COLUMNS = ("duration", "duration_s", "seizure_duration")
_END_COLUMNS = ("end", "stop", "end_time", "stop_time", "seizure_end", "offset")
_TYPE_COLUMNS = ("eventtype", "event_type", "seizure_type", "label", "type")
_CONF_COLUMNS = ("confidence", "conf")


def _rescale_event_times(reader: MicromedIO, raw_times, ch_idx: int):
    """Version-safe wrapper around reader.rescale_event_timestamp (Neo 0.9-0.14+)."""
    sig = inspect.signature(reader.rescale_event_timestamp)
    if "event_channel_index" in sig.parameters:
        return reader.rescale_event_timestamp(
            raw_times, dtype="float64", event_channel_index=ch_idx
        )
    return reader.rescale_event_timestamp(raw_times, dtype="float64")


def _rescale_epoch_durations(reader: MicromedIO, raw_durations, ch_idx: int):
    """Version-safe wrapper around reader.rescale_epoch_duration (Neo 0.9-0.14+)."""
    sig = inspect.signature(reader.rescale_epoch_duration)
    if "event_channel_index" in sig.parameters:
        return reader.rescale_epoch_duration(
            raw_durations, dtype="float64", event_channel_index=ch_idx
        )
    return reader.rescale_epoch_duration(raw_durations, dtype="float64")


def inspectTrcEvents(trcFile: str | Path, segIndex: int = 0) -> dict[str, list[dict]]:
    """Inspect all embedded event and epoch channels in a Micromed .TRC file.

    Returns a dictionary keyed by Neo event channel name ('Trigger', 'Note',
    'Event A', 'Event B'), each mapping to a list of event dicts with keys:
    'onset' (seconds relative to segment start), 'duration' (float or None),
    and 'label' (str).
    """
    reader = MicromedIO(filename=str(trcFile))
    return _inspectReaderEvents(reader, segIndex=segIndex)


def _inspectReaderEvents(reader: MicromedIO, segIndex: int = 0) -> dict[str, list[dict]]:
    seg_t_start = float(reader.segment_t_start(block_index=0, seg_index=segIndex))
    result: dict[str, list[dict]] = {}

    for ch_idx, ch_info in enumerate(reader.header["event_channels"]):
        ch_name = str(ch_info["name"])
        raw_times, raw_durations, labels = reader.get_event_timestamps(
            block_index=0,
            seg_index=segIndex,
            event_channel_index=ch_idx,
        )
        times_s = _rescale_event_times(reader, raw_times, ch_idx)
        if raw_durations is not None:
            durations_s = _rescale_epoch_durations(reader, raw_durations, ch_idx)
        else:
            durations_s = None

        entries: list[dict] = []
        for i, (t, label) in enumerate(zip(times_s, labels)):
            onset = float(t) - seg_t_start
            dur = float(durations_s[i]) if durations_s is not None else None
            entries.append(
                {
                    "onset": onset,
                    "duration": dur,
                    "label": str(label).strip(),
                }
            )
        result[ch_name] = entries

    return result


def parseNoteSeizures(
    note_times: Sequence[float],
    note_labels: Sequence[str],
    recording_duration: float,
    default_duration: float = 30.0,
    max_pair_duration: float = 600.0,
    include_subclinical: bool = False,
) -> list[tuple[float, float, float | None]]:
    """Extract (onset, end, confidence) seizure intervals from Micromed Note events.

    Handles German clinical point annotations (e.g. 'Anfall 3', 'Anfall Ende',
    'Anfallsbeginn', 'subklin. Muster?') while ignoring non-seizure notes such as
    'P8', 'sp li', 'sw re', 're Hand', 'Pflege kommt', 'Kennwort', 'Testung',
    'Arzt kommt', 'Temesta', and standalone 'Klinik'.

    If a seizure onset note is followed by an explicit end note within
    `max_pair_duration` seconds, the exact interval is used (confidence=None).
    Otherwise (the standard case for Vienna point-only notes), a fallback duration
    of `default_duration` seconds is applied with confidence=0.5 (following the
    SeizeIT convention in epilepsy2bids).
    """
    notes = sorted(
        ((float(t), str(lbl).strip()) for t, lbl in zip(note_times, note_labels)),
        key=lambda item: item[0],
    )

    seizures: list[tuple[float, float, float | None]] = []
    pending_onset: float | None = None
    pending_confidence: float | None = None

    def _flush_pending() -> None:
        nonlocal pending_onset, pending_confidence
        if pending_onset is None:
            return
        start = max(0.0, min(pending_onset, recording_duration))
        end = min(start + default_duration, recording_duration)
        if end > start:
            conf = 0.5 if pending_confidence is None else min(pending_confidence, 0.5)
            seizures.append((start, end, conf))
        pending_onset = None
        pending_confidence = None

    for onset, label in notes:
        if not label or onset < 0.0 or onset > recording_duration:
            continue
        if _NEGATION_RE.search(label):
            continue

        is_end = bool(_SEIZURE_END_RE.search(label))
        is_subclinical = bool(_SUBCLINICAL_RE.search(label))
        is_uncertain = "?" in label
        is_start = bool(_SEIZURE_START_RE.search(label)) and not is_end

        if is_end:
            if pending_onset is not None and 0.0 < (onset - pending_onset) <= max_pair_duration:
                start = max(0.0, pending_onset)
                end = min(onset, recording_duration)
                if end > start:
                    seizures.append((start, end, pending_confidence))
                pending_onset = None
                pending_confidence = None
            continue

        if is_subclinical and not include_subclinical:
            continue

        if is_start or (is_subclinical and include_subclinical):
            _flush_pending()
            pending_onset = onset
            pending_confidence = 0.5 if is_uncertain else None

    _flush_pending()
    return seizures


def loadExternalAnnotationsTable(annotationsFile: str | Path) -> pd.DataFrame:
    """Load an external CSV/TSV ground-truth seizure annotation table."""
    path = Path(annotationsFile)
    sep = "\t" if path.suffix.lower() == ".tsv" else None
    return pd.read_csv(path, sep=sep, engine="python")


def _find_column(df: pd.DataFrame, candidates: Sequence[str]) -> str | None:
    lower_map = {str(col).strip().lower(): col for col in df.columns}
    for cand in candidates:
        if cand in lower_map:
            return lower_map[cand]
    return None


def _parse_event_type(raw_val) -> EventType | SeizureType:
    if pd.isna(raw_val):
        return SeizureType.sz
    key = str(raw_val).strip()
    if key in SeizureType._member_names_:
        return SeizureType[key]
    if key in EventType._member_names_:
        return EventType[key]
    return SeizureType.sz


def _seizures_from_external_table(
    df: pd.DataFrame,
    trc_name: str,
    recording_duration: float,
    default_duration: float,
) -> list[tuple[float, float, EventType | SeizureType, float | None]]:
    """Filter an external ground-truth table for rows matching `trc_name`."""
    file_col = _find_column(df, _FILE_COLUMNS)
    onset_col = _find_column(df, _ONSET_COLUMNS)
    if file_col is None or onset_col is None:
        raise ValueError(
            "External annotations table must include a file column "
            f"(one of {_FILE_COLUMNS}) and an onset column (one of {_ONSET_COLUMNS})."
        )

    dur_col = _find_column(df, _DURATION_COLUMNS)
    end_col = _find_column(df, _END_COLUMNS)
    type_col = _find_column(df, _TYPE_COLUMNS)
    conf_col = _find_column(df, _CONF_COLUMNS)

    target_name = Path(trc_name).name.lower()
    target_stem = Path(trc_name).stem.lower()

    results: list[tuple[float, float, EventType | SeizureType, float | None]] = []
    for _, row in df.iterrows():
        raw_ref = str(row[file_col]).strip()
        ref_path = Path(raw_ref)
        if ref_path.name.lower() != target_name and ref_path.stem.lower() != target_stem:
            continue

        if pd.isna(row[onset_col]):
            continue
        onset = max(0.0, float(row[onset_col]))
        conf: float | None = None
        if conf_col is not None and not pd.isna(row[conf_col]):
            try:
                conf = float(row[conf_col])
            except (TypeError, ValueError):
                conf = None

        if dur_col is not None and not pd.isna(row[dur_col]):
            end = min(onset + float(row[dur_col]), recording_duration)
        elif end_col is not None and not pd.isna(row[end_col]):
            end = min(float(row[end_col]), recording_duration)
        else:
            end = min(onset + default_duration, recording_duration)
            if conf is None:
                conf = 0.5

        ev_type = _parse_event_type(row[type_col]) if type_col is not None else SeizureType.sz
        if end > onset:
            results.append((onset, end, ev_type, conf))

    results.sort(key=lambda item: item[0])
    return results


def _loadAnnotationsFromReader(
    reader: MicromedIO,
    segIndex: int = 0,
    epochChannels: Sequence[str] = ("Event A", "Event B"),
    defaultDuration: float = 30.0,
    includeSubclinical: bool = False,
    externalAnnotations: pd.DataFrame | None = None,
    trcFileName: str | None = None,
) -> Annotations:
    """Extract Annotations for a single segment from an already-opened MicromedIO reader."""
    src_fs = get_signal_sampling_rate(reader)
    n_samples = get_signal_size(reader, seg_index=segIndex)
    duration = n_samples / src_fs if src_fs > 0 else 0.0

    date_time = extract_rec_datetime(reader, seg_index=segIndex)

    annotations = Annotations()
    annotations.recordingDuration = duration

    # Optional external ground-truth table override (e.g., server-side seizure CSV/TSV)
    if externalAnnotations is not None:
        ref_name = trcFileName or str(getattr(reader, "filename", ""))
        ext_events = _seizures_from_external_table(
            externalAnnotations,
            trc_name=ref_name,
            recording_duration=duration,
            default_duration=defaultDuration,
        )
        if len(ext_events) == 0:
            annotations.events.append(
                Annotation(
                    onset=0.0,
                    duration=duration,
                    eventType=EventType.bckg,
                    confidence=None,
                    channels=None,
                    dateTime=date_time,
                    recordingDuration=duration,
                )
            )
        else:
            for start, end, ev_type, confidence in ext_events:
                annotations.events.append(
                    Annotation(
                        onset=start,
                        duration=end - start,
                        eventType=ev_type,
                        confidence=confidence,
                        channels=None,
                        dateTime=date_time,
                        recordingDuration=duration,
                    )
                )
        return annotations

    events_by_channel = _inspectReaderEvents(reader, segIndex=segIndex)

    # 1. Prefer embedded Micromed epoch channels (Event A / Event B) when they hold intervals
    seizures: list[tuple[float, float, float | None]] = []
    for ch_name in epochChannels:
        for ev in events_by_channel.get(ch_name, []):
            ev_dur = ev["duration"]
            if ev_dur is None or ev_dur <= 0.0:
                continue
            start = max(0.0, ev["onset"])
            end = min(ev["onset"] + ev_dur, duration)
            if end > start:
                seizures.append((start, end, None))

    seizures.sort(key=lambda item: item[0])

    # 2. Fall back to embedded German/English clinical Note markers when no epoch intervals exist
    if len(seizures) == 0 and "Note" in events_by_channel:
        note_entries = events_by_channel["Note"]
        seizures = parseNoteSeizures(
            note_times=[ev["onset"] for ev in note_entries],
            note_labels=[ev["label"] for ev in note_entries],
            recording_duration=duration,
            default_duration=defaultDuration,
            include_subclinical=includeSubclinical,
        )

    if len(seizures) == 0:
        annotations.events.append(
            Annotation(
                onset=0.0,
                duration=duration,
                eventType=EventType.bckg,
                confidence=None,
                channels=None,
                dateTime=date_time,
                recordingDuration=duration,
            )
        )
    else:
        for start, end, confidence in seizures:
            annotations.events.append(
                Annotation(
                    onset=start,
                    duration=end - start,
                    eventType=SeizureType.sz,
                    confidence=confidence,
                    channels=None,
                    dateTime=date_time,
                    recordingDuration=duration,
                )
            )

    return annotations


def loadAnnotationsFromTrc(
    trcFile: str | Path,
    segIndex: int = 0,
    epochChannels: Sequence[str] = ("Event A", "Event B"),
    defaultDuration: float = 30.0,
    includeSubclinical: bool = False,
    annotationsFile: str | Path | None = None,
) -> Annotations:
    """Load seizure annotations from a Vienna Micromed .TRC recording (or external table).

    Args:
        trcFile: Path to the Micromed .TRC file.
        segIndex: Segment index within the TRC file (default 0).
        epochChannels: Micromed epoch channels to inspect for seizure intervals.
        defaultDuration: Fallback seizure duration (seconds) when only point Note
            markers exist without an explicit end marker.
        includeSubclinical: Whether to include subclinical/uncertain Note annotations
            (such as 'subklin. Muster?').
        annotationsFile: Optional path to an external CSV/TSV ground-truth seizure table
            to override embedded TRC annotations.

    Returns:
        Annotations object populated with seizure events or a single background event.
    """
    ext_df = (
        loadExternalAnnotationsTable(annotationsFile)
        if annotationsFile is not None
        else None
    )
    reader = MicromedIO(filename=str(trcFile))
    return _loadAnnotationsFromReader(
        reader=reader,
        segIndex=segIndex,
        epochChannels=epochChannels,
        defaultDuration=defaultDuration,
        includeSubclinical=includeSubclinical,
        externalAnnotations=ext_df,
        trcFileName=Path(trcFile).name,
    )
