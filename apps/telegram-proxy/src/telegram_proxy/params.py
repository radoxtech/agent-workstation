"""The request parameters the proxy checks, from the query string and the body.

The Bot API takes parameters in the query string, as JSON, form-urlencoded or
multipart/form-data. The proxy reads only the few it checks (chats, the poll
timeout) and passes the request on unchanged. Anything it cannot read for sure
is refused (BadParams), never guessed: a checked parameter given twice (in the
query and the body, or twice in one of them) could be read differently by
Telegram than by the proxy.
"""
from __future__ import annotations

import json
import re
from typing import Dict, List, Optional
from urllib.parse import parse_qsl

# Parameters naming a chat the request writes to or reads from.
CHAT_KEYS = ("chat_id", "from_chat_id")
CHECKED = CHAT_KEYS + ("reply_parameters", "inline_message_id", "timeout")


_MULTIPART = re.compile(r'multipart/form-data;\s*boundary=("?)([A-Za-z0-9\'()+_,./:=?-]{1,70})\1\s*', re.I)
_PART_NAME = re.compile(r'form-data;\s*name=(?:"([^"\\\r\n]+)"|([A-Za-z0-9_-]+))'
                        r'(?P<file>;\s*filename=(?:"(?:[^"\\]|\\.)*"|[^\s";]+)(?:;\s*filename\*=[^\s";]+)?)?\s*', re.I)


class BadParams(ValueError):
    pass


def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise BadParams(f"parameter {k!r} given more than once")
        out[k] = v
    return out


def _from_pairs(pairs, found: Dict[str, List[object]]) -> None:
    for k, v in pairs:
        if k in CHECKED:
            found.setdefault(k, []).append(v)


def _form(raw: bytes) -> List[tuple]:
    try:
        return parse_qsl(raw.decode("utf-8"), keep_blank_values=True, strict_parsing=False, errors="strict")
    except UnicodeDecodeError as exc:
        raise BadParams("parameters are not UTF-8") from exc


def _multipart(content_type: str, body: bytes) -> List[tuple]:
    """The text fields of a multipart body.

    WHY not Python's email parser: it accepts what servers read in different ways (two names in one part,
    two Content-Disposition headers, folded lines, text around the parts). Only the plain form that HTTP
    clients send is accepted here.
    """
    head = _MULTIPART.fullmatch(content_type.strip())
    if not head:
        raise BadParams("multipart body could not be read")
    mark = b"--" + head.group(2).encode()
    sections = (b"\r\n" + body).split(b"\r\n" + mark)
    if len(sections) < 3 or sections[0] or sections[-1] not in (b"--", b"--\r\n"):
        raise BadParams("multipart body could not be read")
    pairs = []
    for section in sections[1:-1]:
        headers, blank, payload = section.partition(b"\r\n\r\n")
        if not blank or not headers.startswith(b"\r\n"):
            raise BadParams("multipart body could not be read")
        seen: Dict[str, str] = {}
        for line in headers[2:].split(b"\r\n"):
            key, colon, value = line.partition(b":")
            name = key.decode("latin-1").lower()
            if not colon or not re.fullmatch(r"[a-z0-9-]+", name) or name in seen or b"\n" in value or b"\r" in value:
                raise BadParams("multipart part with unclear headers")
            try:
                seen[name] = value.decode("utf-8").strip()
            except UnicodeDecodeError as exc:
                raise BadParams("multipart headers are not UTF-8") from exc
        if seen.get("content-transfer-encoding", "binary").lower() not in ("binary", "8bit", "7bit"):
            raise BadParams("multipart part with a transfer encoding")
        field = _PART_NAME.fullmatch(seen.get("content-disposition", ""))
        if not field:
            raise BadParams("multipart part without one plain name")
        name = field.group(1) or field.group(2)
        if field.group("file"):
            if name in CHECKED:
                raise BadParams(f"parameter {name!r} sent as a file")
            continue
        try:
            pairs.append((name, payload.decode("utf-8")))
        except UnicodeDecodeError as exc:
            raise BadParams(f"parameter {name!r} is not UTF-8") from exc
    return pairs


def read(query: bytes, content_type: str, body: bytes) -> Dict[str, object]:
    """Checked parameters -> value (each at most once across query and body)."""
    found: Dict[str, List[object]] = {}
    if query:
        _from_pairs(_form(query), found)
    ctype = content_type.split(";")[0].strip().lower()
    if body:
        if ctype == "application/json":
            try:
                data = json.loads(body, object_pairs_hook=_no_duplicates)
            except BadParams:
                raise
            except ValueError as exc:
                raise BadParams("body is not valid JSON") from exc
            if not isinstance(data, dict):
                raise BadParams("JSON body must be an object")
            _from_pairs(data.items(), found)
        elif ctype == "application/x-www-form-urlencoded":
            _from_pairs(_form(body), found)
        elif ctype == "multipart/form-data":
            _from_pairs(_multipart(content_type, body), found)
        else:
            raise BadParams("unsupported content type (JSON, form-urlencoded or multipart only)")
    out: Dict[str, object] = {}
    for k, values in found.items():
        if len(values) > 1:
            raise BadParams(f"parameter {k!r} given more than once")
        out[k] = values[0]
    return out


def chat_ids(params: Dict[str, object]) -> List[str]:
    """Every chat the request names, as strings ('-100123', '@name')."""
    chats = []
    for key in CHAT_KEYS:
        if key in params:
            chats.append(_chat(key, params[key]))
    reply = params.get("reply_parameters")
    if reply is not None:
        if isinstance(reply, str):
            try:
                reply = json.loads(reply, object_pairs_hook=_no_duplicates)
            except BadParams:
                raise
            except ValueError as exc:
                raise BadParams("reply_parameters is not valid JSON") from exc
        if not isinstance(reply, dict):
            raise BadParams("reply_parameters must be an object")
        if "chat_id" in reply:
            chats.append(_chat("reply_parameters.chat_id", reply["chat_id"]))
    return chats


def _chat(key: str, value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise BadParams(f"{key} must be a number or a string")
    return str(value)


def poll_timeout(params: Dict[str, object]) -> Optional[int]:
    if "timeout" not in params:
        return None
    value = params["timeout"]
    if isinstance(value, bool):
        raise BadParams("timeout must be a whole number of seconds")
    try:
        return int(str(value).strip()) if not isinstance(value, int) else value
    except ValueError as exc:
        raise BadParams("timeout must be a whole number of seconds") from exc
