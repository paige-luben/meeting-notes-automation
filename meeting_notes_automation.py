#!/usr/bin/env python3
"""
Meeting Notes Automation
========================
Pulls Slack Huddle transcripts and Zoom recording links (via Gmail)
and routes them to a Notion database and Google Drive.

Sources:
  - Slack: Huddle transcript VTT files from channels the bot is a member of
  - Gmail: Zoom "Meeting Assets" emails containing recording links
  - Zoom API: AI Companion summaries (enabled once admin provides credentials)

Destinations:
  - Notion: "Meeting Notes" database (auto-created if not found)
  - Google Drive: Admin > Meeting Notes > YYYY-MM > filename.txt
"""

import os
import re
import json
import base64
import logging
import requests
import urllib.parse
from datetime import datetime, timezone, timedelta
from pathlib import Path
from email.utils import parsedate_to_datetime

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from slack_sdk import WebClient as SlackClient
from slack_sdk.errors import SlackApiError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaInMemoryUpload

# ── Paths & Config ─────────────────────────────────────────────────────────────

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / '.env')

NOTION_TOKEN        = os.getenv('NOTION_TOKEN')
SLACK_TOKEN         = os.getenv('SLACK_BOT_TOKEN')
ZOOM_ACCOUNT_ID     = os.getenv('ZOOM_ACCOUNT_ID')
ZOOM_CLIENT_ID      = os.getenv('ZOOM_CLIENT_ID')
ZOOM_CLIENT_SECRET  = os.getenv('ZOOM_CLIENT_SECRET')

GOOGLE_CREDS_PATH   = BASE_DIR / 'credentials.json'
GOOGLE_TOKEN_PATH   = BASE_DIR / 'token.json'
PROCESSED_PATH      = BASE_DIR / 'processed.json'
LOG_DIR             = BASE_DIR / 'logs'

GOOGLE_SCOPES = [
    'https://www.googleapis.com/auth/gmail.readonly',
    'https://www.googleapis.com/auth/drive',
]

NOTION_API_VERSION          = '2022-06-28'
NOTION_DB_NAME              = 'Meeting Notes'
DRIVE_SHARED_DRIVE_NAME     = 'Monarch Technology-Shared'
DRIVE_ADMIN_FOLDER          = '0) Admin'
DRIVE_MEETING_NOTES_FOLDER  = 'Meeting Notes'

# ── Logging ────────────────────────────────────────────────────────────────────

LOG_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s  [%(levelname)s]  %(message)s',
    handlers=[
        logging.FileHandler(LOG_DIR / 'automation.log'),
        logging.StreamHandler(),
    ]
)
log = logging.getLogger(__name__)

# ── Processed-item Tracker ─────────────────────────────────────────────────────

def _load_processed() -> dict:
    if PROCESSED_PATH.exists():
        return json.loads(PROCESSED_PATH.read_text())
    return {'gmail': [], 'slack': [], 'zoom': []}

def _save_processed(data: dict):
    PROCESSED_PATH.write_text(json.dumps(data, indent=2))

def is_processed(category: str, item_id: str) -> bool:
    return item_id in _load_processed().get(category, [])

def mark_processed(category: str, item_id: str):
    data = _load_processed()
    data.setdefault(category, [])
    if item_id not in data[category]:
        data[category].append(item_id)
    _save_processed(data)

# ── Google Auth ────────────────────────────────────────────────────────────────

def get_google_services():
    """Authenticate with Google and return (gmail, drive) service objects."""
    creds = None
    if GOOGLE_TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(GOOGLE_TOKEN_PATH), GOOGLE_SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(
                str(GOOGLE_CREDS_PATH), GOOGLE_SCOPES
            )
            creds = flow.run_local_server(port=0)
        GOOGLE_TOKEN_PATH.write_text(creds.to_json())

    gmail = build('gmail', 'v1', credentials=creds, cache_discovery=False)
    drive = build('drive', 'v3', credentials=creds, cache_discovery=False)
    return gmail, drive

# ── Notion (direct REST API — no SDK dependency) ───────────────────────────────

def _notion_headers() -> dict:
    return {
        'Authorization': f'Bearer {NOTION_TOKEN}',
        'Notion-Version': NOTION_API_VERSION,
        'Content-Type': 'application/json',
    }

def _notion_get(path: str) -> dict:
    r = requests.get(f'https://api.notion.com/v1{path}', headers=_notion_headers())
    r.raise_for_status()
    return r.json()

def _notion_post(path: str, body: dict) -> dict:
    r = requests.post(f'https://api.notion.com/v1{path}', headers=_notion_headers(), json=body)
    if not r.ok:
        log.error(f"Notion API error {r.status_code} on {path}: {r.text[:500]}")
        r.raise_for_status()
    return r.json()


def get_or_create_notion_database() -> str | None:
    """Return the ID of the Meeting Notes database, creating it if needed."""

    # Search for an existing database named Meeting Notes
    data = _notion_post('/search', {
        'query': NOTION_DB_NAME,
        'filter': {'value': 'page', 'property': 'object'},
    })

    # Look through pages for one that is a database (has 'properties' key with title type)
    # Also look for a parent page to create our database under
    parent_page_id = None
    for item in data.get('results', []):
        if item.get('object') == 'page':
            if not parent_page_id:
                parent_page_id = item['id']

    # Also search with no filter to catch database objects
    data2 = _notion_post('/search', {'query': NOTION_DB_NAME})
    for item in data2.get('results', []):
        if item.get('object') == 'database':
            titles = item.get('title', [])
            if titles and titles[0].get('plain_text', '').lower() == NOTION_DB_NAME.lower():
                log.info(f"Found existing Notion database: {item['id']}")
                return item['id']

    # Find a parent page if we don't have one yet
    if not parent_page_id:
        all_pages = _notion_post('/search', {'filter': {'value': 'page', 'property': 'object'}})
        for item in all_pages.get('results', []):
            if item.get('object') == 'page':
                parent_page_id = item['id']
                break

    if not parent_page_id:
        log.error("No accessible Notion pages found. Share at least one page with the integration.")
        return None

    log.info(f"Creating Meeting Notes database under page: {parent_page_id}")

    db = _notion_post('/databases', {
        'parent': {'type': 'page_id', 'page_id': parent_page_id},
        'title': [{'type': 'text', 'text': {'content': NOTION_DB_NAME}}],
        'properties': {
            'Meeting Title':       {'title': {}},
            'Date':                {'date': {}},
            'Source':              {
                'select': {
                    'options': [
                        {'name': 'Zoom',         'color': 'blue'},
                        {'name': 'Slack Huddle', 'color': 'green'},
                    ]
                }
            },
            'Attendees':           {'rich_text': {}},
            'Recording Link':      {'url': {}},
            'Summary':             {'url': {}},
        }
    })

    db_id = db['id']
    log.info(f"Created new Notion database: {db_id}")
    return db_id


