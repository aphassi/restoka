"""Read a bounded, immutable snapshot of Beauty Studio files from GitHub."""

import base64
import hashlib
import json
import re
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile

ROOT = "/repos/aphassi/restoka_draft"
DATA = "/contents/data/beauty_studio"
FILES = frozenset({"salon.xlsx", "inventory.xlsx", "consumption_rules.xlsx", "suppliers.xlsx",
                   "appointments.json", "purchase_policy.json"})
MAX_FILE = 2 * 1024 * 1024
MAX_SNAPSHOT = 8 * MAX_FILE


class SourceError(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GitHubSource:
    def __init__(self, token=None):
        self.headers = {"Accept": "application/vnd.github+json", "User-Agent": "restoka-scheduler"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.opener = build_opener(NoRedirect())
        self.listing = {}
        self.offers_tree = None

    def _json(self, path):
        headers = self.headers.copy()
        saved = self.listing.get(path)
        if saved and saved[0]:
            headers["If-None-Match"] = saved[0]
        request = Request("https://api.github.com" + ROOT + path, headers=headers)
        try:
            with self.opener.open(request, timeout=5) as response:
                payload = response.read(3 * MAX_FILE + 1)
                etag = response.headers.get("ETag")
        except HTTPError as exc:
            if exc.code == 304 and saved:
                exc.close()
                return saved[1]
            raise
        if len(payload) > 3 * MAX_FILE:
            raise SourceError("GitHub response exceeds the configured bound")
        data = json.loads(payload)
        if path.startswith(DATA):
            self.listing[path] = etag, data
        return data

    @staticmethod
    def _sha(item):
        value = item["sha"]
        if not re.fullmatch(r"[a-f0-9]{40}", value):
            raise SourceError("Invalid Git object identifier")
        return value

    def manifest(self, ref="main"):
        listing = self._json(f"{DATA}?ref={quote(ref, safe='')}")
        blobs = {item["name"]: self._sha(item) for item in listing
                 if item["type"] == "file" and item["name"] in FILES}
        if blobs.keys() != FILES:
            raise SourceError("Snapshot requires all Beauty Studio source files")
        directory = next((self._sha(item) for item in listing
                          if item["type"] == "dir" and item["name"] == "supplier_offers"), None)
        if directory is None:
            raise SourceError("Supplier offers directory is missing")
        if self.offers_tree is None or self.offers_tree[0] != directory:
            self.offers_tree = directory, self._json(f"/git/trees/{directory}")
        tree = self.offers_tree[1]
        if tree["truncated"]:
            raise SourceError("Supplier offers listing is incomplete")
        for item in tree["tree"]:
            if (item["type"] == "blob" and item["mode"] in ("100644", "100755")
                    and re.fullmatch(r"[a-zA-Z0-9_-]+\.xlsx", item["path"])):
                blobs["supplier_offers/" + item["path"]] = self._sha(item)
        if len(blobs) > 40:
            raise SourceError("Too many snapshot files")
        return blobs

    def load(self, manifest):
        from database.import_salon import normalize

        total = 0
        with tempfile.TemporaryDirectory(prefix="restoka-salon-") as directory:
            root = Path(directory)
            (root / "supplier_offers").mkdir()
            for name, sha in manifest.items():
                blob = self._json(f"/git/blobs/{sha}")
                if blob["encoding"] != "base64" or blob["size"] > MAX_FILE:
                    raise SourceError("Unsupported GitHub blob")
                raw = base64.b64decode("".join(blob["content"].split()), validate=True)
                if (len(raw) != blob["size"]
                        or hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() != sha):
                    raise SourceError("Blob does not match the listed version")
                total += len(raw)
                path = root / name
                path.write_bytes(raw)
                if path.suffix == ".xlsx":
                    try:
                        with ZipFile(path) as book:
                            total += sum(item.file_size for item in book.infolist())
                    except BadZipFile as exc:
                        raise SourceError("Invalid Excel package") from exc
                if total > MAX_SNAPSHOT:
                    raise SourceError("Snapshot exceeds the configured bound")
            return normalize(root)
