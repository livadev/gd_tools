# Google Drive Sequential Downloader

## Installation

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
```

## Usage

Add one Google Drive file URL per line to `links.txt`, then run:

```bash
python3 downloader.py
```

Completed downloads are moved to `downloads/`.
Google Drive temporary `.part` files and staging downloads are kept in:

```text
downloads/.downloader/partial/
```

State files are stored in `downloads/.downloader/state/`, and logs in `logs/`.

Supported individual-file links include `/file/d/FILE_ID/view`, `/open?id=FILE_ID`,
and `/uc?id=FILE_ID`. Folder links are not supported. Files must be accessible
to gdown, usually through Google Drive's "Anyone with the link" sharing option.

`gdown` handles Drive confirmation pages and can resume downloads in supported
cases. Resume is subject to Google Drive and gdown behavior.
