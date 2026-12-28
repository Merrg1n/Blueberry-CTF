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
from flask import Blueprint, abort, current_app, g, redirect, render_template, request, send_file, url_for

from util.wrapper import admin_required, login_required

bp = Blueprint("llm", __name__)
providers_path = Path(os.environ.get("LLM_PROVIDERS", "/providers.json"))
audit_dir = Path(os.environ.get("LLM_AUDIT_DIR", "/audit"))
signing_key = os.environ["LLM_SIGNING_KEY"].encode()
record_name = re.compile(r"(\d{13})_([a-z0-9-]+)_\d+\.(\d{3})\.([a-z_]+)\.jsonl\.zst")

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
    page = max(request.args.get("page", 1, type=int), 1)
    rows = []
    for folder in audit_dir.iterdir():
        if not folder.name.isdecimal() or not folder.is_dir() or (uid is not None and int(folder.name) != uid):
            continue
        for name in os.listdir(folder):
            match = record_name.fullmatch(name)
            if not match or (provider and provider != match[2]):
                continue
            rows.append((name, folder.name, match[2], match[3], match[4]))
    rows.sort(reverse=True)
    visible = rows[(page - 1) * 50:page * 50]
    return render_template("admin/llm.html", providers=load_providers(), rows=visible, uid=uid, provider=provider,
                           total=len(rows), page=page, timestamp=timestamp)


def timestamp(name):
    return datetime.fromtimestamp(int(name[:13]) / 1000).strftime("%m-%d %H:%M:%S.%f")[:-3]


def pretty(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def conversation(body):
    if not isinstance(body, dict):
        return
    for field in ("system", "instructions"):
        if body.get(field):
            yield "system", pretty(body[field])
    messages = body.get("messages", body.get("input", []))
    if isinstance(messages, str):
        yield "user", messages
    elif isinstance(messages, list):
        for msg in messages:
            if isinstance(msg, dict):
                role = msg.get("role") or msg.get("type", "input")
                yield role, pretty(msg["content"] if set(msg) == {"role", "content"} else msg)
            else:
                yield "input", pretty(msg)


def deltas(event):
    if not isinstance(event, dict):
        return
    for choice in event.get("choices") or []:
        delta = choice.get("delta") or {}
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


@bp.get("/admin/llm/<int:uid>/<name>")
@admin_required
def detail(uid, name):
    match = record_name.fullmatch(name)
    if not match:
        abort(404)
    path = audit_dir / str(uid) / name
    if not path.is_file():
        abort(404)
    if "download" in request.args:
        return send_file(path, as_attachment=True, mimetype="application/zstd")
    with path.open("rb") as source, zstandard.ZstdDecompressor().stream_reader(source) as stream:
        lines = io.TextIOWrapper(stream, encoding="utf-8")
        head = json.loads(next(lines))
        messages = list(conversation(head["request"]))
        reply = []
        duration = None
        for line in lines:
            item = json.loads(line)
            if "response" in item:
                reply.append(pretty(item["response"]))
            elif "data" in item:
                reply.extend(deltas(item["data"]))
            elif "duration_ms" in item:
                duration = item["duration_ms"]
    return render_template("admin/llm_detail.html", uid=uid, name=name, stamp=timestamp(name), provider=match[2],
                           status=match[3], state=match[4], head=head, messages=messages,
                           reply="".join(reply), duration=duration, pretty=pretty)
