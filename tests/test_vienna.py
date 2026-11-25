"""Unit tests for the local Vienna Scalp EEG (.TRC) reader, annotations, and BIDS converter."""

import datetime
import hashlib
import json
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
from neo.io import MicromedIO

from epilepsy2bids.annotations import Annotations, EventType, SeizureType
from epilepsy2bids.bids.vienna.convert2bids import (
    convert,
    discover_subject_files,
)
from epilepsy2bids.bids.vienna.trc import (
    DEFAULT_START_DATETIME,
    extract_rec_datetime,
    load_trc_segments,
)
from epilepsy2bids.eeg import Eeg
from epilepsy2bids.load_annotations.vienna import (
    _loadAnnotationsFromReader,
    inspectTrcEvents,
    loadAnnotationsFromTrc,
    parseNoteSeizures,
)

VIENNA_CHANNELS = [
    "Fp1",
    "TP10",
    "Fp2",
    "F7",
    "F3",
    "Fz",
    "F4",
    "F8",
    "T7",
    "C3",
    "Cz",
    "C4",
    "T8",
    "P7",
    "P3",
    "Pz",
    "P4",
    "P8",
    "O1",
    "TP9",
    "O2",
    "FT9",
    "FT10",
    "RSH",
    "EKG",
    "MKR+",
]

ZONE_NAMES = [
    "ORDER",
    "LABCOD",
    "NOTE",
    "FLAGS",
    "TRONCA",
    "IMPED_B",
    "IMPED_E",
    "MONTAGE",
    "COMPRESS",
    "AVERAGE",
    "HISTORY",
    "DVIDEO",
    "EVENT A",
    "EVENT B",
    "TRIGGER",
]


