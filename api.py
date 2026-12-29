"""Minimal OpenMail REST client. Sync httpx; the adapter runs it off the event loop."""

from __future__ import annotations

import mimetypes
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote

import httpx

TIMEOUT = httpx.Timeout(30.0, connect=10.0)


def _plugin_version() -> str:
    """Version from plugin.yaml, so the User-Agent can't drift from the release."""
    try:
        for line in (Path(__file__).parent / "plugin.yaml").read_text().splitlines():
            if line.startswith("version:"):
                return line.split(":", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return "unknown"


USER_AGENT = f"openmail-hermes/{_plugin_version()}"

# Lets the API attribute usage to this plugin (`api_keys.lastClient`,
# `inboxes.createdVia`). Keep in sync with `lib/api-client.ts` in the API.
CLIENT_HEADERS = {"X-OpenMail-Client": "hermes", "User-Agent": USER_AGENT}


class OpenMailApiError(Exception):
    def __init__(self, message: str, status: int, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


class AttachmentTooLargeError(Exception):
    def __init__(self, filename: str, size: int, max_bytes: int):
        super().__init__(f"attachment {filename} ({size} bytes) exceeds the {max_bytes} byte cap")
        self.filename, self.size, self.max_bytes = filename, size, max_bytes


def _attachment_path(message_id: str, selector: Optional[str]) -> str:
    if not message_id or not selector:
        raise ValueError("Pass message_id and attachment_id from openmail_read_thread or openmail_list_messages")
    return f"/v1/attachments/{quote(message_id, safe='')}/{quote(selector, safe='')}"


def _pick_list(data: Any, *keys: str) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in keys:
            value = data.get(key)
            if isinstance(value, list):
                return value
    return []


class OpenMailApi:
    def __init__(self, base_url: str, api_key: str, *, client: Optional[httpx.Client] = None):
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._client = client or httpx.Client(timeout=TIMEOUT)

    # ---- transport -------------------------------------------------------------------------
    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {"Authorization": f"Bearer {self._api_key}", **CLIENT_HEADERS}
        headers.update(extra or {})
        return headers

    def request(self, method: str, path: str, *, json: Any = None, params: Optional[Dict[str, Any]] = None,
                headers: Optional[Dict[str, str]] = None, data: Any = None, files: Any = None) -> Any:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        response = self._client.request(
            method, f"{self.base_url}{path}", json=json, params=clean_params or None,
            headers=self._headers(headers), data=data, files=files,
        )
        try:
            parsed: Any = response.json() if response.content else None
        except ValueError:
            parsed = response.text
        if response.is_error:
            detail = parsed.get("message") if isinstance(parsed, dict) and parsed.get("message") else str(parsed)[:200]
            raise OpenMailApiError(f"OpenMail API {response.status_code}: {detail}", response.status_code, parsed)
        return parsed

    # ---- inboxes / pods ---------------------------------------------------------------------
    def list_inboxes(self) -> List[Dict[str, Any]]:
        return _pick_list(self.request("GET", "/v1/inboxes", params={"limit": 50}), "data", "inboxes")

    def get_inbox(self, inbox_id: str) -> Dict[str, Any]:
        data = self.request("GET", f"/v1/inboxes/{inbox_id}")
        return data.get("inbox", data) if isinstance(data, dict) else data

    def create_inbox(self, *, display_name: Optional[str] = None, mailbox_name: Optional[str] = None,
                     pod_id: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if display_name:
            body["displayName"] = display_name
        if mailbox_name:
            body["mailboxName"] = mailbox_name
        if pod_id:
            body["podId"] = pod_id
        return self.request("POST", "/v1/inboxes", json=body)

    def create_inbox_key(self, inbox_id: str, name: str) -> Dict[str, Any]:
        return self.request("POST", f"/v1/inboxes/{inbox_id}/api-keys", json={"name": name})

    def create_pod_key(self, pod_id: str, name: str) -> Dict[str, Any]:
        return self.request("POST", f"/v1/pods/{pod_id}/api-keys", json={"name": name})

    def list_pods(self) -> List[Dict[str, Any]]:
        return _pick_list(self.request("GET", "/v1/pods", params={"limit": 100}), "data", "pods")

    def get_pod(self, pod_id: str) -> Dict[str, Any]:
        return self.request("GET", f"/v1/pods/{pod_id}")

    def me(self) -> Dict[str, Any]:
        """Who the key is: ``apiKeyScope`` is ``"account"`` or ``{"podId", "inboxId"}``."""
        return self.request("GET", "/v1/me")

    # ---- mail -------------------------------------------------------------------------------
    def list_folders(self, inbox_id: str) -> Any:
        return self.request("GET", f"/v1/inboxes/{quote(inbox_id, safe='')}/folders")

    def list_folder_messages(self, inbox_id: str, folder_id: int, *, limit: int, offset: int) -> Any:
        return self.request("GET", f"/v1/inboxes/{quote(inbox_id, safe='')}/folders/{folder_id}/messages",
                            params={"limit": limit, "offset": offset})

    def list_threads(self, inbox_id: str, *, limit: Optional[int] = None, offset: Optional[int] = None,
                     is_read: Optional[bool] = None) -> Any:
        params: Dict[str, Any] = {"limit": limit, "offset": offset}
        if is_read is not None:
            params["is_read"] = "true" if is_read else "false"
        return self.request("GET", f"/v1/inboxes/{inbox_id}/threads", params=params)

    # Drafts use the stored version for sending; never rebuild them as new mail.
    def create_draft(self, body: Dict[str, Any], inbox_id: str, *, attachments: Optional[Sequence[str]] = None,
                     inline_images: Optional[Sequence[Tuple[str, str]]] = None) -> Any:
        """Inline image tuples contain the content ID referenced in the HTML and the local file path."""
        fields = {**body, "inboxId": inbox_id}
        uploads = [("attachments", Path(path).name, path) for path in attachments or []]
        uploads.extend(("inlineImages", cid, path) for cid, path in inline_images or [])
        if not uploads:
            return self.request("POST", "/v1/drafts", json=fields)
        with ExitStack() as stack:
            files = []
            for field, filename, path in uploads:
                content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
                stream = stack.enter_context(Path(path).open("rb"))
                files.append((field, (filename, stream, content_type)))
            return self.request("POST", "/v1/drafts", data=fields, files=files)

    def list_drafts(self, inbox_id: Optional[str] = None, *, pod_id: Optional[str] = None,
                    source_thread_id: Optional[str] = None, limit: int = 20, offset: int = 0,
                    query: Optional[str] = None) -> Any:
        return self.request("GET", "/v1/drafts", params={"inboxId": inbox_id, "podId": pod_id,
                            "sourceThreadId": source_thread_id, "limit": limit, "offset": offset, "q": query})

    def get_draft(self, draft_id: str) -> Any:
        return self.request("GET", f"/v1/drafts/{quote(draft_id, safe='')}")

    def edit_draft(self, draft_id: str, updated_at: str, body: Dict[str, Any]) -> Any:
        return self.request("PATCH", f"/v1/drafts/{quote(draft_id, safe='')}",
                            json={**body, "updatedAt": updated_at})

    def delete_draft(self, draft_id: str, updated_at: str, inbox_id: Optional[str] = None) -> Any:
        return self.request("DELETE", f"/v1/drafts/{quote(draft_id, safe='')}",
                            json={"updatedAt": updated_at, **({"inboxId": inbox_id} if inbox_id else {})})

    def send_draft(self, draft_id: str, updated_at: str, inbox_id: Optional[str] = None,
                   send_at: Optional[str] = None) -> Any:
        body = {"updatedAt": updated_at}
        if inbox_id:
            body["inboxId"] = inbox_id
        if send_at is not None:
            body["sendAt"] = send_at
        return self.request("POST", f"/v1/drafts/{quote(draft_id, safe='')}/send", json=body)

    def list_messages(self, inbox_id: str, *, direction: Optional[str] = None, limit: Optional[int] = None,
                      offset: Optional[int] = None, query: Optional[str] = None) -> Any:
        return self.request("GET", f"/v1/inboxes/{inbox_id}/messages",
                            params={"direction": direction, "limit": limit, "offset": offset, "q": query})

    def thread_page(self, thread_id: str, *, limit: Optional[int] = None,
                    before: Optional[str] = None) -> Dict[str, Any]:
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 100):
            raise ValueError("limit must be an integer from 1 to 100")
        if before is not None and (not isinstance(before, str) or not before.strip()):
            raise ValueError("before must be a message ID")
        page = self.request("GET", f"/v1/threads/{quote(thread_id, safe='')}/messages",
                            params={"limit": limit, "before": before})
        messages = _pick_list(page, "data", "messages")
        meta = page if isinstance(page, dict) else {}
        more = bool(meta.get("hasMore"))
        cursor = messages[0].get("id") if more and messages else None
        if more and not cursor:
            raise ValueError("Missing cursor for older thread messages")
        return {"messages": messages, "total": meta.get("total", len(messages)),
                "has_more": more, "next_before": cursor}

    def iter_thread_messages(self, thread_id: str) -> Iterable[Dict[str, Any]]:
        """Search newest first, fetching older pages only when needed."""
        before = None
        seen = set()
        while True:
            page = self.thread_page(thread_id, before=before)
            yield from reversed(page["messages"])
            before = page["next_before"]
            if not before:
                return
            if before in seen:
                raise ValueError("Repeated cursor while reading older thread messages")
            seen.add(before)

    def mark_thread(self, thread_id: str, *, is_read: bool) -> Any:
        return self.request("PATCH", f"/v1/threads/{thread_id}", json={"is_read": is_read})

    def find_message(self, thread_id: str, message_id: str) -> Optional[Dict[str, Any]]:
        """The API's copy of one message, or None when the (thread, message) pair isn't visible to this key."""
        try:
            for message in self.iter_thread_messages(thread_id):
                if message.get("id") == message_id:
                    return message
            return None
        except OpenMailApiError as exc:
            if exc.status in (403, 404):
                return None
            raise

    def attachment_text(self, message_id: str, filename: Optional[str] = None, *, attachment_id: Optional[str] = None) -> Any:
        return self.request("GET", f"{_attachment_path(message_id, attachment_id or filename)}/text")

    def download_attachment(self, message_id: str, filename: str, max_bytes: int, *,
                            attachment_id: Optional[str] = None) -> Tuple[bytes, Optional[str]]:
        url = self.base_url + _attachment_path(message_id, attachment_id or filename)
        with self._client.stream("GET", url, headers=self._headers()) as response:
            if response.is_error:
                response.read()
                raise OpenMailApiError(f"OpenMail API {response.status_code}: attachment download failed",
                                       response.status_code, response.text)
            declared = int(response.headers.get("content-length") or 0)
            if declared > max_bytes:
                raise AttachmentTooLargeError(filename, declared, max_bytes)
            chunks: List[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise AttachmentTooLargeError(filename, total, max_bytes)
                chunks.append(chunk)
            content_type = (response.headers.get("content-type") or "").split(";")[0].strip() or None
            return b"".join(chunks), content_type

    def send(self, *, inbox_id: str, to: str | List[str], body: str, subject: Optional[str] = None,
             thread_id: Optional[str] = None, cc: Optional[Sequence[str]] = None,
             bcc: Optional[Sequence[str]] = None,
             reply_to: Optional[str] = None, include_quote: Optional[bool] = None,
             attachments: Optional[Iterable[str]] = None, send_at: Optional[str] = None,
             idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        """New thread (subject required) or in-thread reply (thread_id; the API derives "Re: ...")."""
        headers = {"Idempotency-Key": idempotency_key or str(uuid.uuid4())}
        path = f"/v1/inboxes/{inbox_id}/send"
        paths = [Path(p) for p in (attachments or [])]
        if paths:
            # httpx only builds multipart from a dict here; a list of tuples is treated as a raw byte iterable and
            # the send fails in h11. List values become repeated fields.
            form: Dict[str, Any] = {"to": to, "body": body}
            if send_at is not None:
                form["sendAt"] = send_at
            if subject:
                form["subject"] = subject
            if thread_id:
                form["threadId"] = thread_id
            if include_quote is False:
                form["includeQuote"] = "false"
            if reply_to:
                form["replyTo"] = reply_to
            if cc:
                form["cc"] = list(cc)
            if bcc:
                form["bcc"] = list(bcc)
            files = []
            for p in paths:
                content_type = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
                files.append(("attachments", (p.name, p.read_bytes(), content_type)))
            return self.request("POST", path, data=form, files=files, headers=headers)
        payload: Dict[str, Any] = {"to": to, "body": body}
        if send_at is not None:
            payload["sendAt"] = send_at
        if subject:
            payload["subject"] = subject
        if thread_id:
            payload["threadId"] = thread_id
        if cc:
            payload["cc"] = list(cc)
        if bcc:
            payload["bcc"] = list(bcc)
        if reply_to:
            payload["replyTo"] = reply_to
        if include_quote is False:
            payload["includeQuote"] = False
        return self.request("POST", path, json=payload, headers=headers)

    def close(self) -> None:
        self._client.close()
