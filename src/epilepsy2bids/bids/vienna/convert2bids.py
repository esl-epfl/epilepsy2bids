"""Convert the Vienna Scalp EEG Dataset (Koren et al., Epilepsia 2021) to BIDS.

Reads raw Micromed `.TRC` recordings directly from a local directory (never
modifying, moving, or deleting any input files) and writes BIDS-compliant
256 Hz Common-Average EDF recordings, JSON sidecars, `*_channels.tsv`,
HED-SCORE `*_events.tsv`, and root dataset metadata.
"""

import os
import re
from collections.abc import Sequence
from importlib import resources as impresources
from pathlib import Path
from string import Template

import pandas as pd
from neo.io import MicromedIO

from ... import bids
from ...bids.convert2bids import BidsConverter
from ...load_annotations.vienna import (
    _loadAnnotationsFromReader,
    loadAnnotationsFromTrc,
    loadExternalAnnotationsTable,
)
from .trc import load_trc_segments

BIDS_DIR = impresources.files(bids)
DATASET = BIDS_DIR / "vienna"

SUBJECT_DIR_RE = re.compile(r"^Epilepsia_(\d+)$", re.IGNORECASE)


def natural_sort_key(name: str | Path) -> list[int | str]:
    """Natural sort key so e.g. EEG_2.TRC sorts before EEG_10.TRC."""
    basename = name.name if isinstance(name, Path) else os.path.basename(name)
    return [
        int(token) if token.isdigit() else token.lower()
        for token in re.split(r"(\d+)", basename)
    ]


def run_output_paths(
    out_path: Path,
    subject: str,
    run_index: int,
    session: str = "01",
    task: str = "szMonitoring",
) -> tuple[Path, Path, Path, Path]:
    """Return (edf_path, json_path, channels_tsv_path, events_tsv_path) for a single BIDS run."""
    base = out_path / f"sub-{subject}_ses-{session}_task-{task}_run-{run_index:02d}"
    return (
        base.with_name(base.name + "_eeg.edf"),
        base.with_name(base.name + "_eeg.json"),
        base.with_name(base.name + "_channels.tsv"),
        base.with_name(base.name + "_events.tsv"),
    )


def run_outputs_complete(
    out_path: Path,
    subject: str,
    run_index: int,
    session: str = "01",
    task: str = "szMonitoring",
) -> bool:
    """Return True if EDF, JSON sidecar, channels TSV, and events TSV all exist and are non-empty."""
    outputs = run_output_paths(
        out_path, subject, run_index, session=session, task=task
    )
    return all(p.is_file() and p.stat().st_size > 0 for p in outputs)


def _write_channels_tsv(
    channels_tsv_path: Path,
    channels: Sequence[str],
    fs: int,
    reference: str = "Common Average",
) -> None:
    """Write a BIDS-EEG compliant `*_channels.tsv` file for the standardized channels."""
    rows = [
        {
            "name": ch,
            "type": "EEG",
            "units": "uV",
            "low_cutoff": "n/a",
            "high_cutoff": "n/a",
            "reference": reference,
            "sampling_frequency": fs,
            "status": "good",
        }
        for ch in channels
    ]
    pd.DataFrame(rows).to_csv(channels_tsv_path, sep="\t", index=False)


def discover_subject_files(root: Path) -> dict[int, tuple[str, list[Path]]]:
    """Discover Vienna subject folders and their .TRC files across both nesting levels.

    Supports both:
    - Single-subject folders:  <root>/Epilepsia_<N>/EEG_<id>.TRC
    - Grouped-subject folders: <root>/Epilepsia_<A>-<B>/Epilepsia_<N>/EEG_<id>.TRC

    Returns:
        Mapping from numeric subject ID <N> to (original_folder_name, sorted_trc_files).
    """
    root = Path(root)
    subjects: dict[int, tuple[str, list[Path]]] = {}

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        current = Path(dirpath)
        match = SUBJECT_DIR_RE.match(current.name)
        if not match:
            continue

        subject_num = int(match.group(1))
        trc_files = [
            current / fname
            for fname in filenames
            if fname.lower().endswith(".trc")
        ]
        if not trc_files:
            continue

        if subject_num in subjects:
            orig_name, existing = subjects[subject_num]
            combined = sorted(set(existing + trc_files), key=natural_sort_key)
            subjects[subject_num] = (orig_name, combined)
        else:
            subjects[subject_num] = (
                current.name,
                sorted(trc_files, key=natural_sort_key),
            )

    return dict(sorted(subjects.items()))


