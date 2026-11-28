"""Moodle web-services client: reads a course's contents and downloads its
files, so Alina's notes come straight from what the teacher uploaded.

Uses Moodle's REST protocol (/webservice/rest/server.php) with a
web-services token. Functions used:
  - core_course_get_contents (sections, activities, file URLs)
File downloads go through /webservice/pluginfile.php with the same token.

Moodle reports errors as HTTP 200 with {"exception": ..., "errorcode": ...};
those are raised as MoodleError.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from . import config


class MoodleError(Exception):
    pass


class MoodleClient:
    def __init__(self, base_url: str, token: str, http: Optional[httpx.Client] = None):
        if not base_url or not token:
            raise MoodleError("Moodle is not configured (MOODLE_URL and MOODLE_WS_TOKEN are needed).")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.http = http or httpx.Client(timeout=60, follow_redirects=True)

    @classmethod
    def from_config(cls, http: Optional[httpx.Client] = None) -> "MoodleClient":
        return cls(config.MOODLE_URL, config.MOODLE_WS_TOKEN, http)

    def call(self, function: str, **params: Any) -> Any:
        try:
            response = self.http.post(
                f"{self.base_url}/webservice/rest/server.php",
                data={"wstoken": self.token, "wsfunction": function, "moodlewsrestformat": "json", **params},
            )
        except httpx.HTTPError as exc:
            raise MoodleError(f"Could not reach Moodle: {exc}") from exc
        if response.status_code != 200:
            raise MoodleError(f"Moodle returned HTTP {response.status_code} for {function}.")
        try:
            data = response.json()
        except ValueError as exc:
            raise MoodleError(f"Moodle returned something that isn't JSON for {function}.") from exc
        if isinstance(data, dict) and data.get("exception"):
            raise MoodleError(f"Moodle error in {function}: {data.get('errorcode')}: {data.get('message')}")
        return data

    def course_contents(self, course_id: str) -> List[Dict[str, Any]]:
        """Sections of a course, each with its activities ("modules") and
        their files."""
        return self.call("core_course_get_contents", courseid=str(course_id))

    def download(self, file_url: str) -> bytes:
        """Download a course file. Only URLs on the Moodle site itself are
        fetched, so content from Moodle can't point the server elsewhere."""
        parsed, base = urlparse(file_url), urlparse(self.base_url)
        if (parsed.scheme, parsed.netloc) != (base.scheme, base.netloc):
            raise MoodleError(f"Refusing to download a file from outside Moodle: {parsed.netloc}")
        # Web-service downloads must go through webservice/pluginfile.php.
        if "/webservice/pluginfile.php" not in file_url and "/pluginfile.php" in file_url:
            file_url = file_url.replace("/pluginfile.php", "/webservice/pluginfile.php", 1)

        max_bytes = config.MOODLE_MAX_FILE_MB * 1024 * 1024
        try:
            with self.http.stream("GET", file_url, params={"token": self.token}) as response:
                if response.status_code != 200:
                    raise MoodleError(f"Moodle returned HTTP {response.status_code} for a file download.")
                chunks, size = [], 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise MoodleError(f"File is larger than {config.MOODLE_MAX_FILE_MB} MB.")
                    chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise MoodleError(f"Could not download a file from Moodle: {exc}") from exc
        data = b"".join(chunks)
        # Moodle answers a bad token on a file URL with a JSON error, not a 4xx.
        if data[:1] == b"{" and b'"errorcode"' in data[:400]:
            raise MoodleError("Moodle refused the file download (check the web-services token's permissions).")
        return data
