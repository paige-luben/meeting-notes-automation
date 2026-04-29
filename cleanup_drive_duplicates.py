#!/usr/bin/env python3
"""
One-time cleanup script: remove duplicate and junk files from
Monarch Technology-Shared > 0) Admin > Meeting Notes > YYYY-MM folders.

Usage:
    python cleanup_drive_duplicates.py              # dry-run (default)
    python cleanup_drive_duplicates.py --delete     # actually delete files
"""

import sys
import re
import hashlib
from pathlib import Path
from collections import defaultdict

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

# ── Config ────────────────────────────────────────────────────────────────────

BASE_DIR = Path(__file__).parent
GOOGLE_TOKEN_PATH = BASE_DIR / 'token.json'
GOOGLE_CREDS_PATH = BASE_DIR / 'credentials.json'
GOOGLE_SCOPES = [
    'https://www.googleapis.com/auth/gmail.readonly',
    'https://www.googleapis.com/auth/drive',
]

SHARED_DRIVE_NAME = 'Monarch Technology-Shared'
ADMIN_FOLDER = '0) Admin'
MEETING_NOTES_FOLDER = 'Meeting Notes'
TARGET_MONTHS = ['2026-02', '2026-03', '2026-04']

# Junk patterns: SlackHuddle files that are clearly not real transcripts
JUNK_PATTERNS = [
    r'_SlackHuddle_imagepng$',
    r'_SlackHuddle_imingif$',
    r'_SlackHuddle_IMG_',
    r'_SlackHuddle_Screenshot-',
    r'_SlackHuddle_localhost',
    r'_SlackHuddle_.*\.(png|jpg|jpeg|gif|svg|bmp|webp|heic|mp4|mov)',
]

# ── Google Auth ───────────────────────────────────────────────────────────────

def get_drive_service():
    creds = None
    if GOOGLE_TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(GOOGLE_TOKEN_PATH), GOOGLE_SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            GOOGLE_TOKEN_PATH.write_text(creds.to_json())
        else:
            print("ERROR: No valid Google credentials. Run the main automation first to authenticate.")
            sys.exit(1)
    return build('drive', 'v3', credentials=creds, cache_discovery=False)

# ── Drive helpers ─────────────────────────────────────────────────────────────

def find_shared_drive(drive) -> str:
    resp = drive.drives().list(pageSize=50).execute()
    for d in resp.get('drives', []):
        if d['name'] == SHARED_DRIVE_NAME:
            return d['id']
    print(f"ERROR: Shared drive '{SHARED_DRIVE_NAME}' not found.")
    sys.exit(1)


def find_folder(drive, name: str, parent_id: str, drive_id: str) -> str | None:
    q = (
        f"name='{name}' "
        f"and mimeType='application/vnd.google-apps.folder' "
        f"and '{parent_id}' in parents "
        f"and trashed=false"
    )
    res = drive.files().list(
        q=q, fields='files(id,name)',
        supportsAllDrives=True, includeItemsFromAllDrives=True,
        driveId=drive_id, corpora='drive',
    ).execute()
    files = res.get('files', [])
    return files[0]['id'] if files else None


def list_files_in_folder(drive, folder_id: str, drive_id: str) -> list[dict]:
    """List all non-trashed files in a folder."""
    all_files = []
    page_token = None
    while True:
        resp = drive.files().list(
            q=f"'{folder_id}' in parents and trashed=false",
            fields='nextPageToken, files(id, name, createdTime, webViewLink)',
            supportsAllDrives=True, includeItemsFromAllDrives=True,
            driveId=drive_id, corpora='drive',
            pageSize=200, pageToken=page_token,
        ).execute()
        all_files.extend(resp.get('files', []))
        page_token = resp.get('nextPageToken')
        if not page_token:
            break
    return all_files

# ── Duplicate / junk detection ────────────────────────────────────────────────

def is_junk(filename: str) -> bool:
    for pat in JUNK_PATTERNS:
        if re.search(pat, filename, re.IGNORECASE):
            return True
    return False


def get_doc_text(drive, file_id: str) -> str | None:
    """Export a Google Doc as plain text. Returns None on error."""
    try:
        content = drive.files().export(fileId=file_id, mimeType='text/plain').execute()
        if isinstance(content, bytes):
            return content.decode('utf-8', errors='replace')
        return str(content)
    except Exception:
        return None