def _sanitize(text: str) -> str:
    """Remove characters Notion rejects (null bytes, surrogates, etc.)."""
    return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]', '', text)

def _text_chunks(text: str, size: int = 1900) -> list[dict]:
    """Split long text into Notion rich_text elements."""
    return [
        {'type': 'text', 'text': {'content': text[i:i+size]}}
        for i in range(0, len(text), size)
    ] or [{'type': 'text', 'text': {'content': ''}}]


def push_to_notion(
    db_id: str,
    title: str,
    date_str: str,
    source: str,
    attendees: str = '',
    content: str = '',
    summary: str = '',
    recording_link: str | None = None,
    drive_filename: str = '',
    datetime_str: str = '',
):
    """Create a new page in the Meeting Notes Notion database."""
    title        = _sanitize(title)
    attendees    = _sanitize(attendees)
    summary      = _sanitize(summary)
    content      = _sanitize(content)
    drive_filename = _sanitize(drive_filename)

    properties: dict = {
        'Meeting Title': {'title': _text_chunks(title[:255])},
        'Date & Time':   {'date':  {'start': datetime_str or date_str}},
        'Source':        {'select': {'name': source}},
    }
    if attendees:
        properties['Attendees'] = {'rich_text': _text_chunks(attendees[:2000])}
    if recording_link:
        properties['Recording Link'] = {'url': recording_link}
    if drive_filename:
        properties['Summary'] = {'url': drive_filename}

    # Page body: just a recording link bookmark if available.
    # Full content lives in Google Drive — linked via 'Full Notes in Drive' property.
    body_blocks: list[dict] = []
    if recording_link:
        body_blocks.append({
            'object': 'block', 'type': 'bookmark',
            'bookmark': {'url': recording_link}
        })

    _notion_post('/pages', {
        'parent': {'database_id': db_id},
        'properties': properties,
        'children': body_blocks,
    })

    log.info(f"  → Notion: '{title}'")

# ── Google Drive ───────────────────────────────────────────────────────────────

_shared_drive_id: str | None = None

def _get_shared_drive_id(drive) -> str | None:
    """Find the Monarch Technology-Shared drive ID."""
    global _shared_drive_id
    if _shared_drive_id:
        return _shared_drive_id
    resp = drive.drives().list(pageSize=50).execute()
    for d in resp.get('drives', []):
        if d['name'] == DRIVE_SHARED_DRIVE_NAME:
            _shared_drive_id = d['id']
            log.info(f"Found shared drive: {DRIVE_SHARED_DRIVE_NAME} ({_shared_drive_id})")
            return _shared_drive_id
    log.error(f"Shared drive '{DRIVE_SHARED_DRIVE_NAME}' not found. Check the name matches exactly.")
    return None


def _get_or_create_folder(drive, name: str, parent_id: str, drive_id: str) -> str:
    """Find or create a folder, supporting shared drives."""
    q = (
        f"name='{name}' "
        f"and mimeType='application/vnd.google-apps.folder' "
        f"and '{parent_id}' in parents "
        f"and trashed=false"
    )
    res = drive.files().list(
        q=q,
        fields='files(id,name)',
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
        driveId=drive_id,
        corpora='drive',
    ).execute()
    files = res.get('files', [])
    if files:
        return files[0]['id']

    meta = {
        'name': name,
        'mimeType': 'application/vnd.google-apps.folder',
        'parents': [parent_id],
    }
    folder = drive.files().create(
        body=meta, fields='id', supportsAllDrives=True
    ).execute()
    log.info(f"  → Drive: created folder '{name}'")
    return folder['id']


def upload_to_drive(drive, filename: str, content: str, date_str: str):
    """Upload content to Monarch Technology-Shared > 0) Admin > Meeting Notes > YYYY-MM.

    If a file with the same name already exists in the target folder,
    returns the existing file's link instead of creating a duplicate.
    """
    drive_id = _get_shared_drive_id(drive)
    if not drive_id:
        log.error("Cannot upload — shared drive not found.")
        return None

    month    = date_str[:7]
    admin_id = _get_or_create_folder(drive, DRIVE_ADMIN_FOLDER, drive_id, drive_id)
    notes_id = _get_or_create_folder(drive, DRIVE_MEETING_NOTES_FOLDER, admin_id, drive_id)
    month_id = _get_or_create_folder(drive, month, notes_id, drive_id)

    # Check for existing file with the same name to avoid duplicates
    q = (
        f"name='{filename.replace(chr(39), chr(92)+chr(39))}' "
        f"and '{month_id}' in parents "
        f"and trashed=false"
    )
    existing = drive.files().list(
        q=q, fields='files(id,webViewLink)',
        supportsAllDrives=True, includeItemsFromAllDrives=True,
        driveId=drive_id, corpora='drive',
    ).execute().get('files', [])
    if existing:
        link = existing[0].get('webViewLink', '')
        log.info(f"  → Drive: '{filename}' already exists — skipping upload")
        return link

    # Upload as HTML so Drive converts it to a formatted Google Doc
    media = MediaInMemoryUpload(content.encode('utf-8'), mimetype='text/html', resumable=False)
    f = drive.files().create(
        body={
            'name': filename,
            'parents': [month_id],
            'mimeType': 'application/vnd.google-apps.document',
        },
        media_body=media,
        fields='id,webViewLink',
        supportsAllDrives=True,
    ).execute()
    link = f.get('webViewLink', '')
    log.info(f"  → Drive: created Google Doc '{filename}'")
    return link

