#!/usr/bin/env python3
"""Quick diagnostic — prints raw Zoom API responses so we can see what's there."""
import os, json, requests
from datetime import datetime, timedelta
from dotenv import load_dotenv
from pathlib import Path

load_dotenv(Path(__file__).parent / '.env')

ACCOUNT_ID    = os.getenv('ZOOM_ACCOUNT_ID')
CLIENT_ID     = os.getenv('ZOOM_CLIENT_ID')
CLIENT_SECRET = os.getenv('ZOOM_CLIENT_SECRET')

# Get token
url  = f'https://zoom.us/oauth/token?grant_type=account_credentials&account_id={ACCOUNT_ID}'
resp = requests.post(url, auth=(CLIENT_ID, CLIENT_SECRET))
resp.raise_for_status()
token = resp.json()['access_token']
headers = {'Authorization': f'Bearer {token}'}
print("Got Zoom token OK\n")

end   = datetime.now().strftime('%Y-%m-%d')
start = (datetime.now() - timedelta(days=90)).strftime('%Y-%m-%d')
print(f"Date range: {start} → {end}\n")

# 1. meeting_summaries
print("=" * 60)
print("1. GET /v2/meetings/meeting_summaries")
r = requests.get(
    'https://api.zoom.us/v2/meetings/meeting_summaries',
    headers=headers,
    params={'from': start, 'to': end, 'page_size': 300},
)
print(f"Status: {r.status_code}")
if r.ok:
    data = r.json()
    print("Full response:", json.dumps(data, indent=2)[:3000])
else:
    print(f"Error: {r.text[:500]}")

# 2. Account recordings
print("\n" + "=" * 60)
print(f"2. GET /v2/accounts/{ACCOUNT_ID}/recordings")
r2 = requests.get(
    f'https://api.zoom.us/v2/accounts/{ACCOUNT_ID}/recordings',
    headers=headers,
    params={'from': start, 'to': end, 'page_size': 30},
)
print(f"Status: {r2.status_code}")
if r2.ok:
    data2 = r2.json()
    meetings = data2.get('meetings', [])
    print(f"total_records: {data2.get('total_records')}  meetings in page: {len(meetings)}")
    for m in meetings[:5]:
        print(f"  - {m.get('topic')} | {m.get('start_time')}")
        file_types = [f.get('recording_type') for f in m.get('recording_files', [])]
        print(f"    recording_types: {file_types}")
else:
    print(f"Error: {r2.text[:500]}")

# 3. User recordings
print("\n" + "=" * 60)
print("3. GET /v2/users/me/recordings")
r3 = requests.get(
    'https://api.zoom.us/v2/users/me/recordings',
    headers=headers,
    params={'from': start, 'to': end, 'page_size': 30},
)
print(f"Status: {r3.status_code}")
if r3.ok:
    data3 = r3.json()
    meetings3 = data3.get('meetings', [])
    print(f"total_records: {data3.get('total_records')}  meetings in page: {len(meetings3)}")
    for m in meetings3[:5]:
        print(f"  - {m.get('topic')} | {m.get('start_time')}")
        file_types = [f.get('recording_type') for f in m.get('recording_files', [])]
        print(f"    recording_types: {file_types}")
else:
    print(f"Error: {r3.text[:500]}")
