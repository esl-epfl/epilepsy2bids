# README

This dataset is a BIDS compatible version of the Vienna Scalp EEG Dataset (Koren et al., *Epilepsia* 2021). It reorganizes the Micromed `.TRC` recordings and embedded annotations to comply with the EEG-BIDS and HED-SCORE specifications:

- Metadata was organized according to EEG-BIDS (`dataset_description.json`, `participants.tsv`, `participants.json`, `events.json`, `*_eeg.json`, `*_channels.tsv`).
- EEG recordings originally sampled at 2048 Hz with 26 channels (23 scalp EEG + 3 auxiliary) were standardized to the 19 channels of the international 10-20 system, downsampled to 256 Hz, re-referenced to a common average montage, and stored as `.edf` files.
- Embedded Micromed event/annotation channels were converted to HED-SCORE compatible `*_events.tsv` files.

## Overview

### Project name

Vienna Scalp EEG Dataset (Koren et al. Epilepsia SzD 2021)

### Reference

Koren J, Hafner S, Feigl M, Baumgartner C. Systematic analysis and comparison of commercial seizure-detection software. *Epilepsia*. 2021;62(2):426–438.

### Description of the contents of the dataset

The original dataset contains anonymized long-term scalp EEG recordings in Micromed `.TRC` format from 81 subjects (`Epilepsia_1` to `Epilepsia_81`). Each BIDS subject folder (`sub-01` .. `sub-81`) preserves the original subject number and contains the converted `.edf` recordings, JSON sidecars, `*_channels.tsv`, and seizure event `*_events.tsv` files under `ses-01/eeg/`.

## Local Conversion Usage

The converter reads raw `.TRC` files directly from a local read-only directory without modifying or deleting any input files:

```bash
# 2-subject pilot run
python -m epilepsy2bids.bids.vienna.convert2bids \
    --input-dir /path/to/vienna/raw \
    --output-dir /path/to/vienna/bids_pilot \
    --subjects 1 13

# Full dataset conversion (resumes automatically; pass --overwrite / --no-resume to force rebuild)
python -m epilepsy2bids.bids.vienna.convert2bids \
    --input-dir /path/to/vienna/raw \
    --output-dir /path/to/vienna/bids \
    --continue-on-error
```