# ── Helpers ────────────────────────────────────────────────────────────────────

def _safe_filename(text: str, max_len: int = 60) -> str:
    return re.sub(r'[^\w\s-]', '', text).strip().replace(' ', '-')[:max_len]

# ── Gmail / Zoom Recording Emails ──────────────────────────────────────────────

def _decode_body(payload: dict) -> str:
    """Recursively extract plain-text body from a Gmail message payload."""
    if 'parts' in payload:
        for part in payload['parts']:
            text = _decode_body(part)
            if text:
                return text
    mime = payload.get('mimeType', '')
    data = payload.get('body', {}).get('data', '')
    if not data:
        return ''
    decoded = base64.urlsafe_b64decode(data).decode('utf-8', errors='ignore')
    if mime == 'text/plain':
        return decoded
    if mime == 'text/html':
        return re.sub(r'<[^>]+>', ' ', decoded)
    return ''


def _extract_zoom_link(text: str) -> str | None:
    match = re.search(
        r'https://[a-zA-Z0-9.\-]*zoom\.us/(?:rec/share|recording)/[^\s<>"\']+',
        text
    )
    return match.group(0) if match else None


def _clean_zoom_title(subject: str, date_str: str = '') -> str:
    # Remove boilerplate from Zoom email subjects
    title = re.sub(r'(?i)meeting assets? for ', '', subject)
    title = re.sub(r'(?i)^\s*for\s+', '', title)
    title = re.sub(r'(?i)\s+are ready!?$', '', title)
    title = re.sub(r'(?i)\b(your|cloud|recording|is|now|available|has been processed)\b', '', title)
    title = re.sub(r'\s+', ' ', title).strip(' -–:')
    title = title or 'Zoom Meeting'
    if date_str:
        # Format date as M/D/YYYY for display
        try:
            dt = datetime.strptime(date_str, '%Y-%m-%d')
            title = f"{title} — {dt.strftime('%-m/%-d/%Y')}"
        except Exception:
            pass
    return title


def _extract_zoom_summary_from_email(body: str) -> str:
    """Extract AI Companion summary text from a Zoom summary email body."""
    soup = BeautifulSoup(body, 'html.parser')
    plain = soup.get_text(separator='\n', strip=True)

    # Try to find the summary section — Zoom formats it with headers like
    # "Meeting Summary", "Summary", "Key Points", "Action Items", "Next Steps"
    section_headers = [
        'Meeting Summary', 'Summary', 'Quick Recap', 'Key Points',
        'Action Items', 'Next Steps', 'Takeaways',
    ]
    lines = plain.splitlines()
    in_summary = False
    summary_lines = []

    for line in lines:
        stripped = line.strip()
        if not in_summary:
            for hdr in section_headers:
                if stripped.lower().startswith(hdr.lower()):
                    in_summary = True
                    break
        else:
            # Stop at common footers
            if any(stripped.lower().startswith(s) for s in [
                'view recording', 'join zoom', 'unsubscribe', 'manage your',
                'zoom video communications', '©', 'click here',
            ]):
                break
            summary_lines.append(stripped)

    if summary_lines:
        return '\n'.join(summary_lines).strip()

    # Fallback: return everything after the greeting, up to 3000 chars
    start = max(plain.find('\n', plain.find('Hi ') + 1), 0) if 'Hi ' in plain else 0
    snippet = plain[start:start + 3000].strip()
    return snippet


_zoom_user_id: str = ''

def _get_zoom_user_id(zoom_headers: dict) -> str:
    """Return cached user ID (populated from meeting summaries list — no extra scope needed)."""
    return _zoom_user_id


def _find_zoom_meeting_id_by_topic(topic: str, date_str: str, zoom_headers: dict) -> str:
    """Search past meetings report for a meeting matching topic+date. Returns meeting_id or ''."""
    try:
        dt      = datetime.strptime(date_str, '%Y-%m-%d')
        from_dt = (dt - timedelta(days=1)).strftime('%Y-%m-%d')
        to_dt   = (dt + timedelta(days=1)).strftime('%Y-%m-%d')
    except Exception:
        return ''
    user_id = _get_zoom_user_id(zoom_headers)
    if not user_id:
        return ''
    resp = requests.get(
        f'https://api.zoom.us/v2/report/users/{user_id}/meetings',
        headers=zoom_headers,
        params={'from': from_dt, 'to': to_dt, 'page_size': 300, 'type': 'past'},
    )
    if not resp.ok:
        log.warning(f"Zoom meetings report API {resp.status_code} for {topic} ({date_str}): {resp.text[:300]}")
        return ''
    topic_lower = topic.lower()
    for m in resp.json().get('meetings', []):
        m_topic = (m.get('topic') or '').lower()
        if m_topic == topic_lower or topic_lower in m_topic or m_topic in topic_lower:
            return str(m.get('id', ''))
    return ''


# Known Zoom display name corrections (wrong → correct)
_NAME_CORRECTIONS = {
    'qrquartel':  'Quinton Quartel',
    'quartq01':   'Quinton Quartel',
    'quinton qrquartel': 'Quinton Quartel',
}

def _correct_name(name: str) -> str:
    return _NAME_CORRECTIONS.get(name.lower(), name)


