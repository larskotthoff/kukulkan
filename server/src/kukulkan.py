"""Flask web app providing API to notmuch. Based on API from netviel (https://github.com/DavidMStraub/netviel)."""

import datetime
import io
import logging
import os
import subprocess
import threading
import queue

import json
import re
import hashlib
import base64

from tempfile import mkstemp, NamedTemporaryFile

from typing import Any, Dict, List, Optional, Tuple, Generator

import email
import email.header
import email.headerregistry
import email.policy

from urllib.parse import unquote

import notmuch2
from flask import Flask, Response, abort, current_app, g, render_template, request, send_file, send_from_directory
from flask_compress import Compress
from markupsafe import escape
from werkzeug.utils import safe_join

import icalendar
from dateutil.rrule import rrulestr
from recurrent.event_parser import RecurringEvent

from asn1crypto import core, pem, cms
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, ec
from cryptography.hazmat.primitives.serialization import load_pem_private_key, pkcs7, Encoding
from cryptography.hazmat.backends import default_backend
from cryptography.x509.verification import PolicyBuilder, Store

from bs4 import BeautifulSoup

import lxml
from lxml_html_clean import Cleaner

from PIL import Image

from gnupg import GPG

cleaner = Cleaner(javascript=True,
                  scripts=True,
                  page_structure=True,
                  processing_instructions=True,
                  style=True,
                  links=True,
                  meta=True,
                  embedded=True,
                  frames=True,
                  forms=True,
                  remove_unknown_tags=True,
                  safe_attrs_only=False,
                  add_nofollow=True)


ID_LIST_SEPARATOR = "\u00a0"

send_queue: queue.Queue = queue.Queue()

class SendPolicy(email.policy.EmailPolicy):
    def fold(self, name: str, value: str) -> str:
        # Header preserves whitespace between encoded words in long subjects.
        if name.lower() == "subject" and not value.isascii():
            encoded = email.header.Header(value, "utf-8", header_name=name,
                                          maxlinelen=self.max_line_length).encode(linesep=self.linesep)
            return f"{name}: {encoded}{self.linesep}"
        return super().fold(name, value)


policy = email.policy.default.clone(utf8=True, max_line_length=None)
send_policy = SendPolicy(utf8=False, max_line_length=76)

SAFELINKS_REGEX = r'https?://[a-z0-9]+\.safelinks\.protection\.outlook\.com/[^?]*\?url=([^&\s"]+)&[^"\s>)]+'


# claude helped with this
def feed_input(
    process: subprocess.Popen,
    buffer: io.BytesIO,
    bytes_written: queue.Queue,
) -> None:
    """Feeds input from a buffer to a process, monitoring how much is written."""
    processed = 0
    while True:
        chunk = buffer.read(1024)
        if not chunk:
            break
        processed += len(chunk)
        process.stdin.write(chunk)  # type: ignore[union-attr]
        process.stdin.flush()  # type: ignore[union-attr]
        bytes_written.put(processed)


# claude helped with this as well
def email_addresses_header(emails: str) -> str:
    """Encodes email names and addresses from list of addresses separated by newline."""
    tmp = []
    if len(emails) > 0:
        for mail in [x.strip() for x in emails.split('\n')]:
            try:
                display_name, address = mail.rsplit('<', 1)
                local_part, domain = address.strip('>').rsplit('@', 1)
                # strip any surrounding quotes from the display name
                display_name = display_name.strip('" ')
                tmp.append(email.headerregistry.Address(display_name or "", local_part, domain))
            except ValueError:  # only email address, no name
                local_part, domain = mail.rsplit('@', 1)
                tmp.append(email.headerregistry.Address("", local_part, domain))

    return ", ".join(str(addr) for addr in tmp)


def get_header(msg: notmuch2.Message, header: str) -> None | str:
    """Get header from a message, or None if it doesn't exist."""
    try:
        return msg.header(header).replace('\t', ' ').strip()
    except (LookupError, AttributeError):
        return None


def split_email_addresses(header: str) -> List[str]:
    """Returns all email addresses (without the names) in a string."""
    addresses = re.findall(r'([^,][^@]*@[^,]+)', header)
    return [addr.strip() for addr in addresses]


def get_db() -> notmuch2.Database:
    """Get a new `Database` instance. Called before every request. Cached on first call."""
    if "db" not in g:
        g.db = notmuch2.Database()
    return g.db


def get_query(query_string: str, sort: Any = notmuch2.Database.SORT.NEWEST_FIRST, db: Optional[notmuch2.Database] = None, exclude: bool = True) -> Generator[notmuch2.Message, None, None]:
    """Get messages matching a query."""
    db = get_db() if db is None else db
    excluded = []
    if exclude:
        try:
            excluded = [tag for tag in db.config["search.exclude_tags"].split(';')
                        if tag != '' and f'tag:{tag}' not in query_string]
        except KeyError:
            pass
    return db.messages(query_string, exclude_tags=excluded, sort=sort)


def get_message(message_id: str | None) -> notmuch2.Message:
    """Get a single message."""
    if message_id is None:
        abort(404)
    try:
        msg = get_db().find(message_id)
    except LookupError:
        abort(404)
    return msg


def message_id_query(message_id: str) -> str:
    """Return an exact notmuch query for a message ID."""
    return 'id:"' + message_id.replace('"', '""') + '"'


# pylint: disable=unused-argument
def close_db(e: Optional[Any] = None) -> None:
    """Close the Database. Called after every request."""
    if "db" in g and g.db is not None:
        g.db.close()


def get_globals() -> Dict[str, Any]:
    """Get global configuration variables."""
    try:
        accts = current_app.config.custom["accounts"]  # type: ignore[attr-defined]
    except KeyError:
        accts = []
    tags = [tag for tag in get_db().tags if tag != "(null)" and not
            tag.startswith("due:") and not tag.startswith("grp:")]
    try:
        cmp = current_app.config.custom["compose"]  # type: ignore[attr-defined]
    except KeyError:
        cmp = []
    return {"accounts": accts, "allTags": tags, "compose": cmp}