def write_synthetic_trc(
    filepath: Path,
    signal_uv: np.ndarray,
    channels: list[str] | None = None,
    fs: int = 2048,
    rec_datetime: datetime.datetime = datetime.datetime(2020, 6, 15, 14, 30, 0),
    notes: list[tuple[float, str]] | None = None,
    events_a: list[tuple[int, float, float]] | None = None,
    events_b: list[tuple[int, float, float]] | None = None,
    triggers: list[tuple[float, int]] | None = None,
) -> Path:
    """Write a binary-valid Micromed v4 .TRC file readable by neo.io.MicromedIO.

    Uses exact Vienna physical scaling: uint16, gain=0.09765625, offset=-3200.0 (uV).
    `signal_uv` has shape (n_channels, n_samples) in microvolts.
    """
    if channels is None:
        channels = VIENNA_CHANNELS
    n_channels, n_samples = signal_uv.shape
    assert n_channels == len(channels)

    gain = 6400.0 / 65536.0  # 0.09765625
    offset = -3200.0
    raw_u16 = np.clip(np.round((signal_uv - offset) / gain), 0, 65535).astype("<u2")
    raw_bytes = np.ascontiguousarray(raw_u16.T).tobytes()

    order_bytes = np.arange(n_channels, dtype="<u2").tobytes()

    labcod_buf = bytearray(n_channels * 128)
    for c, ch_name in enumerate(channels):
        base = c * 128 + 2
        name_b = ch_name.encode("ascii")[:6].ljust(6, b"\x00")
        gnd_b = b"G2".ljust(6, b"\x00")
        packed = struct.pack(
            "<6s6siiiiih8xH", name_b, gnd_b, 0, 65535, 32768, -3200, 3200, 0, 1
        )
        labcod_buf[base : base + len(packed)] = packed
    labcod_bytes = bytes(labcod_buf)

    tronca_bytes = struct.pack("<II", 0, 0)

    note_dtype = np.dtype([("start", "<u4"), ("label", "S40")])
    if notes:
        note_arr = np.zeros(len(notes), dtype=note_dtype)
        for i, (t_s, lbl) in enumerate(notes):
            note_arr[i]["start"] = max(1, int(round(t_s * fs)))
            note_arr[i]["label"] = lbl.encode("cp1252")[:40]
        note_bytes = note_arr.tobytes()
    else:
        note_bytes = np.zeros(1, dtype=note_dtype).tobytes()

    epoch_dtype = np.dtype([("label", "<u4"), ("start", "<u4"), ("stop", "<u4")])

    def _pack_epochs(ev_list: list[tuple[int, float, float]] | None) -> bytes:
        if not ev_list:
            return np.zeros(1, dtype=epoch_dtype).tobytes()
        arr = np.zeros(len(ev_list), dtype=epoch_dtype)
        for i, (code, start_s, stop_s) in enumerate(ev_list):
            arr[i]["label"] = code
            arr[i]["start"] = max(1, int(round(start_s * fs)))
            arr[i]["stop"] = max(arr[i]["start"], int(round(stop_s * fs)))
        return arr.tobytes()

    event_a_bytes = _pack_epochs(events_a)
    event_b_bytes = _pack_epochs(events_b)

    trig_dtype = np.dtype([("start", "<u4"), ("label", "<u2")])
    if triggers:
        trig_arr = np.zeros(len(triggers), dtype=trig_dtype)
        for i, (t_s, code) in enumerate(triggers):
            trig_arr[i]["start"] = max(1, int(round(t_s * fs)))
            trig_arr[i]["label"] = code
        trig_bytes = trig_arr.tobytes()
    else:
        trig_bytes = np.zeros(1, dtype=trig_dtype).tobytes()

    zone_payloads = {
        "ORDER": order_bytes,
        "LABCOD": labcod_bytes,
        "NOTE": note_bytes,
        "FLAGS": b"\x00" * 16,
        "TRONCA": tronca_bytes,
        "IMPED_B": b"\x00" * 16,
        "IMPED_E": b"\x00" * 16,
        "MONTAGE": b"\x00" * 16,
        "COMPRESS": b"\x00" * 16,
        "AVERAGE": b"\x00" * 16,
        "HISTORY": b"\x00" * 16,
        "DVIDEO": b"\x00" * 16,
        "EVENT A": event_a_bytes,
        "EVENT B": event_b_bytes,
        "TRIGGER": trig_bytes,
    }

    header_size = 176 + len(ZONE_NAMES) * 16
    cursor = header_size
    zone_table = bytearray()
    zones_blob = bytearray()
    for zname in ZONE_NAMES:
        payload = zone_payloads[zname]
        zone_table.extend(
            struct.pack(
                "<8sII", zname.encode("ascii").ljust(8, b" "), cursor, len(payload)
            )
        )
        zones_blob.extend(payload)
        cursor += len(payload)

    data_start_offset = cursor

    header = bytearray(header_size)
    header[64:86] = b"ANONYMIZED".ljust(22, b" ")
    header[86:106] = b"".ljust(20, b" ")
    header[128:134] = struct.pack(
        "<bbbbbb",
        rec_datetime.day,
        rec_datetime.month,
        rec_datetime.year - 1900,
        rec_datetime.hour,
        rec_datetime.minute,
        rec_datetime.second,
    )
    header[138:150] = struct.pack("<IHHHH", data_start_offset, n_channels, 0, fs, 2)
    header[175:176] = struct.pack("<b", 4)
    header[176:header_size] = zone_table

    filepath.parent.mkdir(parents=True, exist_ok=True)
    with open(filepath, "wb") as f:
        f.write(header)
        f.write(zones_blob)
        f.write(raw_bytes)
    return filepath


def _make_sine_eeg(
    n_channels: int = 26, duration_s: float = 4.0, fs: int = 2048
) -> np.ndarray:
    """Create deterministic multi-channel EEG-like sine waves (unique frequency per channel)."""
    t = np.arange(int(round(duration_s * fs))) / fs
    data = np.zeros((n_channels, len(t)), dtype=np.float64)
    for c in range(n_channels):
        freq = 3.0 + 0.5 * c
        data[c] = (50.0 + 2.0 * c) * np.sin(2.0 * np.pi * freq * t)
    return data


def _snapshot_tree(directory: Path) -> dict[str, str]:
    """Return {relative_path: sha256} for every file under directory."""
    snap: dict[str, str] = {}
    for p in sorted(directory.rglob("*")):
        if p.is_file():
            snap[str(p.relative_to(directory))] = hashlib.sha256(
                p.read_bytes()
            ).hexdigest()
    return snap


