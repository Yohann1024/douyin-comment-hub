#!/usr/bin/env python3
"""抖音多账号评论管理 —— 本机网页服务。

只监听 127.0.0.1，靠 douyin-open-cli 调抖音开放接口。
每个账号一个登录目录 ~/.douyin-accounts/<key>（明文凭证）；key 为 default 时用钥匙串里的默认登录。
"""
import json
import os
import random
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
DATA = os.environ.get("HUB_DATA") or os.path.join(HERE, "data")
DB_PATH = os.path.join(DATA, "hub.db")
ACCOUNTS_ROOT = os.environ.get("HUB_ACCOUNTS_DIR") or os.path.expanduser("~/.douyin-accounts")
if os.name == "nt":  # Windows：CLI 默认装在 %LOCALAPPDATA%\\douyin-open-cli\\bin
    _DEFAULT_CLI = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "douyin-open-cli", "bin",
                                "douyin-open-cli.exe")
else:
    _DEFAULT_CLI = os.path.expanduser("~/.local/bin/douyin-open-cli")
CLI = os.environ.get("HUB_CLI") or _DEFAULT_CLI
HOST = "127.0.0.1"
PORT = int(os.environ.get("HUB_PORT", "8790"))
TOKEN = os.environ.get("HUB_TOKEN") or secrets.token_urlsafe(24)  # 集成时可用 HUB_TOKEN 固定令牌

CALL_GAP = 0.3          # 同一账号两次接口调用之间的间隔（秒）
MAX_COMMENT_PAGES = 30  # 每条作品每次同步最多翻几页评论（每页最多 50）
SYNC_WORKERS = 3        # 同时同步几个账号
AUTO_SYNC_MIN = int(os.environ.get("HUB_AUTO_SYNC_MIN", "15"))  # 自动同步间隔（分钟），0 关闭
KEY_RE = re.compile(r"^[^/\\.\x00][^/\\\x00]{0,63}$")


# ---------------------------------------------------------------- 数据库
_db_lock = threading.RLock()
_db = None