def email_address_complete(query_string: str | None) -> Dict[str, str]:
    """Returns list of email addresses from messages that match the
    query_string."""
    if query_string is None:
        return {}
    qs = query_string.casefold()
    addrs: Dict[str, str] = {}
    i = 0
    msgs = get_query(f"from:{query_string} or to:{query_string}")
    for msg in msgs:
        for header in ['from', 'to', 'cc', 'bcc']:
            value = get_header(msg, header)  # type: ignore[arg-type]
            if value is not None and qs in value.casefold():
                for addr in split_email_addresses(value):
                    acf = addr.casefold()
                    if qs in acf:
                        match = re.search(r"[^ \"'<>]+@[^ >\"']+", acf)
                        if match:
                            email_addr = match.group()
                            # keep first one (i.e. most recent)
                            if email_addr not in addrs:
                                addrs[email_addr] = addr
        if i > 1000 or len(addrs) > 14:
            break
        i += 1
    return addrs


def create_app() -> Flask:
    """Flask application factory."""
    if os.getenv("FLASK_DEBUG"):
        app = Flask(__name__, static_folder="static", template_folder="../../client/")
    else:
        app = Flask(__name__, static_folder="static", template_folder="static")
    app.config["PROPAGATE_EXCEPTIONS"] = True
    app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 900
    Compress(app)

    config_path = (
        os.getenv("XDG_CONFIG_HOME")
        if os.getenv("XDG_CONFIG_HOME")
        else os.path.join(os.getenv("HOME", ""), ".config")
    )
    try:
        with open(os.path.join(config_path, "kukulkan", "config"), "r", encoding="utf8") as f:  # type: ignore[arg-type]
            app.config.custom = json.load(f)  # type: ignore[attr-defined]
    except FileNotFoundError:
        app.logger.warning("Configuration file not found, setting empty config.")
        app.config.custom = {}  # type: ignore[attr-defined]

    app.logger.setLevel(logging.INFO)

    @app.before_request
    def before_request() -> None:
        get_db()

    app.teardown_appcontext(close_db)

    @app.route("/", methods=['GET', 'POST'])
    def send_index() -> Any:
        globs = get_globals()
        result = query()
        if isinstance(result, tuple):
            globs["threads"] = []
            globs["error"] = result[0]["error"]
        else:
            globs["threads"] = result
        return render_template("index.html", data=globs)

    @app.route("/<path:path>", methods=['GET', 'POST'])
    def send_js(path: str) -> Any:
        full_path = safe_join(app.static_folder or "/", path)
        if path and full_path and os.path.exists(full_path):
            return send_from_directory(app.static_folder or "/", path)
        globs = get_globals()
        if path == "todo":
            globs["threads"] = query("tag:todo")
        elif path == "thread":
            globs["thread"] = thread()
        elif path == "message":
            if request.args.get("num") is None:
                globs["message"] = message()
            else:
                globs["message"] = attachment_message()
        elif path == "write":
            if request.args.get("message") is not None:
                globs["baseMessage"] = message()
        return render_template("index.html", data=globs)

    @app.after_request
    def security_headers(response: Response) -> Response:
        response.headers["X-Content-Type-Options"] = "nosniff"

        if (
            os.getenv("FLASK_DEBUG")
            or (
                "allow-cross-origin-write" in current_app.config.custom  # type: ignore[attr-defined]
                and current_app.config.custom["allow-cross-origin-write"] == "true"  # type: ignore[attr-defined]
                and (request.path.startswith("/write") or request.path.startswith("/api/edit_external"))
            )
        ):
            response.headers["Access-Control-Allow-Origin"] = "*"
            response.headers["Cross-Origin-Opener-Policy"] = "cross-origin"
            response.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
            response.headers["X-Frame-Options"] = "CROSSORIGIN"
        else:
            response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
            response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
        return response

    @app.route("/api/query/")
    def query(query_string: Optional[str] = None) -> List[Dict[str, Any]] | Tuple[Dict[str, str], int]:
        if query_string is None:
            query_string = request.args.get("query")

        def get_threads(q: str | None) -> Dict[str, Any]:
            if q is None:
                return {}
            msgs = get_query('thread:"{' + q.replace('"', '""') + '}"')
            # using dicts here to get everything in the order in which it occured
            threads = {}
            for msg in msgs:
                if msg.threadid not in threads:
                    subject = get_header(msg, "subject")
                    threads[msg.threadid] = {
                        "authors": {},
                        "newest_date": msg.date,
                        "subject": subject if subject else "(no subject)",
                        "tags": {}
                    }
                threads[msg.threadid]["authors"][get_header(msg, "from")] = 1
                threads[msg.threadid]["oldest_date"] = msg.date
                for tag in msg.tags:
                    threads[msg.threadid]["tags"][tag] = 1
            return threads

        try:
            threads = get_threads(query_string)
        except notmuch2.NotmuchError as e:
            return {"error": str(e)}, 400
        # second pass to create nested group structure
        nested_threads = {}
        seen_groups = []
        for t, thr in threads.items():
            grps = [tg for tg in thr["tags"].keys() if tg.startswith('grp:')]
            if len(grps) > 0:
                if grps[0] in seen_groups:
                    continue
                seen_groups.append(grps[0])
                nested_threads[t] = get_threads(f'tag:{grps[0]}')
            else:
                nested_threads[t] = thr

        db = get_db()

        def get_threads_ret(threads: Dict[str, Any]):
            return [get_threads_ret(threads[t])
                    if "authors" not in threads[t].keys()
                    else {"authors": list(threads[t]["authors"].keys())[::-1],
                          "newest_date": threads[t]["newest_date"],
                          "oldest_date": threads[t]["oldest_date"],
                          "subject": threads[t]["subject"],
                          "tags": list(threads[t]["tags"].keys()),
                          "thread_id": t,
                          # count all messages, including excluded ones
                          "total_messages": db.count_messages(f'thread:{t}')}
                    for t in threads.keys()]
        return get_threads_ret(nested_threads)

    @app.route("/api/address/")
    def complete_address() -> List[str]:
        query_string = request.args.get("query")
        return list(email_address_complete(query_string).values())

    @app.route("/api/email/")
    def complete_email() -> List[str]:
        query_string = request.args.get("query")
        return list(email_address_complete(query_string).keys())

    @app.route("/api/group_complete/")
    def complete_group() -> Dict[Any, str | None]:
        sq = request.args.get("query")
        grps = {}
        if sq is None:
            msgs = get_query("tag:/grp:.*/")
        else:
            msgs = get_query(f'tag:/grp:.*/ and subject:"{sq}"')
        for msg in msgs:
            subject = get_header(msg, "subject")
            grp = [tag for tag in msg.tags if tag.startswith("grp:")][0]
            if grp not in grps:
                grps[grp] = subject
            if len(grps) > 9:
                break
        return dict((v, k) for k, v in grps.items())

    @app.route("/api/thread/")
    def thread() -> Any:
        thread_id = request.args.get("thread")
        msgs = get_query(f'thread:{thread_id}',
                         sort=notmuch2.Database.SORT.OLDEST_FIRST,
                         exclude=False)
        return [message_to_json(m) for m in msgs]  # type: ignore[arg-type]

    @app.route("/api/attachment/")
    def attachment() -> Any:
        message_id = request.args.get("message")
        num = int(request.args.get("num") or -1)
        scale = int(request.args.get("scale") or 0)
        msg = get_message(message_id)
        d = message_attachment(msg, num)
        if not d:
            abort(404)
        if isinstance(d["content"], str):
            f = io.BytesIO(io.StringIO(d["content"]).getvalue().encode("utf8"))
        else:
            f = io.BytesIO(bytes(d["content"]))
            if "image" in d["content_type"] and scale != 0:
                img = Image.open(f)

                w, h = img.size
                sf = min(500 / max(w, h), 1)
                resized_img = img.resize((int(w * sf), int(h * sf)), Image.Resampling.LANCZOS)
                f = io.BytesIO()
                resized_img.save(f, format=img.format if img.format else 'JPEG')
                f.seek(0)
        return send_file(f, mimetype=d["content_type"], as_attachment=False,
                         download_name=d["filename"].replace('\n', ''))

    @app.route("/api/message_attachment/")
    def attachment_message() -> Any:
        message_id = request.args.get("message")
        num = int(request.args.get("num") or -1)
        msg = get_message(message_id)
        d = message_attachment(msg, num)
        if not d:
            abort(404)
        return eml_to_json(bytes(d["content"]))

    @app.route("/api/message/")
    def message() -> Dict[str, Any]:
        message_id = request.args.get("message")
        msg = get_message(message_id)
        return message_to_json(msg, True)

    @app.route("/api/message_html/")
    def message_html() -> str:
        message_id = request.args.get("message")
        msg = get_message(message_id)
        email_msg = email_from_notmuch(msg)
        html, _ = get_nested_body(email_msg, True)
        return html

    @app.route("/api/message_raw/")
    def raw_message() -> str:
        message_id = request.args.get("message")
        msg = get_message(message_id)
        with open(msg.path, "r", encoding="utf8") as f:
            content = f.read()
        return content

    @app.route("/api/message_auth/")
    def auth_message() -> Dict[str, Any]:
        message_id = request.args.get("message")
        msg = get_message(message_id)
        # https://npm.io/package/mailauth
        return json.loads(os.popen(f"mailauth {msg.path}").read())['arc']['authResults']

    @app.route("/api/group/")
    def group() -> str:
        tids = request.args.get("threads")
        if tids is None:
            abort(404)
        db = get_db()

        def get_gtag():
            for tid in tids.split(' '):
                threads = db.threads(f'thread:{tid}')
                for thread in threads:
                    for tag in thread.tags:
                        if tag.startswith("grp:"):
                            # assume that there is only one group tag
                            return tag
            return None
        gtag = get_gtag()

        if gtag is None:
            # new group, generate new group tag
            tags = [tag for tag in db.tags if tag.startswith("grp:")]
            if len(tags) == 0:
                gtag = "grp:0"  # OG group
            else:
                ltag_num = max(int(tag.split(':')[1], base=16) for tag in tags)
                gtag = f"grp:{(ltag_num + 1):x}"

        dbw = notmuch2.Database(mode=notmuch2.Database.MODE.READ_WRITE)
        try:
            for tid in tids.split(' '):
                threads = dbw.threads(f'thread:{tid}')
                for thread in threads:
                    for m in thread.toplevel():
                        with m.frozen():  # type: ignore[union-attr]
                            m.tags.add(gtag)  # type: ignore[union-attr]
        finally:
            dbw.close()
        return gtag

    @app.route("/api/tag_batch/")
    def change_tags() -> str:
        typ = request.args.get("type")
        nids = request.args.get("ids")
        if nids is None:
            abort(404)
        tags = request.args.get("tags")
        if tags is None:
            abort(404)
        dbw = notmuch2.Database(mode=notmuch2.Database.MODE.READ_WRITE)
        any_changed = False
        try:
            for nid in nids.split(ID_LIST_SEPARATOR):
                for tag in tags.split(' '):
                    if tag[0] == '-':
                        res = change_tag_int("remove", typ, nid, tag[1:], dbw, False)
                    else:
                        res = change_tag_int("add", typ, nid, tag, dbw, False)
                    if res != "":
                        any_changed = True
        finally:
            dbw.close()
        if not any_changed:
            abort(404)
        return f"{escape(nids)}/{escape(tags)}"

    @app.route("/api/tag/")
    def change_tag() -> str:
        return change_tag_int(request.args.get("op"), request.args.get("type"),
                              request.args.get("id"), request.args.get("tag"))

    def change_tag_int(op: str | None, typ: str | None, nid: str | None,
                       tag: str | None, dbw: Optional[notmuch2.Database] = None,
                       fail: Optional[bool] = True) -> str:
        if str is None or typ is None or nid is None or tag is None:
            abort(404)

        # pylint: disable=no-member
        id_query = message_id_query(nid) if typ == "message" else f"{typ}:{nid}"
        tag_prefix = 'not ' if op == "add" else ''
        query = f"{id_query} and {tag_prefix}tag:{tag}"
        should_close = True
        if dbw is None:
            dbw = notmuch2.Database(mode=notmuch2.Database.MODE.READ_WRITE)
        else:
            should_close = False
        changes = 0
        try:
            for msg in get_query(query, db=dbw, exclude=False):
                changes += 1
                with msg.frozen():  # type: ignore[union-attr]
                    if op == "add":
                        msg.tags.add(tag)  # type: ignore[union-attr]
                    elif op == "remove":
                        msg.tags.discard(tag)  # type: ignore[union-attr]
                    msg.tags.to_maildir_flags()

        finally:
            if should_close:
                dbw.close()
        if changes == 0:
            if fail:
                abort(404)
            else:
                return ""
        return escape(tag)

    @app.route('/api/edit_external', methods=['POST'])
    def edit_external() -> Any:
        try:
            editcmd = current_app.config.custom["compose"]["external-editor"]  # type: ignore[attr-defined]
            if not editcmd:
                abort(404)
        except KeyError:
            abort(404)

        # pylint: disable=consider-using-with
        tmp = NamedTemporaryFile(mode="w", delete=False, prefix="kukulkan-tmp-")
        try:
            tmp.write(request.values['body'])
            tmp.close()
            subprocess.run(editcmd.split(' ') + [tmp.name], check=True)
            with open(tmp.name, encoding="utf8") as tmp_file:
                return tmp_file.read()
        finally:
            tmp.close()
            os.unlink(tmp.name)

    @app.route('/api/send', methods=['GET', 'POST'])
    def send() -> Tuple[Dict[str, str], int]:
        try:
            accounts = current_app.config.custom["accounts"]  # type: ignore[attr-defined]
            account = [acct for acct in accounts if acct["id"] == request.values['from']][0]
        except (KeyError, IndexError) as e:
            raise ValueError("Unable to find matching account in config!") from e

        msg = email.message.EmailMessage()
        msg.set_content(request.values['body'])

        if request.values['action'] == "forward":
            # attach attachments and HTML from original mail
            ref_msg = get_message(request.values['refId'])
            ref_atts: List[Dict[str, Any]] = message_attachments(ref_msg)
            for key in request.values.keys():
                if key.startswith("attachment-") and key not in request.files:
                    try:
                        att = next(
                            tmp
                            for tmp in ref_atts
                            if tmp["filename"] == request.values[key]
                        )
                        typ = att["content_type"].split('/', 1)
                        if isinstance(att["content"], bytes):
                            msg.add_attachment(att["content"], maintype=typ[0], subtype=typ[1], filename=att["filename"])
                        else:
                            msg.add_attachment(att["content"], subtype=typ[1], filename=att["filename"])
                    except StopIteration:
                        # original HTML
                        email_msg = email_from_notmuch(ref_msg)
                        for part in email_msg.walk():
                            if part.get_content_type() == "text/html":
                                html = get_text_content(part)
                                msg.add_attachment(html, subtype="html")

        if request.values['action'].startswith("reply-cal-"):
            # create new calendar reply attachment
            action = request.values['action'].split('-')[2].capitalize()
            ref_msg = get_message(request.values['refId'])
            ref_atts = message_attachments(ref_msg)
            for key in request.values.keys():
                if key.startswith("attachment-") and key not in request.files:
                    att = [tmp for tmp in ref_atts if tmp["filename"] == request.values[key]][0]
                    typ = att["content_type"].split('/', 1)
                    gcal = icalendar.Calendar.from_ical(att["content"])
                    for component in gcal.walk("VEVENT"):
                        rcal = icalendar.Calendar()
                        rcal["method"] = "REPLY"
                        event = icalendar.Event()
                        event["uid"] = component["uid"]
                        event["dtstamp"] = datetime.datetime.now().strftime("%Y%m%dT%H%M%SZ")
                        event["sequence"] = component["sequence"]
                        event["dtstart"] = component["dtstart"]
                        event["dtend"] = component["dtend"]
                        event["organizer"] = component["organizer"]
                        event["description"] = component["description"]
                        event["location"] = component["location"]
                        event["summary"] = f"{action}: {component['summary']}"
                        attendee = icalendar.vCalAddress(f'MAILTO:{account["email"]}')
                        attendee.params['cn'] = icalendar.vText(account["name"])  # type: ignore[attr-defined]
                        if action == "Accept":
                            attendee.params['partstat'] = icalendar.vText('ACCEPTED')  # type: ignore[attr-defined]
                        elif action == "Decline":
                            attendee.params['partstat'] = icalendar.vText('DECLINED')  # type: ignore[attr-defined]
                        else:
                            attendee.params['partstat'] = icalendar.vText(action.upper())  # type: ignore[attr-defined]
                        event.add('attendee', attendee)
                        rcal.add_component(event)
                        msg.add_attachment(rcal.to_ical().decode("utf8"),
                                           subtype=typ[1],
                                           params={"method": "REPLY"},
                                           filename=att["filename"])

        for att_file in request.files:
            content = request.files[att_file].read()
            typ = request.files[att_file].mimetype.split('/', 1)
            msg.add_attachment(content, maintype=typ[0], subtype=typ[1],
                               filename=request.files[att_file].filename)

        if "key" in account and "cert" in account:
            # using as_bytes directly doesn't seem to trigger content transfer
            # encoding etc, so the computed digest will be different from what's
            # sent
            with open(account["key"], 'rb') as key_data:
                key = load_pem_private_key(key_data.read(), password=None)  # type: ignore[assignment]
            with open(account["cert"], 'rb') as cert_data:
                cert = x509.load_pem_x509_certificate(cert_data.read())

            out = pkcs7.PKCS7SignatureBuilder().set_data(
                msg.as_string(policy=send_policy).encode("utf8")
            ).add_signer(
                cert, key, hashes.SHA512(), rsa_padding=padding.PKCS1v15()  # type: ignore[arg-type]
            ).sign(
                Encoding.SMIME, [pkcs7.PKCS7Options.DetachedSignature]
            )
            msg = email.message_from_bytes(out, policy=policy)  # type: ignore[assignment]

        msg['Subject'] = request.values['subject']
        msg['From'] = f'{account["name"]} <{account["email"]}>'
        msg['To'] = email_addresses_header(request.values['to'])
        msg['Cc'] = email_addresses_header(request.values['cc'])
        msg['Bcc'] = email_addresses_header(request.values['bcc'])
        msg['Date'] = email.utils.formatdate(localtime=True)

        msg_id = email.utils.make_msgid("kukulkan")
        msg['Message-ID'] = msg_id

        if request.values['action'] == "reply" or request.values['action'].startswith("reply-cal-"):
            ref_msg = get_message(request.values['refId'])
            mid = get_header(ref_msg, "Message-ID")
            msg['In-Reply-To'] = f"<{mid}>"
            if refs := get_header(ref_msg, "References"):
                msg['References'] = f"{refs} <{mid}>"
            else:
                msg['References'] = f"<{mid}>"

        # need to extract the request values for testing
        ra = request.values['action']
        if ra == "reply" or ra == "forward" or ra.startswith("reply-cal-"):
            rr = request.values['refId']
        else:
            rr = None
        rt = request.values['tags']

        # claude helped with this
        def worker(send_id: str) -> None:
            sendcmd = account["sendmail"]
            bytes_msg = msg.as_string(policy=send_policy).encode("utf8")
            bytes_total = len(bytes_msg)
            bytes_written: queue.Queue = queue.Queue()
            with subprocess.Popen(sendcmd.split(' '), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as p:
                input_thread = threading.Thread(target=feed_input, args=(p, io.BytesIO(bytes_msg), bytes_written))
                input_thread.start()

                while True:
                    send_queue.put({"send_id": send_id, "send_status": "sending", "progress": bytes_written.get() / bytes_total})
                    if input_thread.is_alive() is False:
                        break
                out, err = p.communicate()
                send_output = out.decode("utf8") + err.decode("utf8")

                if p.returncode == 0:
                    prefix = ""
                    try:
                        prefix = account["save_sent_to"]
                    except KeyError:
                        try:
                            db = notmuch2.Database()
                            prefix = db.config["database.path"]
                        except KeyError:
                            pass
                        finally:
                            db.close()
                    fname = os.path.join(prefix, f"{msg_id[1:-1]}:2,S")
                    with open(fname, "w", encoding="utf8") as f:
                        f.write(msg.as_string(policy=send_policy))

                    db_write = notmuch2.Database(mode=notmuch2.Database.MODE.READ_WRITE)
                    try:
                        with db_write.atomic():
                            if rr is not None:
                                if ra == "reply" or ra.startswith("reply-cal-"):
                                    reftag = "replied"
                                elif ra == "forward":
                                    reftag = "passed"
                                ref_msgs = get_query(message_id_query(rr), db=db_write,
                                                     exclude=False)
                                for ref_msg in ref_msgs:
                                    # pylint: disable=possibly-used-before-assignment
                                    ref_msg.tags.add(reftag)  # type: ignore[union-attr]
                                    ref_msg.tags.to_maildir_flags()

                            (notmuch_msg, _) = db_write.add(fname)
                            tags = notmuch_msg.tags
                            for tag in rt.split(',') + account["additional_sent_tags"]:
                                if tag != "":
                                    tags.add(tag)
                            tags.add("sent")
                    finally:
                        db_write.close()
                else:
                    print(f"Error in send: {send_output}")

                send_queue.put({"send_id": send_id, "send_status": p.returncode, "send_output": send_output})

        send_id = str(datetime.datetime.now().timestamp())
        threading.Thread(target=worker, args=(send_id,)).start()
        return {"send_id": send_id}, 202

    # claude helped with this
    @app.route("/api/send_progress/<send_id>")
    def task_progress(send_id: str) -> Response:
        def generate() -> Any:
            run = True
            while run:
                try:
                    progress = send_queue.get()
                    if progress["send_id"] == send_id:
                        if progress["send_status"] != "sending":
                            run = False
                        yield f"data: {json.dumps(progress)}\n\n"
                    else:
                        send_queue.put(progress)
                except queue.Empty:
                    yield f"data: {json.dumps({'send_id': send_id, 'progress': '0'})}\n\n"
                    run = False
        return Response(generate(), mimetype='text/event-stream')

    return app


def strip_tags(soup: BeautifulSoup) -> None:
    """Strip HTML tags."""
    for typ in ["a", "span", "em", "strong", "u", "i", "font", "mark", "label",
                "s", "sub", "sup", "tt", "bdo", "button", "cite", "del", "b"]:
        for t in soup.find_all(typ):
            t.unwrap()  # type: ignore[union-attr]
    soup.smooth()


# Copilot
def get_inline_content(email_msg: email.message.Message) -> Dict[str, Tuple[str, bytes]]:
    """Extracts inline content with Content-ID from email message.

    Returns a dictionary mapping Content-ID (with angle brackets stripped) to
    (content_type, data) tuples. Only extracts parts that:
    - Have a Content-ID header (Content-Id or Content-ID)
    - Have Content-Disposition set to "inline" OR no Content-Disposition header
      (as per RFC 2183, inline is the default when not specified)
    - Can be successfully decoded

    Args:
        email_msg: The email message to extract inline images from

    Returns:
        Dictionary mapping Content-ID strings to (content_type, binary_data) tuples
    """
    inline_content = {}
    for part in email_msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        content_id = part.get("Content-Id") or part.get("Content-ID")
        if content_id:
            disposition = part.get_content_disposition()
            # Include parts with inline disposition or no disposition (default is inline per RFC 2183)
            if disposition == "inline" or disposition is None:
                # Remove angle brackets if present
                cid = content_id.strip('<>')
                content_type = part.get_content_type()
                try:
                    # Get the binary content
                    data = bytes(part.get_payload(decode=True))
                    if data:
                        inline_content[cid] = (content_type, data)
                except Exception:
                    pass
    return inline_content


# Claude
def get_text_content(part: email.message.Message, fallbacks: Tuple[str, str] = ("utf-8", "cp1252")) -> str:
    try:
        return part.get_content()  # type: ignore[attr-defined]
    except LookupError:  # unknown charset, e.g. unknown-8bit
        raw = part.get_payload(decode=True) or b""  # type: ignore[union-attr]
        for enc in fallbacks:
            try:
                return raw.decode(enc)  # type: ignore[union-attr]
            except UnicodeDecodeError:
                continue
        return raw.decode("latin-1")  # type: ignore[union-attr]


def get_nested_body(email_msg: email.message.Message, html: bool = False) -> Tuple[str, bool]:
    """Gets all, potentially MIME-nested bodies."""
    has_html = False
    content = ""
    for part in email_msg.walk():
        if part.get_content_type() == "text/plain" and html is False:
            content += get_text_content(part)
        elif part.get_content_type() == "text/html":
            has_html = True
            if html is True:
                content += get_text_content(part)
        elif part.get_content_type() == "application/pkcs7-mime":
            # https://stackoverflow.com/questions/58427642/how-to-extract-data-from-application-pkcs7-mime-using-the-email-module-in-pyth
            content_info = cms.ContentInfo.load(part.get_payload(decode=True))
            compressed_data = content_info['content']
            smime = compressed_data['encap_content_info']['content'].native
            tmp = email.message_from_bytes(smime, policy=policy)  # type: ignore[arg-type]
            tmp_content, tmp_has_html = get_nested_body(tmp, html)
            content += tmp_content
            if tmp_has_html:
                has_html = True

    if html is True and content:
        try:
            repl = current_app.config.custom["filter"]["content"]["text/html"]  # type: ignore[attr-defined]
            content = re.sub(repl[0], repl[1], content)
        except KeyError:
            pass
        except Exception as e:
            current_app.logger.error(f"Exception when replacing HTML content: {str(e)}")

        # remove any conflicting document encodings
        tmp_html = lxml.html.fromstring(re.sub("<[?]xml[^>]+>", "", content))
        for tag in tmp_html.xpath('//*[@*[contains(.,"http")]]'):  # type: ignore[union-attr]
            for name, value in tag.items():  # type: ignore[union-attr]
                if "http" in value and not name == "href":
                    del tag.attrib[name]  # type: ignore[union-attr]
        content = lxml.html.tostring(cleaner.clean_html(tmp_html), encoding=str)
        content = re.sub(r'(?i)background-image:.*http.*?;', '', content)

        # Copilot
        # Replace cid: references with data URIs for inline content
        if "cid:" in content.lower():
            inline_content = get_inline_content(email_msg)
            if inline_content:
                # Replace cid: references in src attributes (with optional whitespace around =)
                def replace_cid(match):
                    cid = match.group(1)
                    if cid in inline_content:
                        content_type, data = inline_content[cid]
                        data_base64 = base64.b64encode(data).decode('ascii')
                        return f'src="data:{content_type};base64,{data_base64}"'
                    return match.group(0)  # Return original if CID not found

                content = re.sub(r'src\s*=\s*["\']cid:([^"\']+)["\']', replace_cid, content, flags=re.IGNORECASE)

    if html is False:
        if content:
            # "plain" text might be HTML...
            if "<html" in content:
                soup = BeautifulSoup(content, features='html.parser')
                strip_tags(soup)
                content = ''.join(soup.get_text("\n\n", strip=True))
        else:
            content_html, _ = get_nested_body(email_msg, True)
            soup = BeautifulSoup(content_html, features='html.parser')
            strip_tags(soup)
            content = ''.join(soup.get_text("\n\n", strip=True))
        try:
            repl = current_app.config.custom["filter"]["content"]["text/plain"]  # type: ignore[attr-defined]
            content = re.sub(repl[0], repl[1], content)
        except KeyError:
            pass
        except Exception as e:
            current_app.logger.error(f"Exception when replacing text content: {str(e)}")

    try:
        if current_app.config.custom["filter"]["remove-safelinks"] == "true":  # type: ignore[attr-defined]
            content = re.sub(SAFELINKS_REGEX, lambda x: unquote(x.group(1)), content)
    except KeyError:
        pass
    except Exception as e:
        current_app.logger.error(f"Exception when removing safelinks: {str(e)}")

    return content, has_html


def attendee_matches_addr(c: icalendar.vCalAddress, message: email.message.Message) -> bool:
    """Check if a meeting attendee matches an address."""
    forwarded_to = message.get("X-Forwarded-To")
    if forwarded_to:
        forwarded_to = forwarded_to.strip()
    try:
        addr = str(c).split(':')[1]
    except IndexError:
        addr = c
    try:
        accounts = current_app.config.custom["accounts"]  # type: ignore[attr-defined]
        for acct in accounts:
            if acct["email"] == addr or forwarded_to == acct["email"]:
                return True
        if forwarded_to == addr:
            return True
    except KeyError:
        pass
    return False


def get_attachments(email_msg: email.message.Message, content: bool = False) -> List[Dict[str, Any]]:
    """Returns all attachments for an email message."""
    attachments = []
    for part in email_msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        if (part.get_content_disposition() in ["attachment", "inline"] or part.get_content_type() == "text/calendar") and not (part.get_content_disposition() == "inline" and part.get_content_type() == "text/plain"):
            try:
                ctnt = get_text_content(part)
            except KeyError:
                ctnt = part.get_payload(decode=True)  # type: ignore[assignment]
            preview = None
            if part.get_content_type() == "text/calendar" or part.get_content_type() == "text/x-vcalendar":
                # create "preview"
                try:
                    if "BEGIN:VCALENDAR" in ctnt and "END:VCALENDAR" not in ctnt:
                        ctnt += "END:VCALENDAR"  # thanks outlook!
                    gcal = icalendar.Calendar.from_ical(ctnt)
                    timezone = None
                    status = None
                    for component in gcal.walk("VEVENT"):
                        if component.get("organizer"):
                            try:
                                people = [component.get("organizer").params["CN"]]
                            except KeyError:
                                people = []
                        else:
                            people = []
                        try:
                            a = component.get("attendee")
                            if isinstance(a, list):
                                for c in a:
                                    people.append(c.params["CN"])
                                    if attendee_matches_addr(c, email_msg):
                                        status = c.params["PARTSTAT"]
                            elif a:
                                people.append(a.params["CN"])
                                if attendee_matches_addr(a, email_msg):
                                    status = a.params["PARTSTAT"]
                        except KeyError:
                            pass

                        dtstart = None
                        dtend = None
                        try:
                            def get_timestamp(dt: datetime.date) -> int:
                                if isinstance(dt, datetime.datetime):
                                    return int(dt.timestamp())
                                # Convert date to datetime at midnight
                                dt_with_time = datetime.datetime.combine(dt, datetime.datetime.min.time())
                                return int(dt_with_time.timestamp())

                            dtstart = get_timestamp(component.get("dtstart").dt)
                            dtend = get_timestamp(component.get("dtend").dt)

                            # this assumes that start and end are the same timezone
                            timezone = str(component.get("dtstart").dt.tzinfo)
                        except AttributeError:  # stuff missing
                            pass
                        try:
                            rrule = component.get("rrule").to_ical().decode("utf8")
                            recur = RecurringEvent().format(rrulestr(component.get("rrule").to_ical().decode("utf8")))
                        except AttributeError:
                            rrule = None
                            recur = ""
                        try:
                            method = gcal["method"]
                        except KeyError:
                            method = None
                        preview = {
                            "method": method,
                            "status": status,
                            "summary": component.get("summary"),
                            "location": component.get("location"),
                            "start": dtstart,
                            "dtstart": component.get("dtstart").to_ical().decode("utf8") if component.get("dtstart") else None,
                            "end": dtend,
                            "dtend": component.get("dtend").to_ical().decode("utf8") if component.get("dtend") else None,
                            "attendees": ", ".join(people),
                            "recur": recur,
                            "rrule": rrule
                        }
                except ValueError:
                    pass

                if preview and timezone:
                    preview["tz"] = timezone

            attachments.append({
                "filename": part.get_filename() if part.get_filename() else "unnamed attachment",
                "content_type": part.get_content_type(),
                "content_size": len(bytes(ctnt, "utf8")) if isinstance(ctnt, str) else len(bytes(ctnt)),
                "content": ctnt if content else None,
                "preview": preview
            })

            # "nested" attachments
            if part.get_content_type() == "application/pkcs7-mime":
                # https://stackoverflow.com/questions/58427642/how-to-extract-data-from-application-pkcs7-mime-using-the-email-module-in-pyth
                content_info = cms.ContentInfo.load(part.get_payload(decode=True))
                compressed_data = content_info['content']
                smime = compressed_data['encap_content_info']['content'].native
                tmp = email.message_from_bytes(smime, policy=policy)  # type: ignore[arg-type]
                att_tmp = get_attachments(tmp, content)
                attachments += att_tmp
    return attachments


def smime_verify(part: email.message.Message, accts: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Verify S/MIME signature of signed part, considering CAs in accounts."""
    try:
        trusted_certs = []
        if 'ca-bundle' in current_app.config.custom:  # type: ignore[attr-defined]
            with open(current_app.config.custom['ca-bundle'], "rb") as f:  # type: ignore[attr-defined]
                trusted_certs.append(x509.load_pem_x509_certificate(f.read()))
        for acct in accts:
            if 'ca' in acct:
                for ca in acct['ca']:
                    with open(ca, "rb") as f:
                        trusted_certs.append(x509.load_pem_x509_certificate(f.read()))

        signature_data = None
        signed_content = None

        for pt in part.walk():
            content_type = pt.get_content_type()
            if "pkcs7-signature" in content_type:
                signature_data = pt.get_payload(decode=True)
            elif "pkcs7-mime" in content_type:
                pkcs7_data = base64.b64decode(str(pt.get_payload()))
                try:
                    signature_data = pkcs7_data
                    signed_content = cms.ContentInfo.load(pkcs7_data)["content"]["encap_content_info"]["content"].contents
                except Exception as e:
                    raise ValueError(f"Failed to parse PKCS#7 data: {str(e)}") from e
            # take the first part that is not the key -- there may be nested parts under it that we don't want
            elif content_type != 'multipart/signed' and signed_content is None:
                # S/MIME needs CRLF line endings
                signed_content = bytes(pt).replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')

        if signature_data is None or signed_content is None:
            raise ValueError("unable to find signature and signed content")

        message = None

        # parts of this code taken from endesive
        signed_data_content = cms.ContentInfo.load(signature_data)["content"]
        signature = signed_data_content["signer_infos"][0]["signature"].native
        algo = signed_data_content["digest_algorithms"][0]["algorithm"].native
        attrs = signed_data_content["signer_infos"][0]["signed_attrs"]
        md_data = getattr(hashlib, algo)(signed_content).digest()
        if attrs is not None and not isinstance(attrs, core.Void):
            md_signed = None
            for attr in attrs:
                if attr["type"].native == "message_digest":
                    md_signed = attr["values"].native[0]
            signed_data = attrs.dump()
            signed_data = b"\x31" + signed_data[1:]
        else:
            md_signed = md_data
            signed_data = signed_content
        hashok = md_data == md_signed
        if not hashok:
            message = "digests don't match"
        cert = None
        serial = signed_data_content["signer_infos"][0]["sid"].native["serial_number"]
        for tmpcert in signed_data_content["certificates"]:
            if serial == tmpcert.native["tbs_certificate"]["serial_number"]:
                cert = tmpcert.chosen
        x509cert = x509.load_pem_x509_certificate(pem.armor("CERTIFICATE", cert.dump()), default_backend())  # type: ignore[union-attr]
        public_key = x509cert.public_key()

        sigalgo = signed_data_content["signer_infos"][0]["signature_algorithm"]
        sigalgoname = sigalgo.signature_algo
        if isinstance(public_key, ec.EllipticCurvePublicKey):
            try:
                public_key.verify(
                    signature,
                    signed_data,
                    ec.ECDSA(getattr(hashes, algo.upper())()),
                )
                signatureok = True
            except Exception as e:
                signatureok = False
                message = str(e)
        elif sigalgoname == "rsassa_pss":
            parameters = sigalgo["parameters"]
            salgo = parameters["hash_algorithm"].native["algorithm"].upper()
            mgf = getattr(padding, parameters["mask_gen_algorithm"].native["algorithm"].upper())(getattr(hashes, salgo)())
            salt_length = parameters["salt_length"].native
            try:
                public_key.verify(  # type: ignore[call-arg, union-attr]
                    signature,
                    signed_data,
                    padding.PSS(mgf, salt_length),  # type: ignore[arg-type]
                    getattr(hashes, salgo)(),
                )
                signatureok = True
            except Exception as e:
                signatureok = False
                message = str(e)
        elif sigalgoname == "rsassa_pkcs1v15":
            try:
                public_key.verify(  # type: ignore[call-arg, union-attr]
                    signature,
                    signed_data,
                    padding.PKCS1v15(),  # type: ignore[arg-type]
                    getattr(hashes, algo.upper())(),
                )
                signatureok = True
            except Exception as e:
                signatureok = False
                message = str(e)
        else:
            raise ValueError("unknown signature algorithm")

        certok = False
        try:
            store = Store(trusted_certs)
            builder = PolicyBuilder().store(store)
            verifier = builder.build_client_verifier()
            verifier.verify(x509cert, [])
            certok = True
        except Exception as e:
            certok = False
            message = str(e)

        if certok is False and message is None:
            message = f"signed by {x509cert.issuer}"

        if hashok and signatureok and certok:
            return {"valid": True}
        if hashok and signatureok:
            return {"valid": None, "message": f"self-signed or unavailable certificate(s): {message}"}
        return {"valid": False, "message": f"invalid signature: {message}"}

    except ValueError as e:
        current_app.logger.error(f"Exception in smime_verify: {str(e)}")
        return {"valid": False, "message": f"An internal error has occurred: {str(e)}"}


def eml_to_json(message_bytes: bytes) -> Dict[str, Any]:
    """Converts an eml attachment (represented as bytes) to a JSON object."""
    email_msg = email.message_from_bytes(message_bytes, policy=policy)  # type: ignore[arg-type]
    body, has_html = get_nested_body(email_msg)
    res = {
        "from": email_msg["from"].strip().replace('\t', ' ') if "from" in email_msg else "",
        "to": split_email_addresses(email_msg["to"]) if "to" in email_msg else [],
        "cc": split_email_addresses(email_msg["cc"]) if "cc" in email_msg else [],
        "bcc": split_email_addresses(email_msg["bcc"]) if "bcc" in email_msg else [],
        "date": email_msg["date"].strip() if "date" in email_msg else "",
        "subject": email_msg["subject"].strip().replace('\t', ' ') if "subject" in email_msg else "",
        "message_id": email_msg["Message-ID"].strip() if "Message-ID" in email_msg else "",
        "in_reply_to": email_msg["In-Reply-To"].strip() if "In-Reply-To" in email_msg else None,
        "reply_to": split_email_addresses(email_msg["Reply-To"]) if "Reply-To" in email_msg else [],
        "forwarded_to": email_msg["X-Forwarded-To"].strip() if "X-Forwarded-To" in email_msg else None,
        "delivered_to": email_msg["Delivered-To"].strip() if "Delivered-To" in email_msg else None,
        "body": {
            "text/plain": body,
            "text/html": has_html
        },
        "attachments": [],
        "notmuch_id": None,
        "tags": [],
        "signature": None
    }
    return res


def message_to_json(msg: notmuch2.Message, get_deleted_body: bool = False) -> Dict[str, Any]:
    """Converts a `notmuch2.Message` instance to a JSON object."""
    from_addr = get_header(msg, "from")
    if "deleted" in msg.tags and get_deleted_body is False:
        attachments = []
        body = "(deleted message)"
        has_html = False
        signature = None
    else:
        email_msg = email_from_notmuch(msg)

        attachments = get_attachments(email_msg)
        body, has_html = get_nested_body(email_msg)

        signature = None
        # signature verification
        # https://gist.github.com/russau/c0123ef934ef88808050462a8638a410
        for part in email_msg.walk():
            if part.get('Content-Type') and "signed" in part.get('Content-Type'):  # type: ignore[operator]
                if "pkcs7-signature" in part.get('Content-Type') or "pkcs7-mime" in part.get('Content-Type'):  # type: ignore[operator]
                    try:
                        accounts = current_app.config.custom["accounts"]  # type: ignore[attr-defined]
                        accts = [acct for acct in accounts if from_addr and acct["email"] in from_addr]
                    except KeyError:
                        accts = []
                    signature = smime_verify(part, accts)
                elif "pgp-signature" in part.get('Content-Type'):  # type: ignore[operator]
                    signed_content = bytes(part.get_payload()[0])  # type: ignore[arg-type, index]
                    sig = bytes(part.get_payload()[1])  # type: ignore[arg-type, index]
                    gpg = GPG()
                    public_keys = gpg.list_keys()
                    addr = None
                    try:
                        if from_addr is not None:
                            [_, address] = from_addr.split('<')
                            addr = address.split('>')[0]
                        else:
                            addr = from_addr  # type: ignore[assignment]
                    except ValueError:
                        pass

                    if addr is None:
                        signature = {"valid": False, "message": "No from address!"}
                    else:
                        found = False
                        for pkey in public_keys:
                            for uid in pkey.get('uids'):
                                if addr in uid:
                                    found = True
                        if not found and 'gpg-keyserver' in current_app.config.custom:  # type: ignore[attr-defined]
                            current_app.logger.info(f"Key for {addr} not found, attempting to download...")
                            # TODO: handle case where server is unreachable
                            keys = gpg.search_keys(addr, current_app.config.custom['gpg-keyserver'])  # type: ignore[attr-defined]
                            if len(keys) > 0:
                                for key in keys:
                                    current_app.logger.info(f"Getting key {key.get('keyid')}")
                                    gpg.recv_keys(current_app.config.custom['gpg-keyserver'], key.get('keyid'))  # type: ignore[attr-defined]
                        osfile, path = mkstemp()
                        try:
                            with os.fdopen(osfile, 'wb') as fd:
                                fd.write(sig)
                                fd.close()
                                verified = gpg.verify_data(path, signed_content)  # type: ignore[attr-defined]
                                if verified.valid:
                                    signature = {"valid": True}
                                else:
                                    signature = {"valid": False, "message": f"{verified.status}, {verified.problems[0]['status']}"}
                        except Exception as e:
                            current_app.logger.error(f"Exception in gpg_verify: {str(e)}")
                            signature = {"valid": False, "message": "An internal error has occurred."}
                        finally:
                            os.unlink(path)

    res = {
        "from": from_addr,
        "to": split_email_addresses(hdr) if (hdr := get_header(msg, "to")) else [],
        "cc": split_email_addresses(hdr) if (hdr := get_header(msg, "cc")) else [],
        "bcc": split_email_addresses(hdr) if (hdr := get_header(msg, "bcc")) else [],
        "date": get_header(msg, "date"),
        "subject": get_header(msg, "subject"),
        "message_id": get_header(msg, "Message-ID"),
        "in_reply_to": get_header(msg, "In-Reply-To"),
        "reply_to": split_email_addresses(hdr) if (hdr := get_header(msg, "Reply-To")) else [],
        "forwarded_to": get_header(msg, "X-Forwarded-To"),
        "delivered_to": get_header(msg, "Delivered-To"),
        "body": {
            "text/plain": body,
            "text/html": has_html
        },
        "attachments": attachments,
        "notmuch_id": msg.messageid,
        "tags": list(msg.tags),
        "signature": signature
    }
    if f"<{res['message_id']}>" == res['in_reply_to']:
        # this should never happen, but apparently does
        res['in_reply_to'] = None
    return res


def message_attachments(message: notmuch2.Message) -> List[Dict[str, Any]]:
    """Returns all attachments of a `notmuch2.Message` instance."""
    email_msg = email_from_notmuch(message)
    return get_attachments(email_msg, True)


def message_attachment(message: notmuch2.Message, num: int = -1) -> Optional[Dict[str, Any]]:
    """Returns attachment no. `num` of a `notmuch2.Message` instance."""
    attachments = message_attachments(message)
    if not attachments or num > len(attachments) - 1:
        return None
    return attachments[num]


def email_from_notmuch(message: notmuch2.Message) -> email.message.EmailMessage:
    """Returns the email message corresponding to a `notmuch2Message` instance."""
    with open(message.path, "rb") as f:
        email_msg = email.message_from_binary_file(f, policy=policy)  # type: ignore[arg-type]
        return email_msg