def _get_zoom_participants(meeting_id: str, zoom_headers: dict, uuid: str = '') -> str:
    """Return a comma-separated string of participant display names for a meeting.

    Prefers UUID (double-encoded) to identify the specific meeting instance,
    which is important for recurring meetings like a Personal Meeting Room.
    """
    if not meeting_id and not uuid:
        return ''
    # Use double-encoded UUID when available — uniquely identifies this instance
    if uuid:
        identifier = urllib.parse.quote(urllib.parse.quote(uuid, safe=''), safe='')
    else:
        identifier = meeting_id
    resp = requests.get(
        f'https://api.zoom.us/v2/report/meetings/{identifier}/participants',
        headers=zoom_headers,
        params={'page_size': 300},
    )
    if not resp.ok:
        if resp.status_code not in (400, 404):
            log.warning(f"Zoom participants API {resp.status_code} for meeting {identifier}")
        return ''
    participants = resp.json().get('participants', [])
    # Deduplicate by name (same person may rejoin), apply known corrections
    names = list(dict.fromkeys(
        _correct_name(p.get('name') or p.get('user_name', ''))
        for p in participants
        if (p.get('name') or p.get('user_name', ''))
    ))
    return ', '.join(names)


def _get_zoom_summaries_from_api() -> dict:
    """
    Query both the meeting_summaries endpoint AND the recordings endpoint.
    Returns a dict keyed by meeting topic (lowercased) →
        {'text': str, 'attendees': str, 'uuid': str, 'meeting_id': str}
    """
    token = _get_zoom_token()
    if not token:
        return {}

    headers = {'Authorization': f'Bearer {token}'}
    summaries_by_topic: dict = {}

    end_date   = datetime.now().strftime('%Y-%m-%d')
    start_date = (datetime.now() - timedelta(days=90)).strftime('%Y-%m-%d')

    # 1. meeting_summaries list endpoint (key is 'summaries', not 'meeting_summaries')
    resp = requests.get(
        'https://api.zoom.us/v2/meetings/meeting_summaries',
        headers=headers,
        params={'from': start_date, 'to': end_date, 'page_size': 300},
    )
    if resp.ok:
        data = resp.json()
        summaries_list = data.get('summaries', [])
        log.info(f"Zoom meeting_summaries API: {len(summaries_list)} summaries found")
        for s in summaries_list:
            # Cache the host user ID from the first summary (avoids needing user:read scope)
            if not _zoom_user_id and s.get('meeting_host_id'):
                globals()['_zoom_user_id'] = s['meeting_host_id']
                log.info(f"  Resolved Zoom user ID from summaries: {_zoom_user_id}")

            topic      = (s.get('meeting_topic') or '').strip()
            uuid       = s.get('meeting_uuid', '')
            meeting_id = str(s.get('meeting_id', ''))
            start_time = s.get('meeting_start_time', '')
            if not uuid:
                continue
            try:
                date_str = datetime.fromisoformat(start_time.replace('Z', '+00:00')).strftime('%Y-%m-%d')
            except Exception:
                date_str = datetime.now().strftime('%Y-%m-%d')
            # Fetch full summary detail (UUID must be double URL-encoded)
            encoded_uuid = urllib.parse.quote(urllib.parse.quote(uuid, safe=''), safe='')
            detail_resp = requests.get(
                f'https://api.zoom.us/v2/meetings/{encoded_uuid}/meeting_summary',
                headers=headers,
            )
            if not detail_resp.ok:
                log.warning(f"Could not fetch summary detail for {topic}: {detail_resp.status_code}")
                continue
            detail = detail_resp.json()
            overview = detail.get('summary_overview', '')
            items    = detail.get('summary_details', [])
            sections = '\n\n'.join(
                f"**{i.get('label', '')}**\n{i.get('summary', '')}"
                for i in items
            )
            next_steps_list = detail.get('next_steps', [])
            if isinstance(next_steps_list, list):
                next_steps = '\n'.join(
                    (ns.get('description') if isinstance(ns, dict) else str(ns))
                    for ns in next_steps_list
                )
            else:
                next_steps = str(next_steps_list)
            full = '\n\n'.join(filter(None, [overview, sections, f"Next Steps:\n{next_steps}" if next_steps else '']))

            # Use UUID to get participants for this specific meeting instance
            attendees = _get_zoom_participants(meeting_id, headers, uuid=uuid)

            if topic and full:
                # Key by (topic, date) so same meeting room on different days don't collide
                key = f"{topic.lower()}|{date_str}"
                summaries_by_topic[key] = {
                    'text': full,
                    'attendees': attendees,
                    'uuid': uuid,
                    'meeting_id': meeting_id,
                    'date_str': date_str,
                }
                log.info(f"  Fetched summary for: {topic} ({date_str})" + (f" ({attendees})" if attendees else ""))
    else:
        log.warning(f"Zoom meeting_summaries API: {resp.status_code} {resp.text[:200]}")

    # 2. Recordings endpoint — look for SUMMARY file type in each recording's files
    #    Try account-level first (Server-to-Server OAuth), fall back to user-level
    for url in [
        f'https://api.zoom.us/v2/accounts/{ZOOM_ACCOUNT_ID}/recordings',
        'https://api.zoom.us/v2/users/me/recordings',
    ]:
        resp2 = requests.get(
            url, headers=headers,
            params={'from': start_date, 'to': end_date, 'page_size': 300},
        )
        if resp2.ok:
            meetings = resp2.json().get('meetings', [])
            log.info(f"Zoom recordings API ({url.split('/')[-2]}): {len(meetings)} meetings")
            for meeting in meetings:
                topic = (meeting.get('topic') or '').strip()
                for rf in meeting.get('recording_files', []):
                    rec_type = rf.get('recording_type', '').lower()
                    file_type = rf.get('file_type', '').upper()
                    if rec_type == 'summary' or file_type == 'SUMMARY':
                        dl_url = rf.get('download_url', '')
                        if dl_url:
                            r = requests.get(dl_url, headers=headers)
                            if r.ok and topic:
                                summaries_by_topic[topic.lower()] = r.text[:5000]
                            break
            break  # stop after first successful endpoint
        elif resp2.status_code == 401:
            log.warning(f"Zoom recordings API unauthorized at {url} — missing cloud_recording scope?")
        else:
            log.warning(f"Zoom recordings API {resp2.status_code} at {url}: {resp2.text[:200]}")

    return summaries_by_topic