def db():
    global _db
    if _db is None:
        os.makedirs(DATA, exist_ok=True)
        _db = sqlite3.connect(DB_PATH, check_same_thread=False)
        _db.row_factory = sqlite3.Row
        _db.execute("PRAGMA journal_mode=WAL")
        _db.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts(
              key TEXT PRIMARY KEY, open_id TEXT, nickname TEXT, short_id TEXT, avatar TEXT,
              followers INTEGER, aweme_count INTEGER, status TEXT, expires_at TEXT,
              last_sync INTEGER, last_error TEXT, added_at INTEGER);
            CREATE TABLE IF NOT EXISTS works(
              account TEXT, id TEXT, kind TEXT, descr TEXT, cover TEXT, create_time INTEGER,
              comment_count INTEGER, seen_total INTEGER, filtered TEXT, updated_at INTEGER,
              PRIMARY KEY(account, id));
            CREATE TABLE IF NOT EXISTS comments(
              cid TEXT PRIMARY KEY, account TEXT, aweme_id TEXT, open_uid TEXT, nickname TEXT,
              avatar TEXT, text TEXT, create_time INTEGER, digg INTEGER, is_own INTEGER,
              owner_replied INTEGER, reply_preview TEXT, fetched_at INTEGER,
              handled INTEGER DEFAULT 0, handled_at INTEGER, my_reply TEXT, my_reply_at INTEGER);
            CREATE INDEX IF NOT EXISTS ix_c_acc ON comments(account, create_time);
            CREATE INDEX IF NOT EXISTS ix_c_time ON comments(create_time);
            CREATE TABLE IF NOT EXISTS chat(
              id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT, text TEXT, account TEXT, status TEXT, ts INTEGER, task_id INTEGER);
            CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS rules(
              id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, enabled INTEGER, accounts TEXT, match TEXT, patterns TEXT,
              action TEXT, templates TEXT, pos INTEGER, hits INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS auto_log(
              id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, account TEXT, cid TEXT, aweme_id TEXT, open_uid TEXT,
              nickname TEXT, text TEXT, rule_id INTEGER, rule_name TEXT, action TEXT, reply TEXT, status TEXT, error TEXT);
            CREATE TABLE IF NOT EXISTS cache(k TEXT PRIMARY KEY, v TEXT, ts INTEGER);
            CREATE TABLE IF NOT EXISTS publishes(
              id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT, file_name TEXT, file_path TEXT, cover_path TEXT,
              text TEXT, private_status INTEGER, download_type INTEGER, cover_tsp REAL, status TEXT,
              video_id TEXT, image_id TEXT, item_id TEXT, error TEXT, created_at INTEGER, updated_at INTEGER);
            """
        )
        have = {r[1] for r in _db.execute("PRAGMA table_info(works)")}
        for col in ("digg", "share", "collect"):
            if col not in have:
                _db.execute(f"ALTER TABLE works ADD COLUMN {col} INTEGER")
        if "auto_state" not in {r[1] for r in _db.execute("PRAGMA table_info(comments)")}:
            _db.execute("ALTER TABLE comments ADD COLUMN auto_state TEXT")
        _db.commit()
    return _db


def q(sql, args=(), one=False):
    with _db_lock:
        cur = db().execute(sql, args)
        rows = cur.fetchall()
        db().commit()
    rows = [dict(r) for r in rows]
    return (rows[0] if rows else None) if one else rows


# ---------------------------------------------------------------- CLI 调用
class CliError(Exception):
    def __init__(self, code, message, raw=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.raw = raw


def account_dir(key):
    return os.path.join(ACCOUNTS_ROOT, key)


AUTH_CODES = ("AUTH_REQUIRED", "AUTH_REFRESH_FAILED")
RETRY_CODES = ("REQUEST_TIMEOUT", "REQUEST_CANCELED", "NETWORK_ERROR", "TIMEOUT", "BAD_OUTPUT")


def read_cli(key, *args):
    """只读调用：网络超时之类的临时错误重试两次。写操作不要用它。"""
    for attempt in range(3):
        try:
            return run_cli(key, *args)
        except CliError as e:
            if e.code not in RETRY_CODES and "timed out" not in e.message or attempt == 2:
                raise
            time.sleep(2 + attempt * 3)


def run_cli(key, *args, timeout=90):
    env = dict(os.environ)
    if key == "default":
        env.pop("DOUYIN_OPEN_CLI_AUTH_DIR", None)
    else:
        env["DOUYIN_OPEN_CLI_AUTH_DIR"] = account_dir(key)
    try:
        p = subprocess.run([CLI, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CliError("TIMEOUT", "命令超时")
    try:
        j = json.loads(p.stdout)
    except ValueError:
        raise CliError("BAD_OUTPUT", (p.stdout or p.stderr or "无输出")[:300])
    if not j.get("ok"):
        e = j.get("error") or {}
        raise CliError(e.get("code") or "ERROR", e.get("message") or "未知错误", j)
    return j


def payload(j):
    d = j.get("data") or {}
    if isinstance(d.get("result"), dict):
        d = d["result"]
    inner = d.get("data")
    return inner if isinstance(inner, dict) else d


def first_url(obj, *keys):
    for k in keys:
        if isinstance(obj, dict) and isinstance(obj.get(k), list) and obj[k]:
            return obj[k][0]
    return ""


# ---------------------------------------------------------------- 账号
def list_account_keys():
    keys = ["default"]
    if os.path.isdir(ACCOUNTS_ROOT):
        for n in sorted(os.listdir(ACCOUNTS_ROOT)):
            if os.path.isdir(account_dir(n)) and not n.startswith("."):
                keys.append(n)
    return keys


def notify(title, msg):
    """系统通知：目前只有 macOS；其他系统靠网页里的提示。失败不影响主流程。"""
    if sys.platform != "darwin":
        return
    try:
        subprocess.run(["osascript", "-e", "display notification %s with title %s sound name \"Glass\"" % (
            json.dumps(msg, ensure_ascii=False), json.dumps(title, ensure_ascii=False))], timeout=10, capture_output=True)
    except Exception:
        pass


def mark_auth_error(key, e):
    """续期失败分两种：凭证失效要重新扫码；临时失败（网络等）稍后自动重试。"""
    prev = (q("SELECT status, nickname, open_id FROM accounts WHERE key=?", (key,), one=True) or {})
    status = "need_login" if e.code == "AUTH_REQUIRED" else "refresh_failed"
    if not prev.get("open_id"):
        status = "pending_login"  # 从没登录成功过（扫码没完成），不算掉线
    q("INSERT INTO accounts(key,status,last_error,added_at) VALUES(?,?,?,?) "
      "ON CONFLICT(key) DO UPDATE SET status=excluded.status, last_error=excluded.last_error",
      (key, status, e.message[:300], int(time.time())))
    if status == "need_login" and prev.get("status") != "need_login":
        notify("抖音评论管理", f"「{prev.get('nickname') or key}」登录失效了，打开网页重新扫码")


def refresh_profile(key):
    """读账号资料。先直接调业务接口：令牌过期时 CLI 会在这一步自动续期。"""
    try:
        u = payload(read_cli(key, "user", "profile")).get("UserInfo") or {}
    except CliError as e:
        if e.code in AUTH_CODES:
            mark_auth_error(key, e)
        raise
    st = payload(read_cli(key, "auth", "status"))  # 续期后再读，拿到新的到期时间
    q("""INSERT INTO accounts(key,open_id,nickname,short_id,avatar,followers,aweme_count,status,expires_at,added_at)
         VALUES(?,?,?,?,?,?,?,?,?,?)
         ON CONFLICT(key) DO UPDATE SET open_id=excluded.open_id,nickname=excluded.nickname,short_id=excluded.short_id,
           avatar=excluded.avatar,followers=excluded.followers,aweme_count=excluded.aweme_count,status=excluded.status,
           expires_at=excluded.expires_at,
           last_error=CASE WHEN accounts.status IN ('need_login','refresh_failed','unknown') THEN NULL ELSE accounts.last_error END""",
      (key, u.get("OpenUid") or st.get("open_id"), u.get("Nickname"), str(u.get("ShortId") or ""),
       first_url(u.get("AvatarThumb") or {}, "url_list"), u.get("FollowerCount"), u.get("AwemeCount"),
       "ok", st.get("expires_at"), int(time.time())))
    return u


def _expires_in(row):
    try:
        from datetime import datetime
        return datetime.fromisoformat(row["expires_at"]).timestamp() - time.time()
    except Exception:
        return None


def keepalive_once():
    """令牌 30 分钟内到期（或已过期）就主动调一次接口让 CLI 续期。"""
    for r in q("SELECT * FROM accounts"):
        k = r["key"]
        if k not in list_account_keys() or r["status"] == "need_login" or (SYNC_STATE.get(k) or {}).get("running"):
            continue
        left = _expires_in(r)
        if left is not None and left > 30 * 60 and r["status"] == "ok":
            continue
        try:
            refresh_profile(k)
        except CliError:
            pass


def registered_accounts():
    # 扫码开始时就会创建目录，只有成功读取过账号资料的记录才算已添加。
    known = {r["key"]: r for r in q("SELECT * FROM accounts WHERE open_id <> '' OR status = 'ok'")}
    return [known[k] for k in list_account_keys() if k in known]


def accounts_view():
    pend = {r["account"]: r["n"] for r in q(
        "SELECT account, COUNT(*) n FROM comments WHERE is_own=0 AND handled=0 AND owner_replied=0 GROUP BY account")}
    accounts = registered_accounts()
    for account in accounts:
        key = account["key"]
        account["pending"] = pend.get(key, 0)
        account["sync"] = SYNC_STATE.get(key)
    return accounts


# ---------------------------------------------------------------- 登录（网页扫码）
LOGIN = {}  # key -> {"qr": path, "new": bool, "expires_at": str}
_login_lock = threading.Lock()


def login_start(key=None):
    new = False
    if not key:
        key = time.strftime("acct-%Y%m%d-%H%M%S")
        new = True
    if key != "default" and not KEY_RE.match(key):
        raise CliError("BAD_KEY", "账号目录名不合法")
    if key != "default":
        os.makedirs(ACCOUNTS_ROOT, mode=0o700, exist_ok=True)
        os.makedirs(account_dir(key), mode=0o700, exist_ok=True)
        os.chmod(account_dir(key), 0o700)
    args = ["auth", "login", "--begin"]
    if not new:
        args.append("--force")  # 重新登录：放弃旧授权，换手机当前登录的号
    d = payload(run_cli(key, *args))
    with _login_lock:
        LOGIN[key] = {"qr": d.get("qr_image_path"), "new": new, "expires_at": d.get("expires_at")}
    return {"key": key, "status": d.get("status"), "expires_at": d.get("expires_at"),
            "has_qr": bool(d.get("qr_image_path"))}


def login_complete(key):
    d = payload(run_cli(key, "auth", "login", "--complete"))
    if d.get("status") != "success":
        return {"status": d.get("status") or "pending", "retry_after": d.get("retry_after_seconds") or 2}
    u = refresh_profile(key) or {}
    oid = u.get("OpenUid")
    dup = q("SELECT key,nickname FROM accounts WHERE open_id=? AND key<>?", (oid, key), one=True) if oid else None
    info = LOGIN.pop(key, {}) if key in LOGIN else {}
    if dup:
        # 扫到了已登录的号：撤掉这次新建的目录，避免同一个号出现两次
        if info.get("new") and key != "default":
            try:
                run_cli(key, "auth", "logout")
            except CliError:
                pass
            shutil.rmtree(account_dir(key), ignore_errors=True)
            q("DELETE FROM accounts WHERE key=?", (key,))
        return {"status": "duplicate", "nickname": dup["nickname"],
                "message": f"扫到的是已登录的「{dup['nickname']}」。请在手机抖音里切换到要加的号再扫。"}
    return {"status": "success", "key": key, "nickname": u.get("Nickname")}


def login_cancel(key):
    info = LOGIN.pop(key, None)
    if info and info.get("new") and key != "default":
        row = q("SELECT open_id FROM accounts WHERE key=?", (key,), one=True)
        if not (row and row.get("open_id")):
            shutil.rmtree(account_dir(key), ignore_errors=True)
            q("DELETE FROM accounts WHERE key=?", (key,))


def remove_account(key):
    if key == "default":
        raise CliError("BAD_KEY", "默认账号在钥匙串里，不能在这里移除")
    if not KEY_RE.match(key) or not os.path.isdir(account_dir(key)):
        raise CliError("BAD_KEY", "没有这个账号")
    try:
        run_cli(key, "auth", "logout")
    except CliError:
        pass
    shutil.rmtree(account_dir(key), ignore_errors=True)
    for t in ("accounts WHERE key=?", "works WHERE account=?", "comments WHERE account=?"):
        q("DELETE FROM " + t, (key,))


# ---------------------------------------------------------------- 同步
SYNC_STATE = {}
_pool = ThreadPoolExecutor(max_workers=SYNC_WORKERS)


def _set(key, **kw):
    s = SYNC_STATE.setdefault(key, {})
    s.update(kw)


def sync_account(key, full=False):
    _set(key, running=True, step="资料", done=0, total=0, error=None, new=0, started=int(time.time()))
    try:
        u = refresh_profile(key)
        owner = u.get("OpenUid")
        works = fetch_works(key)
        _set(key, step="评论", total=len(works))
        new, failed = 0, 0
        for i, w in enumerate(works):
            _set(key, done=i)
            try:
                new += sync_work_comments(key, owner, w, full)
            except CliError as e:
                if e.code in AUTH_CODES:
                    raise
                failed += 1  # 单条作品失败不拖垮整个号，下次同步会再试
        _set(key, step="自动回复")
        run_auto(key)
        err = f"{failed} 条作品的评论没拉成功，下次同步会重试" if failed else None
        q("UPDATE accounts SET last_sync=?, last_error=?, status='ok' WHERE key=?", (int(time.time()), err, key))
        _set(key, running=False, step="完成", done=len(works), new=new, failed=failed, error=err,
             finished=int(time.time()))
    except CliError as e:
        if e.code in AUTH_CODES:
            mark_auth_error(key, e)
            msg = "登录失效，需要重新扫码" if e.code == "AUTH_REQUIRED" else "续期暂时失败，稍后自动重试"
        else:
            msg = e.message[:300]
            q("UPDATE accounts SET last_error=?, status='error' WHERE key=?", (msg, key))
        _set(key, running=False, step="出错", error=msg)
    except Exception as e:  # 不让单个账号的异常拖垮服务
        q("UPDATE accounts SET last_error=? WHERE key=?", (str(e)[:300], key))
        _set(key, running=False, step="出错", error=str(e)[:300])


def stats(it):
    s = it.get("StatisticsInfo") or {}
    return dict(comment_count=s.get("CommentCountI64"), digg=s.get("DiggCountI64"),
                share=s.get("ShareCountI64"), collect=s.get("CollectCount"))


def fetch_works(key):
    now_ms = int(time.time() * 1000)
    cur = now_ms
    found = {}
    for _ in range(60):
        d = payload(read_cli(key, "video", "list", "--count", "30", "--max-time", str(cur)))
        for a in d.get("AwemeList") or []:
            it = a.get("ItemInfo") or {}
            b = it.get("BaseInfo") or {}
            wid = str(b.get("Id"))
            url = (it.get("ShareInfo") or {}).get("Url", "")
            found[wid] = dict(id=wid, kind="note" if "/note/" in url or it.get("Images") else "video",
                              descr=b.get("Desc") or b.get("ItemTitle") or "",
                              cover=first_url(((it.get("VideoInfo") or {}).get("Cover") or {}), "UrlList"),
                              create_time=b.get("CreateTime"),
                              filtered=None, **stats(it))
        for wid in d.get("ItemIds") or []:
            found.setdefault(str(wid), dict(id=str(wid), kind=None, descr=None, cover=None,
                                            create_time=int(wid) >> 32, filtered="unpacked", **stats({})))
        for wid, why in (d.get("FilterReason") or {}).items():
            found.setdefault(str(wid), dict(id=str(wid), kind=None, descr=None, cover=None,
                                            create_time=int(wid) >> 32, filtered=why, **stats({})))
        nxt = d.get("Cursor")
        time.sleep(CALL_GAP)
        if not d.get("HasMore") or not nxt or nxt >= cur:
            break
        cur = nxt
    # 列表没给详情的，用 video get 补一下（隐私过滤的号可能补不到）
    missing = [w for w in found.values() if w["descr"] is None]
    for i in range(0, len(missing), 20):
        batch = missing[i:i + 20]
        try:
            d = payload(read_cli(key, "video", "get", "--data",
                                json.dumps({"VideoIds": [int(w["id"]) for w in batch], "PackLevel": 3})))
        except CliError:
            break
        for wid, v in (d.get("VideoInfo") or {}).items():
            it = v.get("ItemInfo") or {}
            b = it.get("BaseInfo") or {}
            w = found.get(str(wid))
            if not w:
                continue
            url = (it.get("ShareInfo") or {}).get("Url", "")
            w.update(kind="note" if "/note/" in url or it.get("Images") else "video",
                     descr=b.get("Desc") or "", create_time=b.get("CreateTime") or w["create_time"],
                     cover=first_url(((it.get("VideoInfo") or {}).get("Cover") or {}), "UrlList"),
                     filtered=None, **stats(it))
        time.sleep(CALL_GAP)
    t = int(time.time())
    for w in found.values():
        q("""INSERT INTO works(account,id,kind,descr,cover,create_time,comment_count,digg,share,collect,filtered,updated_at)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
             ON CONFLICT(account,id) DO UPDATE SET kind=COALESCE(excluded.kind,kind),
               descr=COALESCE(excluded.descr,descr), cover=COALESCE(excluded.cover,cover),
               create_time=excluded.create_time, comment_count=excluded.comment_count,
               digg=excluded.digg, share=excluded.share, collect=excluded.collect,
               filtered=excluded.filtered, updated_at=excluded.updated_at""",
          (key, w["id"], w["kind"], w["descr"], w["cover"], w["create_time"], w["comment_count"],
           w["digg"], w["share"], w["collect"], w["filtered"], t))
    rows = q("SELECT * FROM works WHERE account=? ORDER BY create_time DESC", (key,))
    live = set(found)
    return [r for r in rows if r["id"] in live]


def sync_work_comments(key, owner, w, full):
    cc, seen = w.get("comment_count"), w.get("seen_total")
    if not full and cc is not None and (cc == 0 or cc == seen):
        return 0
    new = 0
    tok = "0"
    total = None
    for page in range(MAX_COMMENT_PAGES):
        d = payload(read_cli(key, "comment", "list", "--video-id", w["id"], "--page-size", "50", "--page-token", tok))
        time.sleep(CALL_GAP)
        if total is None:
            total = d.get("total")
            if page == 0 and not full and cc is None and total == seen:
                break
        for c in d.get("comments") or []:
            new += upsert_comment(key, owner, w["id"], c)
        tok = str(d.get("cursor") or "")
        if not d.get("has_more") or not tok:
            break
    q("UPDATE works SET seen_total=? WHERE account=? AND id=?", (total if total is not None else cc, key, w["id"]))
    return new


def upsert_comment(key, owner, wid, c):
    u = c.get("user") or {}
    rc = c.get("reply_comment") or []
    prev = [{"nickname": (r.get("user") or {}).get("nickname"), "text": r.get("text"),
             "own": (r.get("user") or {}).get("open_uid") == owner, "time": r.get("create_time")} for r in rc]
    owner_replied = 1 if any(p["own"] for p in prev) else 0
    existed = q("SELECT 1 x FROM comments WHERE cid=?", (c["cid"],), one=True)
    q("""INSERT INTO comments(cid,account,aweme_id,open_uid,nickname,avatar,text,create_time,digg,is_own,
           owner_replied,reply_preview,fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
         ON CONFLICT(cid) DO UPDATE SET nickname=excluded.nickname, avatar=excluded.avatar, text=excluded.text,
           digg=excluded.digg, reply_preview=excluded.reply_preview, fetched_at=excluded.fetched_at,
           owner_replied=MAX(comments.owner_replied, excluded.owner_replied)""",
      (c["cid"], key, wid, u.get("open_uid"), u.get("nickname"), first_url(u.get("avatar_thumb") or {}, "url_list"),
       c.get("text") or "", c.get("create_time"), c.get("digg_count") or 0, 1 if u.get("open_uid") == owner else 0,
       owner_replied, json.dumps(prev, ensure_ascii=False), int(time.time())))
    return 0 if existed else 1


def start_sync(keys=None, full=False):
    eligible = [r["key"] for r in registered_accounts() if r["status"] != "need_login"]
    if keys is not None:
        eligible = [key for key in eligible if key in keys]
    started = []
    for k in eligible:
        if (SYNC_STATE.get(k) or {}).get("running"):
            continue
        _set(k, running=True, step="排队", done=0, total=0, error=None)
        _pool.submit(sync_account, k, full)
        started.append(k)
    return started


# ---------------------------------------------------------------- 评论查询 / 回复
def _filters(qs, with_status=True):
    own_ok = (qs.get("include_own") or ["0"])[0] == "1" and (qs.get("status") or ["pending"])[0] != "pending"
    where, args = (["1=1"] if own_ok else ["c.is_own=0"]), []
    accts = [a for a in qs.get("account", []) if a]
    if accts:
        where.append("c.account IN (%s)" % ",".join("?" * len(accts)))
        args += accts
    aw = (qs.get("aweme_id") or [""])[0]
    if aw:
        where.append("c.aweme_id=?")
        args.append(aw)
    status = (qs.get("status") or ["pending"])[0] if with_status else "all"
    if status == "pending":
        where.append("c.handled=0 AND c.owner_replied=0")
    elif status == "done":
        where.append("(c.handled=1 OR c.owner_replied=1)")
    kw = (qs.get("q") or [""])[0].strip()
    if kw:
        where.append("(c.text LIKE ? OR c.nickname LIKE ? OR w.descr LIKE ?)")
        args += [f"%{kw}%"] * 3
    base = f"""FROM comments c LEFT JOIN works w ON w.account=c.account AND w.id=c.aweme_id
               WHERE {' AND '.join(where)}"""
    return base, args


def _counts(qs):
    qs = {k: v for k, v in qs.items() if k != "include_own"}
    base, args = _filters(qs, with_status=False)
    rows = q(f"""SELECT CASE WHEN c.handled=0 AND c.owner_replied=0 THEN 'pending' ELSE 'done' END s,
                 COUNT(*) n {base} GROUP BY s""", args)
    return {r["s"]: r["n"] for r in rows}


def list_comments(qs):
    base, args = _filters(qs)
    limit = min(int((qs.get("limit") or ["50"])[0]), 200)
    offset = int((qs.get("offset") or ["0"])[0])
    total = q("SELECT COUNT(*) n " + base, args, one=True)["n"]
    order = "c.digg DESC, c.create_time DESC" if (qs.get("sort") or [""])[0] == "hot" else "c.create_time DESC"
    rows = q(f"SELECT c.* {base} ORDER BY {order} LIMIT ? OFFSET ?", args + [limit, offset])
    for r in rows:
        r["reply_preview"] = json.loads(r["reply_preview"] or "[]")
    return {"total": total, "items": rows, "counts": _counts(qs)}


def list_groups(qs):
    """按作品分组：作品按「最新一条符合条件的评论」倒序，每组先带最新几条评论。"""
    base, args = _filters(qs)
    limit = min(int((qs.get("limit") or ["10"])[0]), 50)
    offset = int((qs.get("offset") or ["0"])[0])
    per = min(int((qs.get("per") or ["5"])[0]), 50)
    total = q(f"SELECT COUNT(*) n FROM (SELECT 1 {base} GROUP BY c.account, c.aweme_id)", args, one=True)["n"]
    groups = q(f"""SELECT c.account, c.aweme_id, MAX(c.create_time) latest, COUNT(*) n {base}
                   GROUP BY c.account, c.aweme_id ORDER BY latest DESC LIMIT ? OFFSET ?""", args + [limit, offset])
    out = []
    for g in groups:
        w = q("SELECT * FROM works WHERE account=? AND id=?", (g["account"], g["aweme_id"]), one=True) or \
            {"account": g["account"], "id": g["aweme_id"]}
        sub = dict(qs)
        sub["account"], sub["aweme_id"], sub["limit"], sub["offset"] = [g["account"]], [g["aweme_id"]], [str(per)], ["0"]
        b2, a2 = _filters(sub)
        items = q(f"SELECT c.* {b2} ORDER BY c.create_time DESC LIMIT ?", a2 + [per])
        for r in items:
            r["reply_preview"] = json.loads(r["reply_preview"] or "[]")
        out.append({"account": g["account"], "work": w, "total": g["n"], "latest": g["latest"], "items": items})
    return {"total": total, "groups": out, "counts": _counts(qs)}


def _write_unknown(e):
    if e.code == "WRITE_OUTCOME_UNKNOWN":
        return CliError(e.code, "不确定是否发出去了。先别重发，稍后刷新这条评论核对。")
    return e


def _check_text(text):
    if not text:
        raise CliError("EMPTY", "内容不能为空")
    if len(text) > 500:
        raise CliError("TOO_LONG", "内容太长了（最多 500 字）")


def send_reply(body):
    """回复一级评论；带 reply_to 时回复楼中楼里的某条回复。"""
    key, wid, cid = body.get("account"), str(body.get("aweme_id")), str(body.get("cid"))
    text = (body.get("text") or "").strip()
    reply_to = str(body.get("reply_to") or "")
    row = q("SELECT * FROM comments WHERE cid=? AND account=? AND aweme_id=?", (cid, key, wid), one=True)
    if not row:
        raise CliError("NOT_FOUND", "本地没有这条评论，先同步一下")
    _check_text(text)
    if reply_to and not reply_to.isdigit():
        raise CliError("BAD_REQUEST", "回复对象不对")
    try:
        if reply_to:
            data = '{"ItemId":%s,"ReplyId":%s,"ReplyToReplyId":%s,"Text":%s}' % (
                int(wid), int(cid), int(reply_to), json.dumps(text, ensure_ascii=False))
            j = run_cli(key, "comment", "reply", "--data", data, "--yes")
        else:
            j = run_cli(key, "comment", "reply", "--video-id", wid, "--comment-id", cid, "--text", text, "--yes")
    except CliError as e:
        raise _write_unknown(e)
    q("UPDATE comments SET owner_replied=1, my_reply=?, my_reply_at=? WHERE cid=?", (text, int(time.time()), cid))
    cache_drop(f"replies?%cid={cid}%")
    cache_drop(f"history?%account={urllib.parse.quote(key)}%kind=comment%")
    c = payload(j).get("Comment") or {}
    return {"ok": True, "reply_id": str(c.get("Id") or ""), "status": c.get("Status")}


def create_comment(body):
    """以作者身份在自己的作品下发一级评论。"""
    key, wid = body.get("account"), str(body.get("aweme_id"))
    text = (body.get("text") or "").strip()
    if not q("SELECT 1 x FROM works WHERE account=? AND id=?", (key, wid), one=True):
        raise CliError("NOT_FOUND", "本地没有这条作品，先同步一下")
    _check_text(text)
    try:
        j = run_cli(key, "comment", "create", "--video-id", wid, "--text", text, "--yes")
    except CliError as e:
        raise _write_unknown(e)
    c = payload(j).get("Comment") or {}
    cid = str(c.get("Id") or "")
    if cid:
        acc = q("SELECT open_id,nickname,avatar FROM accounts WHERE key=?", (key,), one=True) or {}
        q("""INSERT OR IGNORE INTO comments(cid,account,aweme_id,open_uid,nickname,avatar,text,create_time,digg,
               is_own,owner_replied,reply_preview,fetched_at) VALUES(?,?,?,?,?,?,?,?,0,1,0,'[]',?)""",
          (cid, key, wid, acc.get("open_id"), acc.get("nickname"), acc.get("avatar"), text, int(time.time()),
           int(time.time())))
    return {"ok": True, "cid": cid, "status": c.get("Status")}


def list_replies(qs):
    key, wid, cid = qs["account"][0], qs["aweme_id"][0], qs["cid"][0]
    tok = (qs.get("cursor") or ["0"])[0]
    d = payload(read_cli(key, "comment", "reply-list", "--video-id", wid, "--comment-id", cid,
                         "--page-size", "50", "--page-token", tok))
    acc = q("SELECT open_id FROM accounts WHERE key=?", (key,), one=True) or {}
    raw = d.get("comments") or []
    names = {r.get("cid"): (r.get("user") or {}).get("nickname") for r in raw}
    out = []
    for r in raw:
        u = r.get("user") or {}
        to = str(r.get("reply_to_reply_id") or "0")
        out.append({"cid": r.get("cid"), "nickname": u.get("nickname"), "avatar": first_url(u.get("avatar_thumb") or {}, "url_list"),
                    "text": r.get("text"), "time": r.get("create_time"), "digg": r.get("digg_count") or 0,
                    "own": u.get("open_uid") == acc.get("open_id"),
                    "reply_to": to if to != "0" else None, "reply_to_name": names.get(to) if to != "0" else None})
    if any(x["own"] for x in out):
        q("UPDATE comments SET owner_replied=1 WHERE cid=?", (cid,))
    return {"items": out, "total": d.get("total"), "has_more": bool(d.get("has_more")), "cursor": str(d.get("cursor") or "")}


def list_works(qs):
    """中栏作品列表：带本地评论数和待处理数。"""
    where, args = ["1=1"], []
    accts = [a for a in qs.get("account", []) if a]
    if accts:
        where.append("w.account IN (%s)" % ",".join("?" * len(accts)))
        args += accts
    kw = (qs.get("q") or [""])[0].strip()
    if kw:
        where.append("""(w.descr LIKE ? OR EXISTS(SELECT 1 FROM comments c WHERE c.account=w.account
                        AND c.aweme_id=w.id AND (c.text LIKE ? OR c.nickname LIKE ?)))""")
        args += [f"%{kw}%"] * 3
    status = (qs.get("status") or ["pending"])[0]
    limit = min(int((qs.get("limit") or ["30"])[0]), 100)
    offset = int((qs.get("offset") or ["0"])[0])
    pend = """(SELECT COUNT(*) FROM comments c WHERE c.account=w.account AND c.aweme_id=w.id AND c.is_own=0
               AND c.handled=0 AND c.owner_replied=0)"""
    last_p = """(SELECT MAX(create_time) FROM comments c WHERE c.account=w.account AND c.aweme_id=w.id AND c.is_own=0
               AND c.handled=0 AND c.owner_replied=0)"""
    last_c = "(SELECT MAX(create_time) FROM comments c WHERE c.account=w.account AND c.aweme_id=w.id AND c.is_own=0)"
    having = f"AND {pend} > 0" if status == "pending" else ""
    order = "last_p DESC" if status == "pending" else "COALESCE(last_c, w.create_time) DESC"
    sql = f"FROM works w WHERE {' AND '.join(where)} {having}"
    total = q("SELECT COUNT(*) n " + sql, args, one=True)["n"]
    rows = q(f"SELECT w.*, {pend} pending, {last_p} last_p, {last_c} last_c {sql} ORDER BY {order} LIMIT ? OFFSET ?",
             args + [limit, offset])
    return {"total": total, "items": rows, "counts": _counts(qs)}


def avatar_state(key):
    try:
        prof = payload(read_cli(key, "avatar", "profile", "get"))
        exists = True
    except CliError as e:
        if "record not found" in e.message:
            return {"exists": False, "biz": []}
        raise
    biz = payload(read_cli(key, "avatar", "biz", "list"))
    return {"exists": exists, "profile": prof.get("OnlineProfile") or "", "biz": biz.get("BizIdList") or [],
            "external": biz.get("ExternalBizIdList") or []}


AVATAR_BIZ = {"comment": "评论", "format": "AI 聊天", "im_doppe_single_chat": "私聊"}


def avatar_toggle(body):
    key, biz, on = body.get("account"), body.get("biz"), bool(body.get("on"))
    if biz not in AVATAR_BIZ:
        raise CliError("BAD_REQUEST", "没有这个场景")
    try:
        if on:
            run_cli(key, "avatar", "biz", "activate", "--biz-id", biz, "--yes")
        else:
            run_cli(key, "avatar", "biz", "close", "--biz-id", biz, "--yes")
    except CliError as e:
        if e.code != "WRITE_OUTCOME_UNKNOWN":
            raise
    cache_drop(f"avatar?account={urllib.parse.quote(key)}%")
    st = avatar_state(key)  # 以查询结果为准
    if (biz in st["biz"]) != on:
        raise CliError("UNCONFIRMED", f"暂时无法确认「{AVATAR_BIZ[biz]}」是否已{'开通' if on else '关闭'}，稍后再看一下")
    return st


def set_handled(body):
    cids = [str(c) for c in body.get("cids") or []][:500]
    h = 1 if body.get("handled", True) else 0
    for c in cids:
        q("UPDATE comments SET handled=?, handled_at=? WHERE cid=?", (h, int(time.time()) if h else None, c))
    return {"ok": True, "n": len(cids)}


# ---------------------------------------------------------------- 通用：作品卡片
def find_key(obj, key):
    """在嵌套结构里找第一个名为 key 的值（CLI 各接口包装层不一样）。"""
    if isinstance(obj, dict):
        if key in obj and obj[key] not in (None, ""):
            return obj[key]
        for v in obj.values():
            r = find_key(v, key)
            if r not in (None, ""):
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, key)
            if r not in (None, ""):
                return r
    return None


def card_from_item(entry, at_ms=None):
    it = entry.get("ItemInfo") or {}
    b = it.get("BaseInfo") or {}
    s = it.get("StatisticsInfo") or {}
    wid = str(b.get("Id"))
    url = (it.get("ShareInfo") or {}).get("Url", "")
    kind = "note" if "/note/" in url or it.get("Images") else "video"
    author = ""
    for k, v in (entry.get("RelatedUserInfo") or {}).items():
        nm = ((v or {}).get("BaseInfo") or {}).get("Nickname")
        if nm and (k.startswith(wid + ".") or not author):
            author = nm
    cover = first_url(((it.get("VideoInfo") or {}).get("Cover") or {}), "UrlList")
    if not cover and it.get("Images"):
        cover = first_url(it["Images"][0], "UrlList")
    images = [u for u in (first_url(x, "UrlList") for x in (it.get("Images") or [])) if u]
    return {"id": wid, "kind": kind, "title": b.get("Desc") or b.get("ItemTitle") or "", "cover": cover, "images": images,
            "author": author, "time": b.get("CreateTime"), "at": int(at_ms / 1000) if at_ms else None,
            "digg": s.get("DiggCountI64"), "comment": s.get("CommentCountI64"), "share": s.get("ShareCountI64"),
            "collect": s.get("CollectCount"), "link": f"https://www.douyin.com/{kind}/{wid}"}


def _arg(qs, k, default=""):
    return (qs.get(k) or [default])[0]


def _int(v, default=0, lo=None, hi=None):
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def _need_account(qs):
    key = _arg(qs, "account")
    if key not in list_account_keys():
        raise CliError("BAD_REQUEST", "没有这个账号")
    return key


def work_images(qs):
    """图文作品的图片：内嵌播放器不支持图文，用作品详情接口取图片地址。"""
    key = _need_account(qs)
    wid = _arg(qs, "id")
    if not wid.isdigit():
        raise CliError("BAD_REQUEST", "作品 ID 不对")
    d = payload(read_cli(key, "video", "get", "--data", '{"VideoIds":[%d],"PackLevel":3}' % int(wid)))
    v = (d.get("VideoInfo") or {}).get(wid) or next(iter((d.get("VideoInfo") or {}).values()), None)
    if not v:
        return {"images": [], "reason": "这条作品的详情拿不到（可能被隐私设置隐藏了）"}
    card = card_from_item(v)
    return {"images": card["images"], "title": card["title"]}


# ---------------------------------------------------------------- 搜索
def search(qs):
    key = _need_account(qs)
    kind = _arg(qs, "type", "video")
    kw = _arg(qs, "keyword").strip()
    if not kw:
        raise CliError("EMPTY", "输入要搜的内容")
    sub = {"all": "all", "video": "video", "image": "image-text", "users": "users"}.get(kind)
    if not sub:
        raise CliError("BAD_REQUEST", "不支持的搜索类型")
    args = ["search", sub, "--keyword", kw, "--count", "10"]  # 图文搜索每页最多 10
    cur, sid = _arg(qs, "cursor"), _arg(qs, "search_id")
    if cur and cur != "0":
        args += ["--cursor", str(_int(cur)), "--search-id", sid]
    if kind in ("all", "video", "image"):
        args += ["--sort-type", str(_int(_arg(qs, "sort", "0"), 0, 0, 2))]
    if kind in ("all", "video"):
        args += ["--publish-time", str(_int(_arg(qs, "publish_time", "0"), 0, 0, 180))]
    if kind == "all" and _arg(qs, "duration") in ("0", "1~5", "5~10000"):
        args += ["--duration", _arg(qs, "duration")]
    d = payload(read_cli(key, *args))
    items = []
    if kind == "all":
        for r in d.get("result") or []:
            a = r.get("aweme_info")
            if not a:
                continue
            st = a.get("statistics") or {}
            au = a.get("author") or {}
            wid = str(a.get("aweme_id"))
            items.append({"id": wid, "kind": "video", "title": a.get("desc") or "",
                          "cover": first_url((a.get("video") or {}).get("cover") or {}, "url_list"),
                          "author": au.get("nickname"), "author_avatar": first_url(au.get("avatar_thumb") or {}, "url_list"),
                          "time": a.get("create_time"), "digg": st.get("digg_count"), "comment": st.get("comment_count"),
                          "share": st.get("share_count"), "collect": st.get("collect_count"),
                          "link": f"https://www.douyin.com/video/{wid}"})
    elif kind == "video":
        for v in d.get("video_list") or []:
            st = v.get("statistics") or {}
            wid = str(v.get("item_id"))
            items.append({"id": wid, "kind": "video", "title": v.get("title") or "", "cover": v.get("cover"),
                          "author": v.get("nickname"), "author_avatar": v.get("avatar"), "time": v.get("create_time"),
                          "duration": v.get("duration"), "digg": st.get("digg_count"), "comment": st.get("comment_count"),
                          "share": st.get("share_count"), "collect": st.get("collect_count"),
                          "link": f"https://www.douyin.com/video/{wid}"})
    elif kind == "image":
        for v in d.get("data") or []:
            wid = str(v.get("item_id"))
            items.append({"id": wid, "kind": "note", "title": v.get("title") or "",
                          "cover": first_url(v.get("cover") or {}, "url_list"), "author": v.get("nickname"),
                          "link": f"https://www.douyin.com/note/{wid}"})
    else:
        for u in d.get("result") or []:
            label = ""
            try:
                label = json.loads(u.get("account_cert_info") or "{}").get("label_text") or ""
            except ValueError:
                pass
            items.append({"nickname": u.get("nickname"), "avatar": first_url(u.get("avatar_thumb") or {}, "url_list"),
                          "followers": u.get("follower_count"), "following": u.get("following_count"),
                          "signature": u.get("signature") or "", "verify": u.get("custom_verify") or label,
                          "live": bool(u.get("live_status"))})
    return {"items": items, "has_more": bool(d.get("has_more")), "cursor": str(d.get("cursor") or ""),
            "search_id": d.get("search_id") or sid}


# ---------------------------------------------------------------- 我的：喜欢 / 收藏 / 关注 / 互关
def mine(qs):
    key = _need_account(qs)
    kind = _arg(qs, "kind", "likes")
    cur = _arg(qs, "cursor")
    if kind in ("likes", "favorites"):
        args = ["user", kind, "--count", "30"] + (["--max-time", str(_int(cur))] if cur else [])
        d = payload(read_cli(key, *args))
        tmap = d.get("ItemTimeMap") or {}
        items = [card_from_item(e, tmap.get(str(((e.get("ItemInfo") or {}).get("BaseInfo") or {}).get("Id"))))
                 for e in (d.get("AwemeList") or d.get("Items") or [])]
        hidden = max(0, len(d.get("ItemIds") or []) - len(items))
        return {"items": items, "hidden": hidden, "has_more": bool(d.get("HasMore")), "cursor": str(d.get("Cursor") or "")}
    if kind == "following":
        args = ["user", "following", "--count", "30"] + (["--max-time", str(_int(cur))] if cur else [])
        d = payload(read_cli(key, *args))
        times = d.get("CreateTimeList") or []
        items = []
        for i, u in enumerate(d.get("Users") or []):
            b = ((u.get("UserInfo") or {}).get("BaseInfo")) or {}
            items.append({"nickname": b.get("Nickname"), "signature": b.get("Signature") or "",
                          "short_id": b.get("ShortId"), "unique_id": b.get("UniqueId"),
                          "followed_at": times[i] if i < len(times) else None})
        return {"items": items, "has_more": bool(d.get("HasMore")), "cursor": str(d.get("Cursor") or "")}
    if kind == "mutuals":
        off = _int(cur, 0, 0)
        d = payload(read_cli(key, "user", "mutuals", "--count", "50", "--offset", str(off)))
        raw = d.get("list") or []
        items = []
        for u in raw:
            if not u:
                continue
            items.append({"nickname": u.get("nickname"), "avatar": u.get("avatar"), "signature": u.get("signature") or ""})
        return {"items": items, "hidden": len(raw) - len(items), "total": d.get("total"),
                "has_more": bool(d.get("has_more")), "cursor": str(off + len(raw))}
    raise CliError("BAD_REQUEST", "不支持的类型")


# ---------------------------------------------------------------- 历史
def history(qs):
    key = _need_account(qs)
    kind = _arg(qs, "kind", "video")
    cur = _arg(qs, "cursor")
    if kind == "video":
        d = payload(read_cli(key, "history", "video", "--count", "30", *(["--max-time", str(_int(cur))] if cur else [])))
        dmap = d.get("ItemDateMap") or {}
        items = [card_from_item(e, dmap.get(str(((e.get("ItemInfo") or {}).get("BaseInfo") or {}).get("Id"))))
                 for e in d.get("AwemeList") or []]
        return {"items": items, "has_more": bool(d.get("HasMore")), "cursor": str(d.get("Cursor") or "")}
    if kind == "live":
        d = payload(read_cli(key, "history", "live", "--count", "20", "--cursor", str(_int(cur))))
        items = [{"id": r.get("Id"), "owner": r.get("OwnerNickName"), "avatar": r.get("OwnerAvatar"),
                  "status": r.get("Status"), "viewers": r.get("TotalUserCntStr"), "start": r.get("StartTime"),
                  "end": r.get("EndTime"), "watched": int((r.get("LatestWatchTimeUs") or 0) / 1_000_000) or None}
                 for r in d.get("RoomInfo") or []]
        return {"items": items, "has_more": bool(d.get("HasMore")), "cursor": str(d.get("Cursor") or "")}
    days = _int(_arg(qs, "days", "30"), 30, 1, 365)
    end = _int(cur) if cur else int(time.time())
    start = int(time.time()) - days * 86400
    if end <= start:
        return {"items": [], "has_more": False, "cursor": ""}
    if kind == "comment":
        d = payload(read_cli(key, "history", "comment", "--count", "30", "--start-time", str(start), "--end-time", str(end)))
        items = [{"cid": c.get("cid"), "aweme_id": c.get("aweme_id"), "text": c.get("text"), "time": c.get("create_time"),
                  "digg": c.get("digg_count"), "replies": c.get("reply_comment_total"),
                  "is_reply": str(c.get("reply_id") or "0") != "0",
                  "link": f"https://www.douyin.com/video/{c.get('aweme_id')}"} for c in d.get("comments") or []]
        nxt = d.get("cursor")
        return {"items": items, "has_more": bool(d.get("has_more")) and bool(nxt) and nxt < end, "cursor": str(nxt or "")}
    if kind == "search":
        d = payload(read_cli(key, "history", "search", "--count", "50", "--start-time", str(start), "--end-time", str(end)))
        words = []
        for u in d.get("user_history_words") or []:
            for w in u.get("history_words") or []:
                words.append({"time": w.get("search_time_sec"), "source": w.get("source"),
                              "type": w.get("content_type"), "query": w.get("query") or None})
        last = min((w["time"] for w in words if w["time"]), default=None)
        return {"items": words, "encrypted": True, "has_more": bool(d.get("has_more")) and bool(last),
                "cursor": str(last or "")}
    raise CliError("BAD_REQUEST", "不支持的类型")


# ---------------------------------------------------------------- 发作品
UPLOADS = os.path.join(DATA, "uploads")
MAX_UPLOAD = 4 * 1024 ** 3
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv", ".flv", ".3gp", ".mpeg", ".mpg"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".heic"}
_pub_pool = ThreadPoolExecutor(max_workers=1)  # 一次只传一个，避免同时占满带宽


def save_upload(handler):
    """接收浏览器直接 PUT 过来的文件（不走 multipart），存到 data/uploads。"""
    n = int(handler.headers.get("Content-Length") or 0)
    name = urllib.parse.unquote(handler.headers.get("X-Filename") or "file")
    ext = os.path.splitext(name)[1].lower()
    kind = handler.headers.get("X-Kind") or "video"
    if kind == "video" and ext not in VIDEO_EXT:
        raise CliError("BAD_FILE", "请选视频文件（mp4、mov 等）")
    if kind == "cover" and ext not in IMAGE_EXT:
        raise CliError("BAD_FILE", "封面请选图片文件")
    if n <= 0 or n > MAX_UPLOAD:
        raise CliError("BAD_FILE", "文件为空或超过 4GB")
    os.makedirs(UPLOADS, mode=0o700, exist_ok=True)
    uid = secrets.token_hex(8) + ext
    path = os.path.join(UPLOADS, uid)
    left = n
    with open(path, "wb") as f:
        while left > 0:
            chunk = handler.rfile.read(min(left, 1 << 20))
            if not chunk:
                break
            f.write(chunk)
            left -= len(chunk)
    if left:
        os.remove(path)
        raise CliError("BAD_FILE", "上传中断了，再试一次")
    return {"upload_id": uid, "name": name, "size": n}


def _upload_path(uid):
    if not uid or "/" in uid or uid.startswith(".") or not os.path.isfile(os.path.join(UPLOADS, uid)):
        return None
    return os.path.join(UPLOADS, uid)


def publish_submit(b):
    accounts = [k for k in (b.get("accounts") or []) if k in list_account_keys()]
    if not accounts:
        raise CliError("BAD_REQUEST", "选一个要发布的账号")
    vpath = _upload_path(b.get("upload_id"))
    if not vpath:
        raise CliError("BAD_FILE", "视频文件不见了，重新选一下")
    cpath = _upload_path(b.get("cover_upload_id")) if b.get("cover_upload_id") else None
    text = (b.get("text") or "").strip()
    if not text:
        raise CliError("EMPTY", "写个标题")
    if len(text) > 1000:
        raise CliError("TOO_LONG", "标题最多 1000 字")
    priv = _int(b.get("private_status"), 0, 0, 2)
    dl = 1 if b.get("no_download") else 0
    tsp = b.get("cover_tsp")
    tsp = float(tsp) if tsp not in (None, "") and not cpath else None
    ids = []
    for k in accounts:
        q("""INSERT INTO publishes(account,file_name,file_path,cover_path,text,private_status,download_type,cover_tsp,
               status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
          (k, b.get("file_name") or os.path.basename(vpath), vpath, cpath, text, priv, dl, tsp, "排队中",
           int(time.time()), int(time.time())))
        rid = q("SELECT MAX(id) id FROM publishes", one=True)["id"]
        ids.append(rid)
        _pub_pool.submit(run_publish, rid)
    return {"ids": ids}


def _pub_set(rid, **kw):
    kw["updated_at"] = int(time.time())
    q("UPDATE publishes SET " + ",".join(f"{k}=?" for k in kw) + " WHERE id=?", list(kw.values()) + [rid])


def run_publish(rid):
    r = q("SELECT * FROM publishes WHERE id=?", (rid,), one=True)
    if not r:
        return
    key = r["account"]
    try:
        vid = r["video_id"]
        if not vid:
            _pub_set(rid, status="上传视频中")
            j = run_cli(key, "video", "upload", "--file", r["file_path"], "--yes", timeout=3600)
            vid = find_key(payload(j), "video_id") or find_key(j, "video_id")
            if not vid:
                raise CliError("WRITE_OUTCOME_UNKNOWN", "上传返回里没有找到视频 ID")
            _pub_set(rid, video_id=str(vid))
        img = r["image_id"]
        if r["cover_path"] and not img:
            _pub_set(rid, status="上传封面中")
            j = run_cli(key, "video", "upload-image", "--file", r["cover_path"], "--yes", timeout=600)
            img = find_key(payload(j), "image_id") or find_key(j, "image_id")
            if not img:
                raise CliError("WRITE_OUTCOME_UNKNOWN", "封面上传返回里没有找到图片 ID")
            _pub_set(rid, image_id=str(img))
        _pub_set(rid, status="投稿中")
        data = {"video_id": str(vid), "text": r["text"], "private_status": r["private_status"],
                "download_type": r["download_type"]}
        if img:
            data["custom_cover_image_url"] = str(img)
        elif r["cover_tsp"] is not None:
            data["cover_tsp"] = r["cover_tsp"]
        j = run_cli(key, "video", "publish", "--data", json.dumps(data, ensure_ascii=False), "--yes", timeout=300)
        item = find_key(payload(j), "item_id") or find_key(j, "item_id")
        _pub_set(rid, status="已提交", item_id=str(item or ""), error=None)
        _cleanup_upload(r["file_path"])
        if r["cover_path"]:
            _cleanup_upload(r["cover_path"])
    except CliError as e:
        unknown = e.code in ("WRITE_OUTCOME_UNKNOWN", "TIMEOUT") or "timed out" in e.message
        _pub_set(rid, status="结果不确定" if unknown else "失败",
                 error=("不确定是否成功了，先去作品列表核对，别直接重发。" if unknown else "") + e.message[:300])
    except Exception as e:
        _pub_set(rid, status="失败", error=str(e)[:300])


def _cleanup_upload(path):
    if not path:
        return
    busy = q("SELECT 1 x FROM publishes WHERE (file_path=? OR cover_path=?) AND status NOT IN ('已提交')", (path, path), one=True)
    if not busy:
        try:
            os.remove(path)
        except OSError:
            pass


def publish_list(qs):
    rows = q("SELECT * FROM publishes ORDER BY id DESC LIMIT 50")
    for r in rows:
        r.pop("file_path", None)
        r["has_cover"] = bool(r.pop("cover_path", None))
        if (r.get("item_id") or "").isdigit():  # 投稿接口可能返回加密 ID，那种没法直接拼链接
            r["link"] = f"https://www.douyin.com/video/{r['item_id']}"
    return {"items": rows}


def publish_retry(b):
    rid = _int(b.get("id"))
    r = q("SELECT * FROM publishes WHERE id=?", (rid,), one=True)
    if not r or r["status"] != "失败":
        raise CliError("BAD_REQUEST", "只有明确失败的才能重试；结果不确定的请先去作品列表核对")
    if not r["video_id"] and not os.path.isfile(r["file_path"] or ""):
        raise CliError("BAD_FILE", "视频文件已经清理掉了，重新发一次吧")
    _pub_set(rid, status="排队中", error=None)
    _pub_pool.submit(run_publish, rid)
    return {"ok": True}


# ---------------------------------------------------------------- 自动回复规则
# 规则从上到下匹配，命中第一条就停：action=reply 用模板回复，action=skip 不回复并标为已处理。
# 只处理总开关打开之后发的新评论；每号每小时有上限；同一个人 24 小时内只自动回一次。
def get_setting(k, default=""):
    r = q("SELECT v FROM settings WHERE k=?", (k,), one=True)
    return r["v"] if r else default


def set_setting(k, v):
    q("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


PRESET_RULES = [
    ("广告、引流不回复", "keywords", ["加微信", "加v", "vx", "私我", "代理", "兼职", "刷单"], "skip", []),
    ("问价格 / 怎么买", "keywords", ["多少钱", "价格", "怎么买", "链接", "哪里买"], "reply", ["{昵称} 你好，详情已经放在主页啦，可以去看看～", "感谢关注！购买方式在主页，有问题随时问我"]),
    ("夸奖 / 支持", "keywords", ["好看", "喜欢", "厉害", "太棒", "支持", "学到了"], "reply", ["谢谢喜欢 ❤️", "感谢支持，会继续更新的！", "谢谢 {昵称}～"]),
]


def _rule_row(r):
    r["accounts"] = json.loads(r["accounts"] or "[]")
    r["patterns"] = json.loads(r["patterns"] or "[]")
    r["templates"] = json.loads(r["templates"] or "[]")
    return r


def list_rules():
    if get_setting("auto_seeded") != "1":
        for i, (name, match, pats, action, tpls) in enumerate(PRESET_RULES):
            q("INSERT INTO rules(name,enabled,accounts,match,patterns,action,templates,pos,hits) VALUES(?,?,?,?,?,?,?,?,0)",
              (name, 0, "[]", match, json.dumps(pats, ensure_ascii=False), action, json.dumps(tpls, ensure_ascii=False), i))
        set_setting("auto_seeded", "1")
    return [_rule_row(r) for r in q("SELECT * FROM rules ORDER BY pos, id")]


def rule_matches(rule, text):
    t = (text or "").lower()
    if rule["match"] == "any":
        return True
    if rule["match"] == "regex":
        for p in rule["patterns"]:
            try:
                if re.search(p, text or "", re.I):
                    return True
            except re.error:
                pass
        return False
    return any(p.strip() and p.strip().lower() in t for p in rule["patterns"])


def pick_rule(account, text, rules=None, only_enabled=True):
    for r in rules if rules is not None else list_rules():
        if only_enabled and not r["enabled"]:
            continue
        if r["accounts"] and account not in r["accounts"]:
            continue
        if rule_matches(r, text):
            return r
    return None


def render_template(rule, nickname):
    if not rule["templates"]:
        return ""
    return random.choice(rule["templates"]).replace("{昵称}", nickname or "").strip()[:500]


def auto_state():
    return {"enabled": get_setting("auto_enabled") == "1", "since": _int(get_setting("auto_since"), 0),
            "hourly_cap": _int(get_setting("auto_hourly_cap", "20"), 20, 1, 200), "rules": list_rules(),
            "log": q("SELECT * FROM auto_log ORDER BY id DESC LIMIT 100")}


def auto_settings(b):
    if "enabled" in b:
        on = bool(b["enabled"])
        if on and get_setting("auto_enabled") != "1":
            set_setting("auto_since", int(time.time()))  # 只处理从现在起的新评论
        set_setting("auto_enabled", "1" if on else "0")
    if "hourly_cap" in b:
        set_setting("auto_hourly_cap", _int(b["hourly_cap"], 20, 1, 200))
    return auto_state()


def auto_rule_save(b):
    name = (b.get("name") or "").strip()[:40] or "未命名规则"
    match = b.get("match") if b.get("match") in ("any", "keywords", "regex") else "keywords"
    action = b.get("action") if b.get("action") in ("reply", "skip") else "reply"
    pats = [str(p).strip()[:100] for p in (b.get("patterns") or []) if str(p).strip()][:50]
    tpls = [str(t).strip()[:500] for t in (b.get("templates") or []) if str(t).strip()][:20]
    accts = [a for a in (b.get("accounts") or []) if a in list_account_keys()]
    if match != "any" and not pats:
        raise CliError("BAD_REQUEST", "至少填一个关键词")
    if match == "regex":
        for p in pats:
            try:
                re.compile(p)
            except re.error as e:
                raise CliError("BAD_REQUEST", f"正则写错了：{p}（{e}）")
    if action == "reply" and not tpls:
        raise CliError("BAD_REQUEST", "至少写一条回复模板")
    vals = (name, 1 if b.get("enabled") else 0, json.dumps(accts, ensure_ascii=False), match,
            json.dumps(pats, ensure_ascii=False), action, json.dumps(tpls, ensure_ascii=False))
    if b.get("id"):
        q("UPDATE rules SET name=?,enabled=?,accounts=?,match=?,patterns=?,action=?,templates=? WHERE id=?", vals + (_int(b["id"]),))
    else:
        pos = (q("SELECT COALESCE(MAX(pos),-1)+1 p FROM rules", one=True) or {"p": 0})["p"]
        q("INSERT INTO rules(name,enabled,accounts,match,patterns,action,templates,pos,hits) VALUES(?,?,?,?,?,?,?,?,0)", vals + (pos,))
    return auto_state()


def auto_rule_delete(b):
    q("DELETE FROM rules WHERE id=?", (_int(b.get("id")),))
    return auto_state()


def auto_rule_move(b):
    rules = list_rules()
    ids = [r["id"] for r in rules]
    rid, d = _int(b.get("id")), (-1 if b.get("dir") == "up" else 1)
    if rid in ids:
        i = ids.index(rid)
        j = i + d
        if 0 <= j < len(ids):
            ids[i], ids[j] = ids[j], ids[i]
            for pos, x in enumerate(ids):
                q("UPDATE rules SET pos=? WHERE id=?", (pos, x))
    return auto_state()


def auto_test(b):
    text = b.get("text") or ""
    r = pick_rule(b.get("account") or "default", text, only_enabled=not b.get("include_disabled"))
    if not r:
        return {"rule": None}
    return {"rule": {"id": r["id"], "name": r["name"], "action": r["action"], "enabled": r["enabled"]},
            "reply": render_template(r, b.get("nickname") or "小明") if r["action"] == "reply" else ""}


def _auto_log(key, c, rule, action, reply, status, error=None):
    q("""INSERT INTO auto_log(ts,account,cid,aweme_id,open_uid,nickname,text,rule_id,rule_name,action,reply,status,error)
         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (int(time.time()), key, c["cid"], c["aweme_id"], c["open_uid"], c["nickname"], c["text"], rule["id"], rule["name"],
       action, reply, status, error))


def run_auto(key):
    """同步完一个号之后跑：对开关打开之后的新评论套规则。返回 (回复数, 跳过数)。"""
    if get_setting("auto_enabled") != "1":
        return 0, 0
    since = _int(get_setting("auto_since"), int(time.time()))
    cap = _int(get_setting("auto_hourly_cap", "20"), 20, 1, 200)
    rules = [r for r in list_rules() if r["enabled"]]
    if not rules:
        return 0, 0
    rows = q("""SELECT * FROM comments WHERE account=? AND is_own=0 AND handled=0 AND owner_replied=0
                AND auto_state IS NULL AND create_time>=? ORDER BY create_time""", (key, since))
    sent = skipped = 0
    for c in rows:
        rule = pick_rule(key, c["text"], rules)
        if not rule:
            continue
        if rule["action"] == "skip":
            q("UPDATE comments SET handled=1, handled_at=?, auto_state='skipped' WHERE cid=?", (int(time.time()), c["cid"]))
            q("UPDATE rules SET hits=hits+1 WHERE id=?", (rule["id"],))
            _auto_log(key, c, rule, "skip", "", "ok")
            skipped += 1
            continue
        hour = q("SELECT COUNT(*) n FROM auto_log WHERE account=? AND action='reply' AND status IN ('ok','unknown') AND ts>?",
                 (key, int(time.time()) - 3600), one=True)["n"]
        if hour >= cap:
            break  # 这小时到上限了，剩下的下次同步再说
        if c["open_uid"] and q("""SELECT 1 x FROM auto_log WHERE account=? AND open_uid=? AND action='reply'
                                  AND status IN ('ok','unknown') AND ts>?""", (key, c["open_uid"], int(time.time()) - 86400), one=True):
            q("UPDATE comments SET auto_state='dup' WHERE cid=?", (c["cid"],))  # 24 小时内回过这个人，留给人工
            continue
        text = render_template(rule, c["nickname"])
        if not text:
            continue
        try:
            run_cli(key, "comment", "reply", "--video-id", c["aweme_id"], "--comment-id", c["cid"], "--text", text, "--yes")
            q("UPDATE comments SET owner_replied=1, my_reply=?, my_reply_at=?, auto_state='replied' WHERE cid=?",
              (text, int(time.time()), c["cid"]))
            q("UPDATE rules SET hits=hits+1 WHERE id=?", (rule["id"],))
            _auto_log(key, c, rule, "reply", text, "ok")
            sent += 1
        except CliError as e:
            unknown = e.code in ("WRITE_OUTCOME_UNKNOWN", "TIMEOUT") or "timed out" in e.message
            q("UPDATE comments SET auto_state=? WHERE cid=?", ("unknown" if unknown else "failed", c["cid"]))  # 不自动重试
            _auto_log(key, c, rule, "reply", text, "unknown" if unknown else "failed", e.message[:300])
            if e.code in AUTH_CODES:
                raise
        time.sleep(random.uniform(3, 8) if CALL_GAP else 0)
    return sent, skipped


# ---------------------------------------------------------------- AI 代办（聊天框 + agent 领任务）
# 这里没有内置大模型。用户在网页里写任务；用户自己的 agent（WorkBuddy、Claude Code 等）
# 通过 /api/agent/next 领任务，用本服务的其他接口干活，再用 /api/agent/reply 把结果写回来。
AGENT = {"seen": 0, "name": ""}


def chat_state(qs=None):
    msgs = q("SELECT * FROM chat ORDER BY id DESC LIMIT 200")[::-1]
    return {"messages": msgs, "agent_online": time.time() - AGENT["seen"] < 45, "agent_name": AGENT["name"]}


def chat_send(b):
    text = (b.get("text") or "").strip()
    if not text:
        raise CliError("EMPTY", "写点内容")
    acc = b.get("account") if b.get("account") in list_account_keys() else None
    q("INSERT INTO chat(role,text,account,status,ts) VALUES('user',?,?,'pending',?)", (text[:4000], acc, int(time.time())))
    return chat_state()


def chat_clear(b):
    q("DELETE FROM chat")
    return chat_state()


def agent_next(qs):
    """agent 领下一条代办。wait=秒数 时长轮询，最多等 25 秒。"""
    AGENT["name"] = _arg(qs, "agent")[:40] or AGENT["name"]
    deadline = time.time() + _int(_arg(qs, "wait", "0"), 0, 0, 25)
    while True:
        AGENT["seen"] = time.time()
        row = q("SELECT * FROM chat WHERE role='user' AND status='pending' ORDER BY id LIMIT 1", one=True)
        if row:
            q("UPDATE chat SET status='running' WHERE id=?", (row["id"],))
            accts = [{"key": a["key"], "nickname": a.get("nickname"), "status": a.get("status"), "pending": a.get("pending")}
                     for a in accounts_view()]
            history = q("SELECT id,role,text,ts FROM chat WHERE id<? ORDER BY id DESC LIMIT 10", (row["id"],))[::-1]
            return {"task": {"id": row["id"], "text": row["text"], "account": row["account"], "ts": row["ts"]},
                    "history": history, "accounts": accts}
        if time.time() >= deadline:
            return {"task": None}
        time.sleep(1)


def agent_reply(b):
    AGENT["seen"] = time.time()
    tid = _int(b.get("id"))
    text = (b.get("text") or "").strip()
    task = q("SELECT * FROM chat WHERE id=? AND role='user'", (tid,), one=True)
    if not task:
        raise CliError("NOT_FOUND", "没有这条代办")
    if not text:
        raise CliError("EMPTY", "回复不能为空")
    done = b.get("done", True)
    q("INSERT INTO chat(role,text,account,status,ts,task_id) VALUES('agent',?,?,?,?,?)",
      (text[:60000], task["account"], "done" if done else "progress", int(time.time()), tid))
    if done:
        q("UPDATE chat SET status=? WHERE id=?", ("failed" if b.get("failed") else "done", tid))
    return {"ok": True}


# ---------------------------------------------------------------- 缓存
# 抖音接口一次 1~3 秒。读接口结果存在 SQLite：没过期直接返回；过期了也先返回旧的，
# 后台悄悄刷新（stale-while-revalidate），下次再点就是新的。重启不丢。
CACHE_TTL = {"history": 300, "mine": 300, "search": 600, "images": 86400, "avatar": 120, "replies": 120}
CACHE_MAX_STALE = 7 * 86400
_inflight = set()
_inflight_lock = threading.Lock()
_bg_pool = ThreadPoolExecutor(max_workers=2)  # 后台刷新 / 预取，限制并发免得被限流


def _cache_key(name, qs):
    items = sorted((k, v) for k, vs in qs.items() if k not in ("refresh", "_") for v in vs)
    return name + "?" + urllib.parse.urlencode(items)


def _cache_store(k, data):
    q("INSERT INTO cache(k,v,ts) VALUES(?,?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v, ts=excluded.ts",
      (k, json.dumps(data, ensure_ascii=False), int(time.time())))


def _bg_refresh(k, fn, qs):
    with _inflight_lock:
        if k in _inflight:
            return
        _inflight.add(k)

    def job():
        try:
            _cache_store(k, fn(qs))
        except Exception:
            pass
        finally:
            with _inflight_lock:
                _inflight.discard(k)
    _bg_pool.submit(job)


def cached(name, qs, fn):
    qs = {k: v for k, v in qs.items() if k not in ("_",)}
    force = _arg(qs, "refresh") == "1"
    qs.pop("refresh", None)
    k = _cache_key(name, qs)
    row = None if force else q("SELECT v, ts FROM cache WHERE k=?", (k,), one=True)
    now = int(time.time())
    if row:
        age = now - row["ts"]
        if age < CACHE_MAX_STALE:
            data = json.loads(row["v"])
            stale = age >= CACHE_TTL.get(name, 300)
            if stale:
                _bg_refresh(k, fn, qs)
            data["_cached_at"], data["_stale"] = row["ts"], stale
            return data
    data = fn(qs)
    _cache_store(k, data)
    data["_cached_at"], data["_stale"] = now, False
    return data


def prefetch(name, fn, account, kinds):
    """打开某一页时，把同页其他分类的第一页提前拉好。"""
    for kind in kinds:
        qs = {"account": [account], "kind": [kind]}
        k = _cache_key(name, qs)
        row = q("SELECT ts FROM cache WHERE k=?", (k,), one=True)
        if not row or time.time() - row["ts"] >= CACHE_TTL[name]:
            _bg_refresh(k, fn, qs)


def warm_cache():
    """给每个在线账号预热「我的」「历史」各分类第一页，点开就不用等。"""
    for r in q("SELECT key FROM accounts WHERE status='ok'"):
        if r["key"] in list_account_keys():
            prefetch("history", history, r["key"], ["video", "live", "comment", "search"])
            prefetch("mine", mine, r["key"], ["likes", "favorites", "following", "mutuals"])


def cache_drop(prefix_like):
    q("DELETE FROM cache WHERE k LIKE ?", (prefix_like,))


# ---------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    server_version = "dy-comment-hub"

    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % a))

    def _host_ok(self):
        h = (self.headers.get("Host") or "").lower()
        return h in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _auth(self):
        if not self._host_ok():
            self._send(403, {"error": "bad host"})
            return False
        if not secrets.compare_digest(self.headers.get("X-Hub-Token") or "", TOKEN):
            self._send(403, {"error": "bad token"})
            return False
        return True

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise CliError("TOO_LARGE", "请求太大")
        return json.loads(self.rfile.read(n) or b"{}")

    def _err(self, e):
        code = 409 if e.code in ("AUTH_REQUIRED", "AUTH_REFRESH_FAILED") else 400
        self._send(code, {"error": e.code, "message": e.message})

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            if not self._host_ok():
                return self._send(403, {"error": "bad host"})
            html = open(os.path.join(STATIC, "index.html"), encoding="utf-8").read().replace("__HUB_TOKEN__", TOKEN)
            return self._send(200, html.encode(), "text/html; charset=utf-8")
        if u.path.startswith("/static/"):
            name = os.path.basename(u.path)
            p = os.path.join(STATIC, name)
            if not os.path.isfile(p):
                return self._send(404, {"error": "not found"})
            ctype = {"js": "text/javascript", "css": "text/css", "svg": "image/svg+xml"}.get(name.rsplit(".", 1)[-1], "application/octet-stream")
            return self._send(200, open(p, "rb").read(), ctype + "; charset=utf-8")
        if u.path == "/api/login/qr":
            # 二维码图片：<img> 带不了请求头，用 URL 参数里的 token
            if not self._host_ok() or not secrets.compare_digest((qs.get("t") or [""])[0], TOKEN):
                return self._send(403, {"error": "bad token"})
            info = LOGIN.get((qs.get("key") or [""])[0])
            if not info or not info.get("qr") or not os.path.isfile(info["qr"]):
                return self._send(404, {"error": "二维码已失效"})
            return self._send(200, open(info["qr"], "rb").read(), "image/png")
        if not self._auth():
            return
        try:
            if u.path == "/api/accounts":
                return self._send(200, {"accounts": accounts_view()})
            if u.path == "/api/comments":
                return self._send(200, list_comments(qs))
            if u.path == "/api/groups":
                return self._send(200, list_groups(qs))
            if u.path == "/api/images":
                return self._send(200, cached("images", qs, work_images))
            if u.path == "/api/search":
                return self._send(200, cached("search", qs, search))
            if u.path == "/api/mine":
                data = cached("mine", qs, mine)
                if not _arg(qs, "cursor"):
                    prefetch("mine", mine, _arg(qs, "account"), ["likes", "favorites", "following", "mutuals"])
                return self._send(200, data)
            if u.path == "/api/history":
                data = cached("history", qs, history)
                if not _arg(qs, "cursor"):
                    prefetch("history", history, _arg(qs, "account"), ["video", "live", "comment", "search"])
                return self._send(200, data)
            if u.path == "/api/chat":
                return self._send(200, chat_state())
            if u.path == "/api/agent/next":
                return self._send(200, agent_next(qs))
            if u.path == "/api/auto":
                return self._send(200, auto_state())
            if u.path == "/api/publish/list":
                return self._send(200, publish_list(qs))
            if u.path == "/api/works":
                return self._send(200, list_works(qs))
            if u.path == "/api/avatar":
                return self._send(200, cached("avatar", qs, lambda x: avatar_state(_need_account(x))))
            if u.path == "/api/replies":
                return self._send(200, cached("replies", qs, list_replies))
            return self._send(404, {"error": "not found"})
        except CliError as e:
            return self._err(e)

    def do_POST(self):
        if not self._auth():
            return
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/publish/file":  # 原始文件流，不是 JSON
            try:
                return self._send(200, save_upload(self))
            except CliError as e:
                return self._err(e)
        try:
            b = self._body()
            if u.path == "/api/publish/submit":
                return self._send(200, publish_submit(b))
            if u.path == "/api/chat":
                return self._send(200, chat_send(b))
            if u.path == "/api/chat/clear":
                return self._send(200, chat_clear(b))
            if u.path == "/api/agent/reply":
                return self._send(200, agent_reply(b))
            if u.path == "/api/auto/settings":
                return self._send(200, auto_settings(b))
            if u.path == "/api/auto/rule":
                return self._send(200, auto_rule_save(b))
            if u.path == "/api/auto/rule/delete":
                return self._send(200, auto_rule_delete(b))
            if u.path == "/api/auto/rule/move":
                return self._send(200, auto_rule_move(b))
            if u.path == "/api/auto/test":
                return self._send(200, auto_test(b))
            if u.path == "/api/publish/retry":
                return self._send(200, publish_retry(b))
            if u.path == "/api/sync":
                return self._send(200, {"started": start_sync(b.get("accounts") or None, bool(b.get("full")))})
            if u.path == "/api/login/start":
                return self._send(200, login_start(b.get("key")))
            if u.path == "/api/login/complete":
                return self._send(200, login_complete(b["key"]))
            if u.path == "/api/login/cancel":
                login_cancel(b["key"])
                return self._send(200, {"ok": True})
            if u.path == "/api/accounts/remove":
                remove_account(b["key"])
                return self._send(200, {"ok": True})
            if u.path == "/api/reply":
                return self._send(200, send_reply(b))
            if u.path == "/api/comment":
                return self._send(200, create_comment(b))
            if u.path == "/api/avatar/biz":
                return self._send(200, avatar_toggle(b))
            if u.path == "/api/handled":
                return self._send(200, set_handled(b))
            return self._send(404, {"error": "not found"})
        except CliError as e:
            return self._err(e)
        except (ValueError, KeyError) as e:
            return self._send(400, {"error": "BAD_REQUEST", "message": str(e)})


def main():
    if not os.path.exists(CLI):
        sys.exit(f"找不到 {CLI}，先安装抖音开放 CLI")
    db()

    def warm():  # 启动时读一遍各账号资料和登录状态，不拉评论
        # 网页「添加账号」扫码没完成就关掉或重启时会留下空目录：从没登录成功过、超过 15 分钟的清掉
        for k in list_account_keys():
            if not k.startswith("acct-"):
                continue
            row = q("SELECT open_id FROM accounts WHERE key=?", (k,), one=True) or {}
            if not row.get("open_id") and time.time() - os.path.getmtime(account_dir(k)) > 15 * 60:
                try:
                    if not payload(run_cli(k, "auth", "status")).get("logged_in"):
                        shutil.rmtree(account_dir(k), ignore_errors=True)
                        q("DELETE FROM accounts WHERE key=?", (k,))
                except CliError:
                    pass
        for k in list_account_keys():
            try:
                refresh_profile(k)
            except CliError as e:
                if e.code not in AUTH_CODES:
                    q("INSERT INTO accounts(key,status,last_error,added_at) VALUES(?,?,?,?) "
                      "ON CONFLICT(key) DO UPDATE SET last_error=excluded.last_error",
                      (k, "unknown", e.message[:300], int(time.time())))
    threading.Thread(target=warm, daemon=True).start()
    q("UPDATE publishes SET status='结果不确定', error='服务重启时这条还没跑完，先去作品列表核对' "
      "WHERE status IN ('排队中','上传视频中','上传封面中','投稿中')")

    def auto_sync():  # 定时增量同步，只拉评论数有变化的作品
        while AUTO_SYNC_MIN > 0:
            time.sleep(AUTO_SYNC_MIN * 60)
            start_sync()
    threading.Thread(target=auto_sync, daemon=True).start()

    def keepalive():  # 每 10 分钟检查令牌，快到期就提前续期；和自动同步无关
        time.sleep(3)
        warm_cache()
        while True:
            time.sleep(10 * 60)
            keepalive_once()
            warm_cache()
    threading.Thread(target=keepalive, daemon=True).start()
    q("UPDATE chat SET status='pending' WHERE role='user' AND status='running'")  # 上次没做完的代办重新排队
    try:  # 把令牌写到数据目录，本机 agent（scripts/hub.py）不用配置就能连
        tf = os.path.join(DATA, "token")
        with open(os.open(tf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(TOKEN)
    except OSError:
        pass
    srv = ThreadingHTTPServer((HOST, PORT), H)
    print(f"抖音评论管理已启动：http://{HOST}:{PORT}/", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