def convert_trc_file(
    trc_file: Path,
    out_path: Path,
    subject: str,
    start_run_index: int,
    electrodes: Sequence[str],
    session: str = "01",
    task: str = "szMonitoring",
    target_fs: int = 256,
    default_seizure_duration: float = 30.0,
    include_subclinical: bool = False,
    external_annotations: pd.DataFrame | None = None,
    source_filename: str | None = None,
) -> int:
    """Convert all segments in a single Micromed .TRC file into BIDS run outputs.

    The input `.TRC` file is opened read-only and never modified or deleted.

    Returns:
        Number of BIDS runs written (normally 1 for single-segment Vienna TRC files).
    """
    reader = MicromedIO(filename=str(trc_file))
    segments = load_trc_segments(
        trc_file,
        electrodes=electrodes,
        target_fs=target_fs,
        reader=reader,
    )

    written = 0
    for seg_index, eeg in enumerate(segments):
        if len(eeg.channels) < 1 or eeg.data.shape[1] == 0:
            continue

        os.makedirs(out_path, exist_ok=True)
        run_index = start_run_index + written
        edf_path, json_path, channels_tsv_path, events_tsv_path = run_output_paths(
            out_path, subject, run_index, session=session, task=task
        )

        try:
            # Data is already extracted to standard 10-20 channels and resampled to target_fs
            eeg.reReferenceToCommonAverage()
            eeg.saveEdf(edf_path.as_posix())

            # Save EEG JSON sidecar
            eegJsonDict = {
                "fs": f"{eeg.fs:d}",
                "channels": f"{eeg.data.shape[0]}",
                "duration": f"{(eeg.data.shape[1] / eeg.fs):.2f}",
                "task": task,
            }
            with open(DATASET / "eeg.json", "r") as f:
                src = Template(f.read())
                eegJsonSidecar = src.substitute(eegJsonDict)
            with open(json_path, "w") as f:
                f.write(eegJsonSidecar)

            # Save BIDS channels TSV sidecar
            _write_channels_tsv(channels_tsv_path, eeg.channels, eeg.fs)

            # Save annotations as HED-SCORE compatible TSV
            annotations = _loadAnnotationsFromReader(
                reader=reader,
                segIndex=seg_index,
                defaultDuration=default_seizure_duration,
                includeSubclinical=include_subclinical,
                externalAnnotations=external_annotations,
                trcFileName=source_filename or trc_file.name,
            )
            annotations.saveTsv(events_tsv_path.as_posix())
        except Exception:
            # Remove partial outputs on failure so resume does not skip a broken run
            for artifact in (edf_path, json_path, channels_tsv_path, events_tsv_path):
                if artifact.exists():
                    artifact.unlink()
            raise

        written += 1

    return written


def save_vienna_metadata(
    bids_converter: BidsConverter,
    subject_id_map: dict[str, str],
    merge_existing: bool = True,
) -> None:
    """Write participants.tsv and copy Vienna BIDS root metadata files."""
    merged: dict[str, str] = {}
    participants_tsv = bids_converter.outDir / "participants.tsv"
    if merge_existing and participants_tsv.is_file():
        existing_df = pd.read_csv(participants_tsv, sep="\t")
        if {"participant_id", "vienna_id"}.issubset(existing_df.columns):
            for _, row in existing_df.iterrows():
                merged[str(row["participant_id"])] = str(row["vienna_id"])
    merged.update(subject_id_map)

    participants = {"participant_id": [], "vienna_id": []}
    for participant_id, vienna_id in sorted(merged.items()):
        participants["participant_id"].append(participant_id)
        participants["vienna_id"].append(vienna_id)
    bids_converter.saveMetadata(participants)