def _extract_zoom_link_with_pwd(payload: dict) -> str | None:
    """Extract Zoom recording link with ?pwd= hash from email HTML href attribute."""
    def search_parts(p):
        if 'parts' in p:
            for part in p['parts']:
                result = search_parts(part)
                if result:
                    return result
        mime = p.get('mimeType', '')
        data = p.get('body', {}).get('data', '')
        if not data or mime != 'text/html':
            return None
        html = base64.urlsafe_b64decode(data).decode('utf-8', errors='ignore')
        soup = BeautifulSoup(html, 'html.parser')
        for a in soup.find_all('a', href=True):
            href = a['href']
            if re.search(r'zoom\.us/(?:rec/share|recording)/', href):
                return href
        return None
    return search_parts(payload)


def process_zoom_emails(gmail, drive, db_id: str, api_summaries: dict) -> set:
    """
    Search Gmail for Zoom recording emails and push to Notion + Drive.
    Returns a set of (normalized_topic, date_str) pairs that were successfully processed,
    so process_zoom_summaries can skip duplicates.
    """
    query = 'from:no-reply@zoom.us (subject:"meeting assets" OR subject:"recording")'
    res = gmail.users().messages().list(userId='me', q=query, maxResults=200).execute()
    messages = res.get('messages', [])

    if not messages:
        log.info("No Zoom recording emails found.")
        return set()

    processed_topics: set = set()   # (normalized_topic, date_str) — to avoid inter-function dups
    seen_topic_dates: set = set()   # deduplicate multiple emails for the same meeting

    new_count = 0
    for ref in messages:
        msg_id = ref['id']
        if is_processed('gmail', msg_id):
            continue

        msg = gmail.users().messages().get(userId='me', id=msg_id, format='full').execute()
        headers_map = {h['name']: h['value'] for h in msg['payload']['headers']}

        subject     = headers_map.get('Subject', '')
        date_header = headers_map.get('Date', '')

        try:
            dt           = parsedate_to_datetime(date_header)
            date_str     = dt.strftime('%Y-%m-%d')
            datetime_str = dt.isoformat()
        except Exception:
            date_str     = datetime.now().strftime('%Y-%m-%d')
            datetime_str = date_str

        body           = _decode_body(msg['payload'])
        recording_link = _extract_zoom_link_with_pwd(msg['payload']) or _extract_zoom_link(body)
        title          = _clean_zoom_title(subject, date_str)
        meeting_name   = re.sub(r'(?i)meeting assets? for |are ready!?', '', subject).strip()

        # Deduplicate: same meeting can generate multiple recording emails
        topic_date_key = (meeting_name.lower(), date_str)
        if topic_date_key in seen_topic_dates:
            mark_processed('gmail', msg_id)  # mark so we don't revisit
            log.info(f"Skipping duplicate recording email: {subject}")
            continue
        seen_topic_dates.add(topic_date_key)

        # Extract duration and passcode
        soup_body = BeautifulSoup(body, 'html.parser')
        plain = soup_body.get_text(separator='\n', strip=True)
        duration_match = re.search(r'Duration[:\s]+(\d+:\d+:\d+)', plain)
        passcode_match = re.search(r'Passcode[:\s]+(\S+)', plain)
        duration = duration_match.group(1) if duration_match else ''
        passcode = passcode_match.group(1) if passcode_match else ''

        # Look up AI summary + attendees — match by (topic, date) first, then topic-only fallback
        exact_key = f"{meeting_name.lower()}|{date_str}"
        match = api_summaries.get(exact_key)
        if not match:
            # Partial topic match on same date
            for key, val in api_summaries.items():
                key_topic, key_date = key.rsplit('|', 1) if '|' in key else (key, '')
                if key_date == date_str and (key_topic in meeting_name.lower() or meeting_name.lower() in key_topic):
                    match = val
                    break
        if not match:
            # Last resort: topic match ignoring date
            for key, val in api_summaries.items():
                key_topic = key.rsplit('|', 1)[0] if '|' in key else key
                if key_topic in meeting_name.lower() or meeting_name.lower() in key_topic:
                    match = val
                    break
        ai_summary = match['text'] if match else ''
        attendees  = match['attendees'] if match else ''

        # Fallback: for meetings with no AI summary, try to find participants via report API
        if not attendees:
            zoom_token = _get_zoom_token()
            if zoom_token:
                zh = {'Authorization': f'Bearer {zoom_token}'}
                fallback_id = _find_zoom_meeting_id_by_topic(meeting_name, date_str, zh)
                if fallback_id:
                    attendees = _get_zoom_participants(fallback_id, zh)

        summary_html = (
            f'<h2>AI Companion Summary</h2><pre>{ai_summary}</pre>'
            if ai_summary else
            '<p><em>No AI Companion summary available for this recording.</em></p>'
        )

        content = f"""<h1>{title}</h1>
<p><strong>Date:</strong> {date_str}</p>
{f'<p><strong>Attendees:</strong> {attendees}</p>' if attendees else ''}
{f'<p><strong>Duration:</strong> {duration}</p>' if duration else ''}
{f'<p><strong>Recording:</strong> <a href="{recording_link}">{recording_link}</a></p>' if recording_link else ''}
{f'<p><strong>Passcode:</strong> {passcode}</p>' if passcode else ''}
{summary_html}"""

        filename = f"{date_str}_Zoom_{_safe_filename(title)}"
        try:
            drive_link = upload_to_drive(drive, filename, content, date_str)
        except Exception as e:
            log.warning(f"Drive upload failed for '{title}': {e} — continuing without Drive doc")
            drive_link = None
        push_to_notion(
            db_id, title, date_str, 'Zoom',
            attendees=attendees,
            content=content,
            recording_link=recording_link,
            drive_filename=drive_link or '',
            datetime_str=datetime_str,
        )
        mark_processed('gmail', msg_id)
        processed_topics.add(topic_date_key)
        new_count += 1
        log.info(f"Processed Zoom email: {subject}" + (" [+summary]" if ai_summary else ""))

    log.info(f"Zoom emails: {new_count} new item(s) processed.")
    return processed_topics


