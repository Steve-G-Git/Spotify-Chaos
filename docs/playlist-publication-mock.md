# Mock playlist publication

The owner ran the real 90-track offline selection on Windows for November 19,
2026. It validated the 20/26/35/9 split with zero Spotify requests.

Version 0.8.0 exercises the publication protocol with an injected transport.
The workflow validates the offline plan, reads the account ID, requests a
private playlist, adds all 90 track URIs in order, and saves it to the library.
Read-back checks verify the name, privacy, account ownership, snapshot
stability across the item reads, exact track order and count across two pages,
and library membership. A successful write response alone cannot produce
a verified result. Failed or uncertain writes stop that invocation without
replaying a request.

On Linux, 19 publication cases and the complete 505-test suite passed on both
Python 3.12.14 and 3.13.5. There is no publication CLI or network transport
wired to this workflow. Durable write-intent recording and reconciliation
across invocations remain pending before a live test. The live test requires
explicit approval.

Run the focused check with the project interpreter:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_playlist_publication.py
```
