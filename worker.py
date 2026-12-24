"""Private single-owner Telegram intake. No secrets or article text are logged."""
import argparse
import datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
from contextlib import closing
import private_storage as storage
import subprocess
import time
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("XDG_STATE_HOME", Path.home()/".local/state"))/"readwise-saver"
FIELDS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
API = "https://api.telegram.org"
STOP = False
LOG = logging.getLogger("readwise-saver")
TRACKING = {"fbclid", "gclid", "scid"}

def canonical_url(value, allowed):
    try:
        p = urlsplit(value)
        if p.scheme != "https" or p.hostname not in allowed or p.username or p.password or p.port or not p.path or p.path == "/":
            return None
        if any(ord(c)<32 for c in value) or len(value)>4096: return None
        sensitive = {"access_token","auth","authorization","api_key","apikey","key","password",
                     "secret","signature","sig","session","sessionid","token","jwt","code","x-amz-signature"}
        for part in (p.query, p.fragment):
            if any(k.lower() in sensitive for k, _ in parse_qsl(part, keep_blank_values=True)):
                return None
        path = re.sub(r"/amp/?$", "/", p.path).rstrip("/") or "/"
        query = urlencode([(k,v) for k,v in parse_qsl(p.query,keep_blank_values=True) if not k.lower().startswith("utm_") and k.lower() not in TRACKING])
        return urlunsplit(("https",p.hostname,path,query,""))
    except (ValueError,TypeError):
        return None

def accepted_message(update, owner, allowed):
    m=update.get("message", {})
    c=m.get("chat", {}); s=m.get("from", {})
    if c.get("type")!="private" or c.get("id")!=owner or s.get("id")!=owner or s.get("is_bot"):
        return None
    text=m.get("text") or m.get("caption") or ""
    urls=re.findall(r"https://[^\s<>\"]+",text)
    if len(urls)!=1:return None
    raw=urls[0].rstrip(".,;:!?)]}")
    key=canonical_url(raw,allowed)
    return (raw,key) if key else None

def database(path):
    path = storage.prepare_database(Path(path))
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=15)

    def complete_schema():
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        return {"meta", "jobs", "reader_settings", "reader_hosts", "reader_owner"} <= names

    try:
        db.execute("PRAGMA foreign_keys=ON")
        if not complete_schema():
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not complete_schema():
                    storage.backup_current(db)
                    storage.sql_script(db, """
      CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS jobs(
        id INTEGER PRIMARY KEY, url TEXT NOT NULL, url_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'pending', reader_url TEXT, counts_json TEXT,
        received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        finished_at TEXT
      );
      CREATE TABLE IF NOT EXISTS reader_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), bot_username TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS reader_hosts(
        position INTEGER PRIMARY KEY CHECK(position>=0), hostname TEXT NOT NULL UNIQUE
      );
      CREATE TABLE IF NOT EXISTS reader_owner(
        id INTEGER PRIMARY KEY CHECK(id=1), owner_id INTEGER NOT NULL CHECK(owner_id>0)
      );
                    """)
                    storage.verify(db)
        db.execute("PRAGMA journal_mode=WAL")
        return db
    except BaseException:
        db.close()
        raise


def bind_owner(db, owner):
    """Only call after credential and remote bot identity checks."""
    if type(owner) is not int or owner <= 0:
        raise ValueError("private owner required")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO reader_owner VALUES(1,?)", (owner,))
        if db.execute("SELECT owner_id FROM reader_owner WHERE id=1").fetchone() != (owner,):
            raise ValueError("unexpected ledger owner")


def ingest(db, updates, owner, allowed):
    rejected=0
    with db:
        for u in updates:
            uid=u.get("update_id")
            if not isinstance(uid,int):continue
            val=accepted_message(u,owner,allowed)
            if val:
                db.execute("INSERT OR IGNORE INTO jobs(id,url,url_key) VALUES (?,?,?)",(uid,*val))
            elif u.get("message",{}).get("chat",{}).get("id")==owner: rejected+=1
            db.execute("INSERT INTO meta(k,v) VALUES('offset',?) ON CONFLICT(k) DO UPDATE SET v=max(v,excluded.v)",(uid+1,))
    return rejected

def offset(db):
    row=db.execute("SELECT v FROM meta WHERE k='offset'").fetchone()
    return row[0] if row else 0

def recover(db):
    with db:
        db.execute("UPDATE jobs SET status='uncertain',finished_at=CURRENT_TIMESTAMP WHERE status='processing'")