# ── Zoom API — AI Companion Summaries ──────────────────────────────────────────

def _get_zoom_token() -> str | None:
    if not all([ZOOM_ACCOUNT_ID, ZOOM_CLIENT_ID, ZOOM_CLIENT_SECRET]):
        return None
    url  = f'https://zoom.us/oauth/token?grant_type=account_credentials&account_id={ZOOM_ACCOUNT_ID}'
    resp = requests.post(url, auth=(ZOOM_CLIENT_ID, ZOOM_CLIENT_SECRET))
    if resp.ok:
        return resp.json().get('access_token')
    log.warning(f"Zoom token error: {resp.status_code} {resp.text}")
    return None


def process_zoom_summaries(drive, db_id: str, api_summaries: dict, skip_topics: set):
    """
    Create Notion + Drive entries for AI Companion summaries that were NOT already
    handled by process_zoom_emails (i.e. meetings with no recording email).
    """
    token = _get_zoom_token()
    if not token:
        log.info("Zoom API credentials not configured — skipping AI summaries.")
        return

    headers = {'Authorization': f'Bearer {token}'}
    end_date   = datetime.now().strftime('%Y-%m-%d')
    start_date = (datetime.now() - timedelta(days=90)).strftime('%Y-%m-%d')
    resp = requests.get(
        'https://api.zoom.us/v2/meetings/meeting_summaries',
        headers=headers,
        params={'from': start_date, 'to': end_date, 'page_size': 300},
    )
    if not resp.ok:
        log.warning(f"Zoom summaries API error: {resp.status_code} {resp.text[:300]}")
        return

    summaries_list = resp.json().get('summaries', [])
    log.info(f"Zoom API returned {len(summaries_list)} meeting summary/summaries.")
    new_count = 0

    for s in summaries_list:
        uuid       = s.get('meeting_uuid', '')
        meeting_id = str(s.get('meeting_id') or uuid)
        if not meeting_id or is_processed('zoom', meeting_id):
            continue

        topic      = s.get('meeting_topic') or 'Zoom Meeting'
        start_time = s.get('meeting_start_time', '')
        try:
            dt           = datetime.fromisoformat(start_time.replace('Z', '+00:00'))
            date_str     = dt.strftime('%Y-%m-%d')
            display_date = dt.strftime('%-m/%-d/%Y')
            datetime_str = dt.isoformat()
        except Exception:
            date_str     = datetime.now().strftime('%Y-%m-%d')
            display_date = date_str
            datetime_str = date_str

        # Skip if already handled by process_zoom_emails
        # Check ±1 day since recording emails often arrive the day after the meeting
        topic_lower = topic.lower()
        try:
            dt_obj = datetime.strptime(date_str, '%Y-%m-%d')
            nearby_dates = {date_str,
                            (dt_obj + timedelta(days=1)).strftime('%Y-%m-%d'),
                            (dt_obj - timedelta(days=1)).strftime('%Y-%m-%d')}
        except Exception:
            nearby_dates = {date_str}
        if any((topic_lower, d) in skip_topics for d in nearby_dates):
            log.info(f"Skipping summary (already have recording entry): {topic} {date_str}")
            mark_processed('zoom', meeting_id)
            continue

        title = f"{topic} — {display_date}"

        # Reuse the pre-fetched summary+attendees from api_summaries (keyed by topic|date)
        exact_key = f"{topic.lower()}|{date_str}"
        match = api_summaries.get(exact_key, api_summaries.get(topic.lower(), {}))
        summary_text = match.get('text', '')
        attendees    = match.get('attendees', '')

        # If not in pre-fetched cache, fetch now (fallback)
        if not summary_text:
            encoded_uuid = urllib.parse.quote(urllib.parse.quote(uuid, safe=''), safe='')
            detail_resp = requests.get(
                f'https://api.zoom.us/v2/meetings/{encoded_uuid}/meeting_summary',
                headers=headers,
            )
            if detail_resp.ok:
                detail   = detail_resp.json()
                overview = detail.get('summary_overview', '')
                items    = detail.get('summary_details', [])
                next_steps_raw = detail.get('next_steps', [])
                next_steps = '\n'.join(
                    (ns.get('description') if isinstance(ns, dict) else str(ns))
                    for ns in (next_steps_raw if isinstance(next_steps_raw, list) else [])
                )
                summary_text = '\n\n'.join(filter(None, [
                    overview,
                    '\n\n'.join(f"**{i.get('label','')}**\n{i.get('summary','')}" for i in items),
                    f"Next Steps:\n{next_steps}" if next_steps else '',
                ]))
                attendees = _get_zoom_participants(meeting_id, headers)

        sections_html = ''
        for chunk in summary_text.split('\n\n'):
            if chunk.startswith('**') and '**\n' in chunk:
                label, body = chunk.split('**\n', 1)
                sections_html += f'<h3>{label.strip("*")}</h3><p>{body}</p>'
            elif chunk:
                sections_html += f'<p>{chunk}</p>'

        content = f"""<h1>{title}</h1>
<p><strong>Date:</strong> {date_str}</p>
{f'<p><strong>Attendees:</strong> {attendees}</p>' if attendees else ''}
<h2>AI Companion Summary</h2>
{sections_html or '<p><em>No summary content available.</em></p>'}"""

        filename   = f"{date_str}_Zoom-Summary_{_safe_filename(title)}"
        drive_link = upload_to_drive(drive, filename, content, date_str)
        push_to_notion(
            db_id, title, date_str, 'Zoom',
            attendees=attendees,
            content=content,
            drive_filename=drive_link or '',
            datetime_str=datetime_str,
        )
        mark_processed('zoom', meeting_id)
        new_count += 1
        log.info(f"Processed Zoom AI summary: {title}")

    log.info(f"Zoom AI summaries: {new_count} new item(s) processed.")