def content_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()[:16]


def find_deletions(drive, files: list[dict]) -> tuple[list[dict], list[dict]]:
    """Returns (junk_files, true_duplicate_files) to delete.

    For same-named files, exports the actual content and compares hashes.
    Keeps the version with the most content; deletes true duplicates and
    shorter versions.
    """
    junk = []
    non_junk = []

    for f in files:
        if is_junk(f['name']):
            junk.append(f)
        else:
            non_junk.append(f)

    # Group non-junk by name to find duplicates
    by_name: dict[str, list[dict]] = defaultdict(list)
    for f in non_junk:
        by_name[f['name']].append(f)

    duplicates = []
    for name, group in by_name.items():
        if len(group) <= 1:
            continue

        # Fetch content for each copy
        versions: list[tuple[dict, str, int]] = []  # (file, hash, char_count)
        for f in group:
            text = get_doc_text(drive, f['id'])
            if text is None:
                # Can't read it — treat as deletable (broken doc)
                versions.append((f, 'ERROR', 0))
            else:
                versions.append((f, content_hash(text), len(text.strip())))

        # Keep the version with the most content
        best = max(versions, key=lambda v: v[2])
        best_hash = best[1]
        best_id = best[0]['id']

        for file_info, h, sz in versions:
            if file_info['id'] == best_id:
                continue  # keep the best
            if h == best_hash:
                # True content duplicate of the best — safe to delete
                duplicates.append(file_info)
            else:
                # Different content but same name — shorter/older version
                duplicates.append(file_info)

    return junk, duplicates

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    do_delete = '--delete' in sys.argv
    mode = "DELETE MODE" if do_delete else "DRY RUN (pass --delete to actually remove)"
    print(f"\n{'='*60}")
    print(f"  Meeting Notes Drive Cleanup — {mode}")
    print(f"{'='*60}\n")

    drive = get_drive_service()
    drive_id = find_shared_drive(drive)
    print(f"Shared drive: {SHARED_DRIVE_NAME} ({drive_id})")

    admin_id = find_folder(drive, ADMIN_FOLDER, drive_id, drive_id)
    if not admin_id:
        print(f"ERROR: '{ADMIN_FOLDER}' folder not found.")
        return
    notes_id = find_folder(drive, MEETING_NOTES_FOLDER, admin_id, drive_id)
    if not notes_id:
        print(f"ERROR: '{MEETING_NOTES_FOLDER}' folder not found.")
        return

    total_junk = []
    total_dupes = []

    for month in TARGET_MONTHS:
        month_id = find_folder(drive, month, notes_id, drive_id)
        if not month_id:
            print(f"\n  {month}: folder not found — skipping")
            continue

        files = list_files_in_folder(drive, month_id, drive_id)
        print(f"\n  {month}: {len(files)} total files — checking content...")
        junk, dupes = find_deletions(drive, files)
        kept = len(files) - len(junk) - len(dupes)

        print(f"  {month}: keeping {kept}, deleting {len(junk)} junk + {len(dupes)} duplicates")

        if junk:
            print(f"    JUNK (will delete):")
            for f in junk:
                print(f"      - {f['name']}")
        if dupes:
            print(f"    DUPLICATES/OLDER VERSIONS (will delete, keeping best):")
            for f in dupes:
                print(f"      - {f['name']} (created {f['createdTime']})")

        total_junk.extend(junk)
        total_dupes.extend(dupes)

    to_delete = total_junk + total_dupes
    print(f"\n{'='*60}")
    print(f"  Summary: {len(total_junk)} junk + {len(total_dupes)} duplicates = {len(to_delete)} files to delete")
    print(f"{'='*60}\n")

    if not to_delete:
        print("Nothing to clean up!")
        return

    if do_delete:
        print("Deleting files...")
        for f in to_delete:
            try:
                drive.files().delete(fileId=f['id'], supportsAllDrives=True).execute()
                print(f"  Deleted: {f['name']}")
            except Exception as e:
                print(f"  ERROR deleting {f['name']}: {e}")
        print(f"\nDone! Deleted {len(to_delete)} files.")
    else:
        print("This was a dry run. Run with --delete to actually remove these files.")


if __name__ == '__main__':
    main()