class _LegacyNeo09ReaderWrapper:
    """Simulates a Neo 0.9 MicromedIO reader (no signal_streams/stream_index, no rec_datetime)."""

    def __init__(self, inner: MicromedIO):
        self._inner = inner
        self.filename = inner.filename
        self.header = {
            "nb_block": inner.header["nb_block"],
            "nb_segment": inner.header["nb_segment"],
            "signal_channels": inner.header["signal_channels"],
            "unit_channels": np.array([]),
            "event_channels": inner.header["event_channels"],
        }
        self.raw_annotations = {"blocks": [{"segments": [{}]}]}

    def get_signal_sampling_rate(self):
        return self._inner.get_signal_sampling_rate(stream_index=0)

    def get_signal_size(self, block_index=0, seg_index=0):
        return self._inner.get_signal_size(
            block_index=block_index, seg_index=seg_index, stream_index=0
        )

    def get_analogsignal_chunk(
        self, block_index=0, seg_index=0, i_start=None, i_stop=None, channel_indexes=None
    ):
        return self._inner.get_analogsignal_chunk(
            block_index=block_index,
            seg_index=seg_index,
            i_start=i_start,
            i_stop=i_stop,
            stream_index=0,
            channel_indexes=channel_indexes,
        )

    def rescale_signal_raw_to_float(self, raw_signal, dtype="float32", channel_indexes=None):
        return self._inner.rescale_signal_raw_to_float(
            raw_signal, dtype=dtype, stream_index=0, channel_indexes=channel_indexes
        )

    def segment_t_start(self, block_index=0, seg_index=0):
        return self._inner.segment_t_start(block_index=block_index, seg_index=seg_index)

    def get_event_timestamps(self, block_index=0, seg_index=0, event_channel_index=0):
        return self._inner.get_event_timestamps(
            block_index=block_index,
            seg_index=seg_index,
            event_channel_index=event_channel_index,
        )

    def rescale_event_timestamp(self, event_timestamps, dtype="float64"):
        return self._inner.rescale_event_timestamp(event_timestamps, dtype=dtype)

    def rescale_epoch_duration(self, raw_duration, dtype="float64"):
        return self._inner.rescale_epoch_duration(raw_duration, dtype=dtype)


class TestPyprojectMetadata(unittest.TestCase):
    def test_pyproject_classifiers_under_project(self):
        pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
        current_section = None
        classifiers_section = None
        for raw_line in pyproject_path.read_text().splitlines():
            line = raw_line.strip()
            if line.startswith("[") and line.endswith("]"):
                current_section = line[1:-1].strip()
            elif line.startswith("classifiers") and "=" in line:
                classifiers_section = current_section
        self.assertEqual(classifiers_section, "project")