def claim(db):
    with db:
        row=db.execute("SELECT id,url FROM jobs WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
        if row:db.execute("UPDATE jobs SET status='processing' WHERE id=?",(row[0],))
    return row

def reader_url(raw):
    if not isinstance(raw,str):return None
    try:
        p=urlsplit(raw)
        if p.scheme!="https" or p.netloc!="read.readwise.io" or p.username or p.password or p.port:return None
        if not re.fullmatch(r"/(?:(?:new|later|archive|shortlist|feed)/)?read/[A-Za-z0-9]+/?",p.path):return None
        return urlunsplit(("https","read.readwise.io",p.path.rstrip("/"),"",""))
    except ValueError:return None

def complete(db, jid, result):
    status=result.get("status","uncertain")
    if status not in {"saved","saved_partial","uncertain","auth_required","source_unavailable","extensions_unavailable","runtime_error"}:status="uncertain"
    url=reader_url(result.get("readerUrl"))
    if not url and status in {"saved","saved_partial"}:status="uncertain"
    counts={k:v for k,v in result.items() if k in {"sourceParagraphs","matchedParagraphs","sourceWords","matchedWords","savedWords"} and type(v) is int and v>=0}
    if status=="saved" and not (
        counts.get("sourceParagraphs",0)>0 and counts.get("sourceWords",0)>0
        and counts.get("matchedParagraphs")==counts["sourceParagraphs"]
        and counts.get("matchedWords")==counts["sourceWords"]
        and counts.get("savedWords",0)>=counts["sourceWords"]
    ):status="saved_partial"
    with db:
        db.execute("UPDATE jobs SET status=?,reader_url=?,counts_json=?,finished_at=CURRENT_TIMESTAMP WHERE id=?",(status,url,json.dumps(counts),jid))
    return status,url

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

class Bot:
    def __init__(self, token):
        if not re.fullmatch(r"[0-9]{5,}:[A-Za-z0-9_-]{20,}",token):raise ValueError("invalid credential format")
        self.token=token
        self.opener=build_opener(ProxyHandler({}), NoRedirect())
    def call(self, method, data=None, timeout=55):
        if method not in {"getMe","getUpdates","sendMessage"}:raise ValueError("method not allowed")
        request=Request(f"{API}/bot{self.token}/{method}",data=json.dumps(data or {}).encode(),headers={"Content-Type":"application/json"})
        # The URL contains a token, so never log request or exception repr.
        try:
            with self.opener.open(request,timeout=timeout) as response:
                obj=json.load(response)
        except HTTPError as e:
            raise RuntimeError(f"telegram HTTP {e.code}") from None
        except Exception:
            raise RuntimeError("telegram transport failure") from None
        if obj.get("ok") is not True:raise RuntimeError("telegram rejected request")
        return obj["result"]
    def reply(self, owner, text):
        self.call("sendMessage",{"chat_id":owner,"text":text,"disable_web_page_preview":True})

def credentials():
    d = {field: os.environ.pop(field, "") for field in FIELDS}
    if not all(d.values()):
        raise ValueError("Telegram credentials are missing")
    owner=int(d[FIELDS[1]])
    if owner<=0:raise ValueError("owner must be a private user ID")
    return Bot(d[FIELDS[0]]),owner

def run_browser(mode, **payload):
    data={"mode":mode,"state":str(STATE),**payload}
    try:
        p=subprocess.run(["node",str(ROOT/"browser.mjs")],input=json.dumps(data),text=True,capture_output=True,timeout=180)
        result=json.loads(p.stdout)
        if isinstance(result,dict):return result
    except Exception:pass
    # Timeout/crash may have happened after a save. Never retry automatically.
    return {"status":"uncertain" if mode=="save" else "runtime_error"}

def validated_config():
    storage.private_dir(STATE)
    p = storage.private_file(STATE / "config.json")
    d = json.loads(p.read_text())
    if not isinstance(d, dict) or set(d) != {"bot_username", "allowed_hosts"}:
        raise ValueError("unexpected configuration fields")
    if not isinstance(d.get("bot_username"),str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}bot",d["bot_username"],re.I):raise ValueError("bot identity missing")
    allowed=d.get("allowed_hosts")
    if not isinstance(allowed,list) or not allowed or any(not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}",str(h)) for h in allowed):
        raise ValueError("editorial host allowlist missing")
    if (len(allowed) > 256 or any(type(h) is not str or len(h) > 253 for h in allowed)
            or len(set(allowed)) != len(allowed)):
        raise ValueError("invalid or duplicate host")

    return d


def load_config():
    d = validated_config()
    allowed = d["allowed_hosts"]

    def readback(db):
        name = db.execute("SELECT bot_username FROM reader_settings WHERE id=1").fetchone()
        hosts = [row[0] for row in db.execute("SELECT hostname FROM reader_hosts ORDER BY position")]
        return {"bot_username": name[0] if name else None, "allowed_hosts": hosts}

    with closing(database(STATE / "jobs.sqlite3")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous = readback(db)
        if previous != d:
            if previous["bot_username"] or previous["allowed_hosts"]:
                storage.backup_current(db)
            db.execute("INSERT INTO reader_settings VALUES(1,?) ON CONFLICT(id) DO UPDATE "
                       "SET bot_username=excluded.bot_username", (d["bot_username"],))
            db.execute("DELETE FROM reader_hosts")
            db.executemany("INSERT INTO reader_hosts VALUES (?,?)", enumerate(allowed))
        current = readback(db)
        if current != d:
            raise RuntimeError("configuration verification failed")
        return current


def prepare(source):
    source = source.expanduser().resolve(strict=True)
    manifest = json.loads((source / "manifest.json").read_text())
    if manifest.get("name") != "Readwise Highlighter":
        raise ValueError("extension identity mismatch")
    storage.private_dir(STATE)
    storage.private_dir(STATE / "extensions")
    dest = STATE / "extensions" / "reader"
    if not dest.exists():
        shutil.copytree(source, dest)
    if not os.path.lexists(STATE / "config.json"):
        storage.write_private(STATE / "config.json", b'{"bot_username":"","allowed_hosts":[]}\n')
    return 0


def serve():
    try:
        cfg=load_config()
        if run_browser("status").get("status")!="connected":
            LOG.error("Reader extension not connected; explicit setup required");return 78
        bot,owner=credentials()
        me=bot.call("getMe")
        if me.get("username","").lower()!=cfg["bot_username"].lower():raise ValueError("bot identity mismatch")
    except Exception:
        LOG.error("Configuration or Telegram bot identity validation failed");return 78
    db = database(STATE / "jobs.sqlite3")
    bind_owner(db, owner)
    recover(db)
    LOG.info("started; authorized private owner and bot identity verified")
    while not STOP:
        if validated_config() != cfg:
            LOG.error("configuration changed, restart required")
            db.close()
            return 78
        row=claim(db)
        if row:
            jid,url=row
            if not canonical_url(url, set(cfg["allowed_hosts"])):
                complete(db, jid, {"status": "source_unavailable"})
                LOG.warning("pending item outside the current authorization")
                continue
            result=run_browser("save",url=url,allowedHosts=cfg["allowed_hosts"])
            status,link=complete(db,jid,result)
            LOG.info("finished job (%s)", status)
            text=("Salvato su Reader: "+link) if status=="saved" else ("Documento acquisito ma contenuto non integralmente verificato: "+link if status=="saved_partial" and link else f"Readwise Saver: esito {status}. Nessun nuovo tentativo automatico.")
            try:bot.reply(owner,text)
            except RuntimeError:LOG.warning("result notification not confirmed; no duplicate send")
            continue
        try:
            updates=bot.call("getUpdates",{"offset":offset(db),"timeout":35,"allowed_updates":["message"]},timeout=45)
            if validated_config() != cfg:
                db.close()
                return 78
            if ingest(db,updates,owner,set(cfg["allowed_hosts"])):
                try:bot.reply(owner,"Invia un solo URL HTTPS di un sito autorizzato.")
                except RuntimeError:LOG.warning("input notification not confirmed")
        except RuntimeError as e:
            LOG.warning("intake unavailable, pausing");time.sleep(15)
    db.close();return 0

def connect():
    if run_browser("connect").get("status") != "connected":
        raise ValueError("Reader extension connection was not established")
    print("Reader extension connected via native onboarding")
    return 0


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO,format="%(levelname)s %(message)s")
    p=argparse.ArgumentParser()
    p.add_argument("command",choices=["prepare","sync-config","connect","status","serve"])
    p.add_argument("--extension-dir", type=Path, help="directory containing the Reader extension manifest")
    a=p.parse_args()
    try:
        if a.command == "prepare":
            if a.extension_dir is None:
                p.error("prepare requires --extension-dir")
            return prepare(a.extension_dir)
        if a.extension_dir is not None:
            p.error("--extension-dir applies to prepare")
        if a.command=="sync-config":
            load_config()
            print("Local configuration verified")
            return 0
        if a.command=="status":
            status=run_browser("status")["status"];print(status);return 0 if status=="connected" else 78
        if a.command == "connect":
            return connect()
        def stop(*_):
            global STOP
            STOP=True
        signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
        return serve()
    except Exception:
        LOG.error("operation blocked or failed; no secret values logged");return 78

if __name__=="__main__":raise SystemExit(main())