# ── Slack Huddles ──────────────────────────────────────────────────────────────

def _download_slack_file(url: str) -> str | None:
    resp = requests.get(url, headers={'Authorization': f'Bearer {SLACK_TOKEN}'})
    if resp.status_code == 200:
        return resp.text
    log.warning(f"Could not download Slack file ({resp.status_code}): {url}")
    return None


def _extract_speakers_from_vtt(vtt: str) -> str:
    speakers = list(dict.fromkeys(re.findall(r'<v ([^>]+)>', vtt)))
    return ', '.join(speakers[:20])


# Cache of Slack user ID → display name
_user_cache: dict[str, str] = {}

def _resolve_user(slack: SlackClient, user_id: str) -> str:
    """Resolve a Slack user ID like U0AC70SJ8SX to a display name."""
    if user_id in _user_cache:
        return _user_cache[user_id]
    try:
        resp = slack.users_info(user=user_id)
        profile = resp['user']['profile']
        name = profile.get('display_name') or profile.get('real_name') or user_id
    except Exception:
        name = user_id
    _user_cache[user_id] = name
    return name


def _html_to_text(html: str, slack: SlackClient) -> str:
    """Convert Slack huddle HTML to clean readable plain text."""
    soup = BeautifulSoup(html, 'html.parser')

    # Remove the embedded file footer
    for p in soup.find_all('p', class_='embedded-file'):
        p.decompose()

    lines = []
    for el in soup.find_all(['h1', 'h2', 'p', 'li', 'hr']):
        tag = el.name

        # Extract text, resolving @user IDs and cleaning emoji markup
        parts = []
        for node in el.descendants:
            if node.name == 'img':
                alt = node.get('alt', '')
                if alt:
                    parts.append(f':{alt}:')
            elif node.name == 'a':
                text = node.get_text(strip=True)
                # Resolve Slack user IDs
                if re.match(r'^@?U[A-Z0-9]{8,}$', text.lstrip('@')):
                    uid = text.lstrip('@')
                    parts.append('@' + _resolve_user(slack, uid))
                elif text:
                    parts.append(text)
            elif node.string and node.parent.name not in ('a', 'img'):
                parts.append(node.string)

        text = ' '.join(p.strip() for p in parts if p.strip())
        # Clean up duplicate spaces and colons from emoji
        text = re.sub(r'\s+', ' ', text).strip()
        text = re.sub(r':(\w+):\s*:(\w+):', r':\1:', text)  # dedupe adjacent emoji

        if not text and tag != 'hr':
            continue

        if tag == 'h1':
            lines.append(f'\n# {text}')
        elif tag == 'h2':
            lines.append(f'\n## {text}')
        elif tag == 'li':
            # Indent nested lists
            depth = len(el.find_parents('ul')) - 1
            prefix = '  ' * depth + '- '
            lines.append(f'{prefix}{text}')
        elif tag == 'hr':
            lines.append('\n---')
        else:
            lines.append(text)

    return '\n'.join(lines).strip()


_channel_cache: dict[str, str] = {}

def _resolve_channel(slack: SlackClient, channel_id: str) -> str:
    """Resolve a Slack channel ID like C0ACR4CFZL6 to its name."""
    if channel_id in _channel_cache:
        return _channel_cache[channel_id]
    try:
        resp = slack.conversations_info(channel=channel_id)
        name = resp['channel'].get('name', channel_id)
    except Exception:
        name = channel_id
    _channel_cache[channel_id] = name
    return name


EMOJI_MAP = {
    'headphones': '🎧', 'handshake': '🤝', 'star': '⭐',
    'white_check_mark': '✅', 'memo': '📝', 'bulb': '💡',
    'speech_balloon': '💬', 'calendar': '📅', 'pencil': '✏️',
}


def _clean_html_for_drive(html: str, slack: SlackClient) -> str:
    """
    Clean Slack's proprietary HTML into standard HTML suitable for Google Docs.
    Handles each <control> element as a whole unit:
      - <control> containing <img data-is-slack> → unicode emoji only
      - <control> containing <a>@USERID</a>      → resolved display name
      - <control> containing <a>#CHANNELID</a>   → #channel-name
      - other <control>                           → unwrap
    """
    soup = BeautifulSoup(html, 'html.parser')

    # Process every <control> element exactly once, whole-unit replacement
    for ctrl in soup.find_all('control'):
        img = ctrl.find('img', attrs={'data-is-slack': True})
        a   = ctrl.find('a')

        if img:
            # Emoji control — replace entire control (inc. stray text) with emoji char
            alt        = img.get('alt', '')
            emoji_char = EMOJI_MAP.get(alt, '')   # drop unknown emoji silently
            ctrl.replace_with(emoji_char)

        elif a:
            raw = a.get_text(strip=True).lstrip('@#')
            if re.match(r'^U[A-Z0-9]{6,}$', raw):
                # Slack user ID
                name = _resolve_user(slack, raw)
                ctrl.replace_with(f'@{name}')
            elif re.match(r'^C[A-Z0-9]{6,}$', raw):
                # Slack channel ID
                name = _resolve_channel(slack, raw)
                ctrl.replace_with(f'#{name}')
            else:
                ctrl.replace_with(a.get_text(strip=True))
        else:
            ctrl.unwrap()

    # Remove the embedded file footer
    for p in soup.find_all('p', class_='embedded-file'):
        p.decompose()

    return str(soup)