class TestViennaTrcReader(unittest.TestCase):
    def test_synthetic_trc_matches_spec_in_neo(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            trc_path = Path(tmpdir) / "EEG_1.TRC"
            signal = _make_sine_eeg(duration_s=2.0)
            write_synthetic_trc(trc_path, signal)

            reader = MicromedIO(filename=str(trc_path))
            sig_ch = reader.header["signal_channels"]
            self.assertEqual(list(sig_ch["name"]), VIENNA_CHANNELS)
            self.assertAlmostEqual(float(reader.get_signal_sampling_rate(0)), 2048.0)
            self.assertEqual(np.dtype(sig_ch["dtype"][0]), np.dtype("uint16"))
            self.assertEqual(str(sig_ch["units"][0]), "uV")
            self.assertAlmostEqual(float(sig_ch["gain"][0]), 0.09765625)
            self.assertAlmostEqual(float(sig_ch["offset"][0]), -3200.0)

    def test_load_trc_segments_selects_10_20_and_downsamples(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            trc_path = Path(tmpdir) / "EEG_1.TRC"
            signal = _make_sine_eeg(duration_s=4.0, fs=2048)
            dt = datetime.datetime(2021, 3, 10, 9, 15, 30)
            write_synthetic_trc(trc_path, signal, rec_datetime=dt)

            segs_native = load_trc_segments(trc_path, target_fs=None)
            self.assertEqual(len(segs_native), 1)
            eeg_native = segs_native[0]
            self.assertEqual(eeg_native.fs, 2048)
            self.assertEqual(eeg_native.data.shape, (19, 4 * 2048))
            self.assertEqual(eeg_native._fileHeader["startdate"], dt)
            self.assertIn("T7", eeg_native.channels)
            self.assertIn("P7", eeg_native.channels)
            self.assertNotIn("TP9", eeg_native.channels)
            self.assertNotIn("EKG", eeg_native.channels)
            self.assertNotIn("MKR+", eeg_native.channels)
            np.testing.assert_allclose(eeg_native.data[0], signal[0], atol=0.1)

            eeg_single = load_trc_segments(
                trc_path, target_fs=256, chunk_duration_s=300.0
            )[0]
            eeg_chunked = load_trc_segments(
                trc_path, target_fs=256, chunk_duration_s=1.0
            )[0]
            self.assertEqual(eeg_single.fs, 256)
            self.assertEqual(eeg_single.data.shape, (19, 4 * 256))
            self.assertEqual(eeg_chunked.data.shape, (19, 4 * 256))
            np.testing.assert_allclose(
                eeg_chunked.data[:, 32:-32],
                eeg_single.data[:, 32:-32],
                atol=1e-2,
            )

    def test_neo09_compatibility_and_missing_rec_datetime_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            trc_path = Path(tmpdir) / "EEG_13.TRC"
            write_synthetic_trc(
                trc_path,
                _make_sine_eeg(duration_s=4.0),
                rec_datetime=datetime.datetime(1900, 1, 1, 0, 0, 0),
                notes=[(1.0, "Anfall 3"), (2.0, "Pflege kommt")],
            )
            inner = MicromedIO(filename=str(trc_path))
            self.assertEqual(extract_rec_datetime(inner), DEFAULT_START_DATETIME)

            legacy_reader = _LegacyNeo09ReaderWrapper(inner)
            segs = load_trc_segments(
                trc_path, target_fs=256, chunk_duration_s=1.0, reader=legacy_reader
            )
            self.assertEqual(len(segs), 1)
            self.assertEqual(segs[0].data.shape, (19, 4 * 256))
            self.assertEqual(segs[0]._fileHeader["startdate"], DEFAULT_START_DATETIME)

            ann = _loadAnnotationsFromReader(legacy_reader, defaultDuration=2.0)
            self.assertEqual(len(ann.events), 1)
            self.assertEqual(ann.events[0].eventType, SeizureType.sz)
            self.assertEqual(ann.events[0].dateTime, DEFAULT_START_DATETIME)
            self.assertAlmostEqual(ann.events[0].onset, 1.0, places=3)
            self.assertAlmostEqual(ann.events[0].duration, 2.0, places=3)
            self.assertEqual(ann.events[0].confidence, 0.5)


class TestViennaAnnotations(unittest.TestCase):
    def test_epoch_annotations_from_event_a_and_b(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            trc_path = Path(tmpdir) / "EEG_epoch.TRC"
            signal = _make_sine_eeg(duration_s=10.0)
            write_synthetic_trc(
                trc_path,
                signal,
                events_a=[(1, 2.0, 5.5)],
                events_b=[(2, 7.0, 9.0)],
                notes=[(2.1, "Anfall 1"), (4.0, "sp li")],
            )

            inspected = inspectTrcEvents(trc_path)
            self.assertIn("Event A", inspected)
            self.assertIn("Event B", inspected)
            self.assertIn("Note", inspected)
            self.assertIn("Trigger", inspected)

            ann = loadAnnotationsFromTrc(trc_path)
            self.assertAlmostEqual(ann.recordingDuration, 10.0)
            self.assertEqual(len(ann.events), 2)
            self.assertEqual(ann.events[0].eventType, SeizureType.sz)
            self.assertAlmostEqual(ann.events[0].onset, 2.0, places=3)
            self.assertAlmostEqual(ann.events[0].duration, 3.5, places=3)
            self.assertAlmostEqual(ann.events[1].onset, 7.0, places=3)
            self.assertAlmostEqual(ann.events[1].duration, 2.0, places=3)

    def test_real_audit_german_clinical_notes(self):
        eeg1_notes_t = [100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0]
        eeg1_notes_l = ["P8", "sp li", "sp li", "sp li", "sp li", "sp li", "sp li"]
        self.assertEqual(
            parseNoteSeizures(eeg1_notes_t, eeg1_notes_l, recording_duration=18000.0),
            [],
        )

        eeg13_notes_t = [
            100.0,
            200.0,
            300.0,
            310.0,
            320.0,
            330.0,
            340.0,
            350.0,
            360.0,
            400.0,
            500.0,
        ]
        eeg13_notes_l = [
            "sp li",
            "sw re",
            "Anfall 3",
            "Klinik",
            "re Hand",
            "Pflege kommt",
            "Kennwort",
            "Testung",
            "Arzt kommt",
            "Temesta",
            "subklin. Muster?",
        ]
        sz_default = parseNoteSeizures(
            eeg13_notes_t, eeg13_notes_l, recording_duration=3903.9, default_duration=45.0
        )
        self.assertEqual(sz_default, [(300.0, 345.0, 0.5)])

        sz_sub = parseNoteSeizures(
            eeg13_notes_t,
            eeg13_notes_l,
            recording_duration=3903.9,
            default_duration=30.0,
            include_subclinical=True,
        )
        self.assertEqual(sz_sub, [(300.0, 330.0, 0.5), (500.0, 530.0, 0.5)])

    def test_note_fallback_external_override_and_background_trc(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            trc_notes = tmp / "EEG_13.TRC"
            write_synthetic_trc(
                trc_notes,
                _make_sine_eeg(duration_s=10.0),
                notes=[
                    (1.0, "sp li"),
                    (2.0, "Anfall 3"),
                    (6.0, "Anfall Ende"),
                    (8.0, "Temesta"),
                ],
            )
            ann = loadAnnotationsFromTrc(trc_notes)
            self.assertEqual(len(ann.events), 1)
            self.assertEqual(ann.events[0].eventType, SeizureType.sz)
            self.assertAlmostEqual(ann.events[0].onset, 2.0, places=3)
            self.assertAlmostEqual(ann.events[0].duration, 4.0, places=3)

            ext_csv = tmp / "ground_truth.csv"
            ext_csv.write_text(
                "filename,onset,end,event_type,confidence\n"
                "EEG_13.TRC,1.5,4.5,sz_foc,1.0\n"
                "EEG_OTHER.TRC,0.5,2.5,sz,1.0\n"
            )
            ann_ext = loadAnnotationsFromTrc(trc_notes, annotationsFile=ext_csv)
            self.assertEqual(len(ann_ext.events), 1)
            self.assertEqual(ann_ext.events[0].eventType, SeizureType.sz_foc)
            self.assertAlmostEqual(ann_ext.events[0].onset, 1.5)
            self.assertAlmostEqual(ann_ext.events[0].duration, 3.0)
            self.assertAlmostEqual(ann_ext.events[0].confidence, 1.0)

            trc_bckg = tmp / "EEG_478.TRC"
            write_synthetic_trc(trc_bckg, _make_sine_eeg(duration_s=6.0))
            ann_bckg = loadAnnotationsFromTrc(trc_bckg)
            self.assertEqual(len(ann_bckg.events), 1)
            self.assertEqual(ann_bckg.events[0].eventType, EventType.bckg)
            self.assertAlmostEqual(ann_bckg.events[0].onset, 0.0)
            self.assertAlmostEqual(ann_bckg.events[0].duration, 6.0)
            self.assertEqual(ann_bckg.getEvents(), [])


class TestViennaLocalBidsConversion(unittest.TestCase):
    def test_discover_both_nesting_levels_and_natural_sort(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            sig = _make_sine_eeg(duration_s=2.0)
            write_synthetic_trc(root / "Epilepsia_1" / "EEG_10.TRC", sig)
            write_synthetic_trc(root / "Epilepsia_1" / "EEG_2.TRC", sig)
            write_synthetic_trc(
                root / "Epilepsia_10-20" / "Epilepsia_13" / "EEG_5.TRC", sig
            )

            discovered = discover_subject_files(root)
            self.assertEqual(list(discovered.keys()), [1, 13])
            self.assertEqual(discovered[1][0], "Epilepsia_1")
            self.assertEqual(
                [p.name for p in discovered[1][1]], ["EEG_2.TRC", "EEG_10.TRC"]
            )
            self.assertEqual(discovered[13][0], "Epilepsia_13")
            self.assertEqual([p.name for p in discovered[13][1]], ["EEG_5.TRC"])

    def test_refuses_writing_inside_raw_input_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            raw_root = Path(tmpdir) / "raw"
            raw_root.mkdir()
            with self.assertRaises(ValueError):
                convert(raw_root, raw_root)
            with self.assertRaises(ValueError):
                convert(raw_root, raw_root / "processed")

    def test_end_to_end_local_convert_pilot_resume_overwrite_and_readonly_raw(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            raw_root = Path(tmpdir) / "raw"
            bids_out = Path(tmpdir) / "processed"

            sig = _make_sine_eeg(duration_s=4.0)
            # Subject 1: single-subject folder, 2 runs (background only)
            write_synthetic_trc(
                raw_root / "Epilepsia_1" / "EEG_1.TRC",
                sig,
                notes=[(1.0, "P8"), (2.0, "sp li")],
            )
            write_synthetic_trc(
                raw_root / "Epilepsia_1" / "EEG_10.TRC",
                sig,
            )
            # Subject 13: grouped-subject folder, point seizure note 'Anfall 3'
            write_synthetic_trc(
                raw_root / "Epilepsia_10-20" / "Epilepsia_13" / "EEG_13.TRC",
                sig,
                notes=[
                    (0.5, "sp li"),
                    (1.0, "Anfall 3"),
                    (1.5, "Klinik"),
                    (2.5, "Temesta"),
                ],
            )
            raw_before = _snapshot_tree(raw_root)

            # Pass 1: pilot run on subject 13 only
            res_pilot = convert(
                root=raw_root,
                outDir=bids_out,
                subjects=[13],
                default_seizure_duration=2.0,
            )
            self.assertEqual(res_pilot, {"converted": 1, "skipped": 0, "failed": []})

            # Pass 2: full run with default resume=True -> skips sub-13, converts sub-01 (2 runs)
            res_resume = convert(
                root=raw_root,
                outDir=bids_out,
                default_seizure_duration=2.0,
                resume=True,
            )
            self.assertEqual(res_resume, {"converted": 2, "skipped": 1, "failed": []})

            # Pass 3: resume again -> skips all 3 runs
            res_skip = convert(root=raw_root, outDir=bids_out, resume=True)
            self.assertEqual(res_skip, {"converted": 0, "skipped": 3, "failed": []})

            # Pass 4: overwrite (resume=False) -> reconverts all 3 runs
            res_overwrite = convert(
                root=raw_root,
                outDir=bids_out,
                default_seizure_duration=2.0,
                resume=False,
            )
            self.assertEqual(
                res_overwrite, {"converted": 3, "skipped": 0, "failed": []}
            )

            # Verify raw directory was NEVER modified, moved, or deleted
            self.assertEqual(_snapshot_tree(raw_root), raw_before)

            # Check top-level BIDS metadata files
            for meta_file in (
                "participants.tsv",
                "participants.json",
                "dataset_description.json",
                "events.json",
                "README",
            ):
                self.assertTrue((bids_out / meta_file).is_file(), f"Missing {meta_file}")

            participants_df = pd.read_csv(bids_out / "participants.tsv", sep="\t")
            self.assertEqual(
                list(participants_df["participant_id"]), ["sub-01", "sub-13"]
            )
            self.assertEqual(
                list(participants_df["vienna_id"]), ["Epilepsia_1", "Epilepsia_13"]
            )

            for json_name in (
                "participants.json",
                "dataset_description.json",
                "events.json",
            ):
                with open(bids_out / json_name, "r") as f:
                    json.load(f)

            # Check all 4 per-run outputs for sub-13 run-01
            sub13_base = (
                bids_out
                / "sub-13"
                / "ses-01"
                / "eeg"
                / "sub-13_ses-01_task-szMonitoring_run-01"
            )
            edf_path = sub13_base.with_name(sub13_base.name + "_eeg.edf")
            json_path = sub13_base.with_name(sub13_base.name + "_eeg.json")
            channels_path = sub13_base.with_name(sub13_base.name + "_channels.tsv")
            events_path = sub13_base.with_name(sub13_base.name + "_events.tsv")
            for p in (edf_path, json_path, channels_path, events_path):
                self.assertTrue(p.is_file(), f"Missing {p}")

            with open(json_path, "r") as f:
                eeg_meta = json.load(f)
            self.assertEqual(eeg_meta["SamplingFrequency"], 256)
            self.assertEqual(eeg_meta["EEGChannelCount"], 19)
            self.assertEqual(eeg_meta["EEGReference"], "Common Average")
            self.assertEqual(eeg_meta["PowerLineFrequency"], 50)
            self.assertEqual(eeg_meta["Manufacturer"], "Micromed")
            self.assertAlmostEqual(eeg_meta["RecordingDuration"], 4.0)

            reloaded_eeg = Eeg.loadEdfAutoDetectMontage(str(edf_path))
            self.assertEqual(reloaded_eeg.fs, 256)
            self.assertEqual(reloaded_eeg.data.shape, (19, 4 * 256))
            self.assertTrue(all(ch.endswith("-Avg") for ch in reloaded_eeg.channels))
            np.testing.assert_allclose(
                np.mean(reloaded_eeg.data, axis=0),
                np.zeros(reloaded_eeg.data.shape[1]),
                atol=0.1,
            )

            channels_df = pd.read_csv(channels_path, sep="\t")
            self.assertEqual(list(channels_df["name"]), reloaded_eeg.channels)
            self.assertTrue((channels_df["type"] == "EEG").all())
            self.assertTrue((channels_df["units"] == "uV").all())
            self.assertTrue((channels_df["sampling_frequency"] == 256).all())
            self.assertTrue((channels_df["reference"] == "Common Average").all())
            self.assertTrue((channels_df["status"] == "good").all())

            reloaded_ann = Annotations.loadTsv(str(events_path))
            self.assertEqual(reloaded_ann.getEvents(), [(1.0, 3.0)])
            self.assertAlmostEqual(reloaded_ann.events[0].confidence, 0.5)

            # Subject 1 runs should be background-only
            sub1_tsv = (
                bids_out
                / "sub-01"
                / "ses-01"
                / "eeg"
                / "sub-01_ses-01_task-szMonitoring_run-01_events.tsv"
            )
            ann_sub1 = Annotations.loadTsv(str(sub1_tsv))
            self.assertEqual(ann_sub1.getEvents(), [])
            self.assertEqual(ann_sub1.events[0].eventType, EventType.bckg)

    def test_continue_on_error_and_cli_entrypoint(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            raw_root = Path(tmpdir) / "raw"
            bids_out = Path(tmpdir) / "pilot"

            sig = _make_sine_eeg(duration_s=2.0)
            write_synthetic_trc(raw_root / "Epilepsia_1" / "EEG_2.TRC", sig)
            # Corrupt TRC file inside Epilepsia_1
            corrupt_path = raw_root / "Epilepsia_1" / "EEG_1.TRC"
            corrupt_path.write_bytes(b"NOT_A_VALID_TRC_FILE")
            write_synthetic_trc(
                raw_root / "Epilepsia_13" / "EEG_13.TRC",
                sig,
                notes=[(0.5, "Anfall 3")],
            )
            raw_before = _snapshot_tree(raw_root)

            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "epilepsy2bids.bids.vienna.convert2bids",
                    "--input-dir",
                    str(raw_root),
                    "--output-dir",
                    str(bids_out),
                    "--subjects",
                    "1",
                    "13",
                    "--default-seizure-duration",
                    "1.0",
                    "--continue-on-error",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("converted=2, skipped=0, failed=1", proc.stdout)
            # Raw directory untouched (including corrupt file)
            self.assertEqual(_snapshot_tree(raw_root), raw_before)
            # Valid runs created cleanly
            self.assertTrue(
                (
                    bids_out
                    / "sub-01"
                    / "ses-01"
                    / "eeg"
                    / "sub-01_ses-01_task-szMonitoring_run-02_channels.tsv"
                ).is_file()
            )
            self.assertTrue(
                (
                    bids_out
                    / "sub-13"
                    / "ses-01"
                    / "eeg"
                    / "sub-13_ses-01_task-szMonitoring_run-01_eeg.edf"
                ).is_file()
            )


if __name__ == "__main__":
    unittest.main()