def convert(
    root: Path,
    outDir: Path,
    target_fs: int = 256,
    default_seizure_duration: float = 30.0,
    include_subclinical: bool = False,
    annotations_file: str | Path | None = None,
    subjects: Sequence[int] | None = None,
    resume: bool = True,
    continue_on_error: bool = False,
) -> dict:
    """Convert a local Vienna Scalp EEG dataset directory to BIDS format.

    Raw `.TRC` files inside `root` are strictly read-only and never modified or deleted.

    Args:
        root: Local root directory containing Epilepsia_<N> and/or
            Epilepsia_<A>-<B>/Epilepsia_<N> folders.
        outDir: Target output directory for the BIDS dataset (must not be inside `root`).
        target_fs: Target EEG sampling frequency in Hz (default 256).
        default_seizure_duration: Fallback duration in seconds for point-only seizure Notes.
        include_subclinical: Whether to include subclinical/uncertain Note annotations.
        annotations_file: Optional external CSV/TSV ground-truth seizure annotation table.
        subjects: Optional list of numeric subject IDs to convert (e.g. [1, 13]).
        resume: If True (default), skip runs whose EDF, JSON, channels TSV, and events TSV
            already exist and are non-empty. Set False to overwrite existing outputs.
        continue_on_error: If True, record failing `.TRC` files and continue converting
            remaining recordings instead of aborting.

    Returns:
        Summary dict with keys 'converted' (int), 'skipped' (int), and
        'failed' (list of (trc_path_str, error_message) tuples).
    """
    root = Path(root)
    outDir = Path(outDir)

    if not root.is_dir():
        raise FileNotFoundError(f"Input directory does not exist: {root}")

    resolved_root = root.resolve()
    resolved_out = outDir.resolve()
    if resolved_out == resolved_root or resolved_root in resolved_out.parents:
        raise ValueError(
            f"Output directory ({outDir}) must not be the same as or inside "
            f"the read-only raw input directory ({root})."
        )

    os.makedirs(outDir, exist_ok=True)

    ext_df = (
        loadExternalAnnotationsTable(annotations_file)
        if annotations_file is not None
        else None
    )
    bidsConverter = BidsConverter(
        BIDS_DIR, DATASET, root, outDir, loadAnnotationsFromTrc
    )

    subject_files = discover_subject_files(root)
    if subjects is not None:
        subject_filter = {int(s) for s in subjects}
        subject_files = {
            k: v for k, v in subject_files.items() if k in subject_filter
        }

    summary: dict = {"converted": 0, "skipped": 0, "failed": []}
    subject_id_map: dict[str, str] = {}
    session = "01"
    task = "szMonitoring"

    for subject_num, (orig_folder_name, trc_files) in subject_files.items():
        subject = f"{subject_num:02d}"
        outPath = outDir / f"sub-{subject}" / f"ses-{session}" / "eeg"
        next_run = 1
        any_run_present = False

        for trc_file in trc_files:
            if resume and run_outputs_complete(
                outPath, subject, next_run, session=session, task=task
            ):
                summary["skipped"] += 1
                next_run += 1
                any_run_present = True
                continue

            try:
                written = convert_trc_file(
                    trc_file=trc_file,
                    out_path=outPath,
                    subject=subject,
                    start_run_index=next_run,
                    electrodes=bidsConverter.electrodes,
                    session=session,
                    task=task,
                    target_fs=target_fs,
                    default_seizure_duration=default_seizure_duration,
                    include_subclinical=include_subclinical,
                    external_annotations=ext_df,
                    source_filename=trc_file.name,
                )
                if written > 0:
                    summary["converted"] += written
                    next_run += written
                    any_run_present = True
            except Exception as exc:
                if not continue_on_error:
                    raise
                summary["failed"].append((str(trc_file), f"{type(exc).__name__}: {exc}"))
                next_run += 1

        if any_run_present:
            subject_id_map[f"sub-{subject}"] = orig_folder_name
            # Incrementally persist metadata so interrupted runs remain valid BIDS
            save_vienna_metadata(
                bidsConverter, subject_id_map, merge_existing=resume
            )

    save_vienna_metadata(bidsConverter, subject_id_map, merge_existing=resume)
    return summary


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description=(
            "Convert a local Vienna Scalp EEG dataset (.TRC) to BIDS format "
            "(read-only on raw input files)."
        )
    )
    parser.add_argument(
        "--input-dir",
        type=Path,
        required=True,
        help="Read-only local directory containing raw Vienna .TRC folders.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Target output directory for the BIDS dataset.",
    )
    parser.add_argument(
        "--target-fs",
        type=int,
        default=256,
        help="Target sampling frequency in Hz (default: 256).",
    )
    parser.add_argument(
        "--default-seizure-duration",
        type=float,
        default=30.0,
        help="Fallback duration (seconds) for point-only seizure notes (default: 30.0).",
    )
    parser.add_argument(
        "--include-subclinical",
        action="store_true",
        help="Include subclinical/uncertain Note annotations (e.g. 'subklin. Muster?').",
    )
    parser.add_argument(
        "--annotations-file",
        type=Path,
        default=None,
        help="Optional external CSV/TSV ground-truth seizure annotation table.",
    )
    parser.add_argument(
        "--subjects",
        type=int,
        nargs="+",
        default=None,
        help="Optional subset of numeric subject IDs to convert (e.g. --subjects 1 13).",
    )
    parser.add_argument(
        "--no-resume",
        "--overwrite",
        dest="no_resume",
        action="store_true",
        help="Overwrite existing BIDS outputs instead of skipping completed runs.",
    )
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="Log failing .TRC files and continue converting remaining recordings.",
    )
    args = parser.parse_args()
    result = convert(
        root=args.input_dir,
        outDir=args.output_dir,
        target_fs=args.target_fs,
        default_seizure_duration=args.default_seizure_duration,
        include_subclinical=args.include_subclinical,
        annotations_file=args.annotations_file,
        subjects=args.subjects,
        resume=not args.no_resume,
        continue_on_error=args.continue_on_error,
    )
    print(
        f"Vienna BIDS conversion finished: converted={result['converted']}, "
        f"skipped={result['skipped']}, failed={len(result['failed'])}"
    )
    for trc_path, err in result["failed"]:
        print(f"  FAILED {trc_path}: {err}")