def _clean_huddle_title(raw_title: str, slack: SlackClient, channel_name: str) -> str:
    """Turn ':headphones: Huddle notes: 3/12/26 in <#C0ACR4CFZL6>' into 'Huddle notes: 3/12/26 · #engineering'."""
    # Strip emoji markup
    title = re.sub(r':[a-z_]+:\s*', '', raw_title)
    # Strip HTML entities
    title = title.replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&')
    # Replace channel ID reference with channel name
    title = re.sub(r'<#[A-Z0-9]+>', f'#{channel_name}', title)
    title = re.sub(r'\bin\b\s*#', '· #', title)
    return title.strip()


def process_slack_huddles(slack: SlackClient, drive, db_id: str):
    """Find VTT huddle transcript files in joined channels and process them."""
    new_count = 0

    try:
        channels_resp = slack.conversations_list(
            types='public_channel,private_channel',
            exclude_archived=True,
            limit=200,
        )
        channels = channels_resp.get('channels', [])
    except SlackApiError as e:
        log.error(f"Could not list Slack channels: {e.response['error']}")
        return

    for channel in channels:
        if not channel.get('is_member'):
            continue

        channel_id   = channel['id']
        channel_name = channel.get('name', channel_id)

        try:
            files_resp = slack.files_list(channel=channel_id, count=100)
        except SlackApiError as e:
            log.warning(f"Could not list files in #{channel_name}: {e.response['error']}")
            continue

        # Only these file types can be huddle transcripts
        HUDDLE_FILETYPES = {'vtt', 'html', 'quip', 'post', 'doc', 'docx', 'text'}

        for f in files_resp.get('files', []):
            file_id   = f['id']
            file_name = (f.get('name') or '').lower()
            file_title = (f.get('title') or '').lower()
            mimetype  = (f.get('mimetype') or '').lower()
            filetype  = (f.get('filetype') or '').lower()
            subtype   = (f.get('subtype') or '').lower()

            # Skip anything that isn't a text-based file type
            if filetype and filetype not in HUDDLE_FILETYPES:
                continue
            if mimetype.startswith(('image/', 'video/', 'audio/')):
                continue

            # Must be an actual huddle transcript:
            #   - Slack marks huddle transcripts with subtype "huddle_transcript"
            #   - Or it's a VTT file (caption/transcript format)
            #   - Or title/name contains "huddle" (Slack auto-titles these)
            #   - Or has the headphones emoji (Slack huddle note marker)
            is_huddle = (
                subtype == 'huddle_transcript' or
                filetype == 'vtt' or
                file_name.endswith('.vtt') or
                'huddle' in file_title or
                'huddle' in file_name or
                '\U0001f3a7' in (f.get('title') or '')  # headphones emoji
            )
            if not is_huddle:
                continue

            # Skip tiny files (< 100 chars) — not real transcripts
            file_size = f.get('size', 0)
            if isinstance(file_size, str):
                file_size = int(file_size) if file_size.isdigit() else 0
            if 0 < file_size < 100:
                continue

            if is_processed('slack', file_id):
                continue

            url = f.get('url_private_download') or f.get('url_private')
            if not url:
                continue

            raw_content = _download_slack_file(url)
            if not raw_content:
                continue

            created_ts   = f.get('created', 0)
            dt           = datetime.fromtimestamp(created_ts, tz=timezone.utc)
            date_str     = dt.strftime('%Y-%m-%d')
            datetime_str = dt.isoformat()

            raw_title = f.get('title') or f"Huddle in #{channel_name}"
            title     = _clean_huddle_title(raw_title, slack, channel_name)

            # Parse HTML to extract attendees for Notion metadata
            plain_text = _html_to_text(raw_content, slack)
            attendees_list = re.findall(r'@([\w .]+?)(?=,|\band\b|$)', plain_text[:800])
            attendees = ', '.join(dict.fromkeys(a.strip() for a in attendees_list if a.strip()))

            # Clean HTML: resolve user IDs, fix emoji, remove Slack-specific tags
            content   = _clean_html_for_drive(raw_content, slack)
            safe_title = _safe_filename(title)
            filename   = f"{date_str}_SlackHuddle_{safe_title}"  # no extension — Google Doc

            try:
                drive_link = upload_to_drive(drive, filename, content, date_str)
                push_to_notion(
                    db_id, title, date_str, 'Slack Huddle',
                    attendees=attendees,
                    content=content,
                    drive_filename=drive_link,
                    datetime_str=datetime_str,
                )
                mark_processed('slack', file_id)
                new_count += 1
                log.info(f"Processed Slack huddle: {title} (#{channel_name})")
            except Exception as e:
                log.warning(f"Skipped Slack file '{title}' due to error: {e}")

    log.info(f"Slack huddles: {new_count} new item(s) processed.")


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    log.info("━" * 60)
    log.info("Meeting Notes Automation — run started")
    log.info("━" * 60)

    try:
        slack        = SlackClient(token=SLACK_TOKEN)
        gmail, drive = get_google_services()

        db_id = get_or_create_notion_database()
        if not db_id:
            log.error("Could not find or create Notion database. Exiting.")
            return

        log.info(f"Notion database ID: {db_id}")

        # Load AI summaries once; share between both Zoom processors
        log.info("── Fetching Zoom AI summaries from API ──")
        api_summaries = _get_zoom_summaries_from_api()
        log.info(f"  {len(api_summaries)} AI summary/summaries loaded.")

        log.info("── Zoom recording emails (Gmail) ──")
        processed_topics = process_zoom_emails(gmail, drive, db_id, api_summaries)

        log.info("── Zoom AI Companion summaries (no-recording meetings) ──")
        process_zoom_summaries(drive, db_id, api_summaries, skip_topics=processed_topics)

        log.info("── Slack huddle transcripts ──")
        process_slack_huddles(slack, drive, db_id)

        log.info("Run complete ✓")

    except Exception:
        log.exception("Fatal error during run")


if __name__ == '__main__':
    main()
