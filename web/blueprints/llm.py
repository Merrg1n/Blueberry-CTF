import hmac
import io
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import zstandard
from flask import Blueprint, Response, abort, current_app, g, redirect, render_template, request, url_for

from util import llm_audit
from util.wrapper import admin_required, login_required

bp = Blueprint("llm", __name__)
providers_path = Path(os.environ.get("LLM_PROVIDERS", "/providers.json"))
audit_dir = Path(os.environ.get("LLM_AUDIT_DIR", "/audit"))
signing_key = os.environ["LLM_SIGNING_KEY"].encode()

if len(signing_key) < 32:
    raise ValueError("LLM_SIGNING_KEY must be at least 32 bytes")


def load_providers():
    return json.loads(providers_path.read_text(encoding="utf-8"))


def parse_url(url):
    if re.search(r"[\s\x00-\x1f\x7f\\?#]", url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
            return None
        if parts.netloc.endswith(":") or parts.port == 0:
            return None
        return parts
    except ValueError:
        return None


def url_key(url):
    parts = parse_url(url.strip())
    if not parts or parts.scheme != "https":
        return None
    return parts.hostname, parts.port or 443, parts.path.removesuffix("/")


def provider_options(providers):
    matches = {}
    for name, provider in providers.items():
        for url in provider.get("urls", [provider["base"]]):
            key = url_key(url)
            if key:
                matches.setdefault(key, {})[name] = url.strip()
    return {key: next(iter(entries.items())) for key, entries in matches.items() if len(entries) == 1}


def address_path(name):
    identity = f"address:{g.user['id']}:{g.user.get('register_time')}:{name}"
    filename = hmac.digest(signing_key, identity.encode(), "sha256").hex()
    return Path(current_app.instance_path) / "llm" / filename


def save_address(name, source, first, last):
    path = address_path(name)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8")
    try:
        with temp:
            json.dump([source, first, last], temp)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def saved_addresses(providers, root, now, available):
    for name, provider in providers.items():
        try:
            source, first, last = json.loads(address_path(name).read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        url = None
        if available and first <= now < last:
            claim = f"{name}/{g.user['id']}.{first}.{last}"
            signature = hmac.digest(signing_key, claim.encode(), "sha256").hex()
            suffix = "" if "messages" in provider["routes"] else "/v1"
            url = f"{root}/llm/{claim}-{signature}{suffix}"
        yield dict(name=name, provider=provider, source=source, expires=datetime.fromtimestamp(last), url=url)


@bp.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@bp.errorhandler(403)
@bp.errorhandler(404)
def page_error(error):
    return render_template(f"pages/errors/{error.code}.html"), error.code


@bp.route("/user/llm", methods=["GET", "POST"])
@login_required
def access():
    now = int(time.time())
    start = current_app.config.get("START_TIME")
    end = current_app.config.get("END_TIME")
    first = int(start.timestamp()) if start else now
    last = int(end.timestamp()) if end else now + 12 * 3600
    available = first <= now < last
    root = current_app.config["LLM_PUBLIC_URL"]
    gateway = parse_url(root)
    if not gateway or gateway.path:
        abort(503)
    providers = load_providers()
    options = provider_options(providers)
    status = 200
    error = None
    if request.method == "POST":
        if not available or request.form.get("ack") != "yes":
            abort(403)
        status = 400
        address = url_key(request.form.get("api_url", ""))
        if not address:
            error = "请填写完整的 HTTPS Base URL，不要包含账号、参数或片段。"
        elif address not in options:
            error = "该地址未通过白名单校验，请核对域名、端口和路径，或联系主办方。"
        else:
            name, source = options[address]
            try:
                save_address(name, source, first, last)
            except OSError:
                current_app.logger.exception("Could not save LLM address")
                status, error = 503, "个人地址保存失败，请稍后重试或联系主办方。"
            else:
                return redirect(url_for("llm.access", _anchor=f"address-{name}"), code=303)
    try:
        addresses = list(saved_addresses(providers, root, now, available))
    except (OSError, ValueError):
        current_app.logger.exception("Could not load LLM addresses")
        addresses = []
        status, error = 503, "个人地址暂时无法读取，请稍后重试或联系主办方。"
    return render_template("llm/access.html", nav="llm", available=available, plain_http=gateway.scheme == "http",
                           addresses=addresses, providers=providers, options=options.values(), error=error), status


@bp.get("/admin/llm")
@admin_required
def records():
    uid = request.args.get("uid", type=int)
    provider = request.args.get("provider", "")
    page = page_number()
    grouped = request.args.get("view") != "requests"
    rows, more = llm_audit.list_records(uid, provider, page, grouped)
    return render_template("admin/llm.html", providers=load_providers(), rows=rows, uid=uid, provider=provider,
                           grouped=grouped, more=more, page=page, timestamp=timestamp)


def page_number():
    return min(max(request.args.get("page", 1, type=int), 1), 1000000)


def timestamp(stamp):
    return stamp.astimezone().strftime("%m-%d %H:%M:%S.%f")[:-3]


def pretty(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def conversation(body, endpoint):
    if not isinstance(body, dict):
        return
    for field in ("system", "instructions"):
        if body.get(field):
            yield field, pretty(body[field]), True, None
    messages = body.get("input" if endpoint == "responses" else "messages")
    if isinstance(messages, str):
        yield "user", messages, False, 0
    elif isinstance(messages, list):
        for index, msg in enumerate(messages):
            if not isinstance(msg, dict):
                yield "input", pretty(msg), False, index
                continue
            role = msg.get("role") or msg.get("type", "input")
            content = msg.get("content")
            tool = role in ("tool", "function", "function_call", "function_call_output", "system", "developer")
            if isinstance(content, list):
                tool = tool or any(isinstance(part, dict) and part.get("type") in ("tool_use", "tool_result")
                                   for part in content)
            yield role, pretty(content if set(msg) == {"role", "content"} else msg), tool or "tool_calls" in msg, index


def deltas(event):
    if not isinstance(event, dict):
        return
    choices = event.get("choices")
    for choice in choices if isinstance(choices, list) else []:
        if not isinstance(choice, dict) or not isinstance(choice.get("delta"), dict):
            continue
        delta = choice["delta"]
        for key in ("reasoning_content", "content", "tool_calls"):
            if delta.get(key):
                yield pretty(delta[key])
    delta = event.get("delta")
    if isinstance(delta, str):
        yield delta
    elif isinstance(delta, dict):
        for key in ("thinking", "text", "partial_json"):
            if delta.get(key):
                yield pretty(delta[key])


def preview(path):
    parts = []
    remaining = 16 << 20
    with path.open("rb") as source, zstandard.ZstdDecompressor().stream_reader(source) as stream:
        for line in io.TextIOWrapper(stream, encoding="utf-8"):
            remaining -= len(line)
            if remaining < 0:
                parts.append("\n预览已截断，完整响应见下载记录。")
                break
            item = json.loads(line)
            if "response" in item:
                parts.append(pretty(item["response"]))
            elif "data" in item:
                parts.extend(deltas(item["data"]))
    return "".join(parts)


def download(path, head):
    def frames():
        yield zstandard.ZstdCompressor(level=1).compress((json.dumps(head, ensure_ascii=False) + "\n").encode())
        with path.open("rb") as source:
            while chunk := source.read(65536):
                yield chunk

    return Response(frames(), mimetype="application/zstd",
                    headers={"Content-Disposition": f'attachment; filename="{path.name}"'})


@bp.get("/admin/llm/<int:uid>/<name>")
@admin_required
def detail(uid, name):
    if not re.fullmatch(r"[A-Z2-7]{26}", name):
        abort(404)
    page = page_number()
    branches = request.args.get("view") != "requests"
    with llm_audit.pool.connection() as conn:
        record = llm_audit.get_record(conn, uid, name)
        if not record:
            abort(404)
        forks = set()
        body = llm_audit.restore(conn, record, forks if "download" not in request.args else None)
        if "download" not in request.args:
            rows, more = llm_audit.related(conn, record, page, branches)
    path = audit_dir / str(uid) / f"{name}.jsonl.zst"
    available = record["duration_ms"] is not None and path.is_file()
    if "download" in request.args:
        if not available:
            abort(404)
        return download(path, {"endpoint": record["endpoint"], "request": body})
    reply = ""
    if available:
        try:
            reply = preview(path)
        except (OSError, zstandard.ZstdError, UnicodeError, ValueError):
            reply = "响应文件读取失败"
    return render_template("admin/llm_detail.html", record=record, rows=rows, page=page, more=more, branches=branches,
                           timestamp=timestamp, available=available, body=body, messages=conversation(body, record["endpoint"]),
                           reply=reply, pretty=pretty, forks=forks)
