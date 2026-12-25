import gzip
import os
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
import config

DB_PATH = config.DB_PATH


@contextmanager
def get_conn():
    """Контекстный менеджер SQLite с WAL, busy_timeout и гарантированным закрытием."""
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Инициализация таблиц, безопасные миграции и индексы."""
    with get_conn() as conn:
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS sent_videos (
                video_id TEXT PRIMARY KEY,
                account_url TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS tiktok_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT UNIQUE NOT NULL,
                full_scraped INTEGER DEFAULT 0
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS failed_videos (
                video_id TEXT PRIMARY KEY,
                fail_count INTEGER DEFAULT 1,
                last_fail_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS account_failures (
                url TEXT PRIMARY KEY,
                consecutive_fails INTEGER DEFAULT 0,
                notified INTEGER DEFAULT 0,
                last_fail_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_notified_at TEXT,
                last_error TEXT,
                muted_until TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS channel_posts (
                video_id TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                video_url TEXT NOT NULL,
                posted_at TEXT NOT NULL,
                last_updated_at TEXT,
                last_plays INTEGER DEFAULT 0,
                last_likes INTEGER DEFAULT 0,
                last_comments INTEGER DEFAULT 0
            )
        """)

        # Безопасные миграции существующих таблиц
        c.execute("PRAGMA table_info(tiktok_accounts)")
        acc_cols = {row[1] for row in c.fetchall()}
        if "full_scraped" not in acc_cols:
            c.execute("ALTER TABLE tiktok_accounts ADD COLUMN full_scraped INTEGER DEFAULT 0")

        c.execute("PRAGMA table_info(account_failures)")
        fail_cols = {row[1] for row in c.fetchall()}
        if "last_notified_at" not in fail_cols:
            c.execute("ALTER TABLE account_failures ADD COLUMN last_notified_at TEXT")
        if "last_error" not in fail_cols:
            c.execute("ALTER TABLE account_failures ADD COLUMN last_error TEXT")
        if "muted_until" not in fail_cols:
            c.execute("ALTER TABLE account_failures ADD COLUMN muted_until TEXT")

        # Индексы для быстрых выборок
        c.execute("CREATE INDEX IF NOT EXISTS idx_sent_videos_account ON sent_videos(account_url)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_channel_posts_posted_at ON channel_posts(posted_at)")


def backup_db_gzip(dest_gz_path: str) -> str:
    """Атомарный онлайн-бэкап SQLite через conn.backup() со сжатием gzip."""
    tmp_db = dest_gz_path + ".tmp.db"
    src = None
    dst = None
    try:
        src = sqlite3.connect(DB_PATH, timeout=15.0)
        dst = sqlite3.connect(tmp_db)
        src.backup(dst)
        dst.close()
        dst = None
        src.close()
        src = None
        with open(tmp_db, "rb") as f_in, gzip.open(dest_gz_path, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out)
        return dest_gz_path
    finally:
        if dst is not None:
            dst.close()
        if src is not None:
            src.close()
        if os.path.exists(tmp_db):
            try:
                os.remove(tmp_db)
            except OSError:
                pass


def is_video_sent(video_id: str) -> bool:
    with get_conn() as conn:
        row = conn.execute("SELECT 1 FROM sent_videos WHERE video_id = ?", (str(video_id),)).fetchone()
        return row is not None


def is_video_failed(video_id: str) -> bool:
    with get_conn() as conn:
        row = conn.execute("SELECT fail_count FROM failed_videos WHERE video_id = ?", (str(video_id),)).fetchone()
        return bool(row and row[0] >= 3)


def get_skip_video_ids() -> tuple[set[str], set[str]]:
    """Батчевая загрузка всех отправленных и сбойных (>=3) ID за один запрос."""
    with get_conn() as conn:
        sent = {r[0] for r in conn.execute("SELECT video_id FROM sent_videos").fetchall()}
        failed = {r[0] for r in conn.execute("SELECT video_id FROM failed_videos WHERE fail_count >= 3").fetchall()}
        return sent, failed


def is_known_video(video_id: str) -> bool:
    """Проверяет, принадлежит ли video_id нашему боту (есть в channel_posts или sent_videos)."""
    vid = str(video_id)
    with get_conn() as conn:
        if conn.execute("SELECT 1 FROM channel_posts WHERE video_id = ?", (vid,)).fetchone():
            return True
        if conn.execute("SELECT 1 FROM sent_videos WHERE video_id = ?", (vid,)).fetchone():
            return True
        return False


def mark_video_sent(video_id: str, account_url: str):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO sent_videos (video_id, account_url) VALUES (?, ?)",
            (str(video_id), account_url),
        )


def mark_video_failed(video_id: str):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO failed_videos (video_id, fail_count)
            VALUES (?, 1)
            ON CONFLICT(video_id) DO UPDATE SET
                fail_count = fail_count + 1,
                last_fail_time = CURRENT_TIMESTAMP
            """,
            (str(video_id),),
        )


def save_channel_post(video_id: str, chat_id: int, message_id: int, video_url: str, stats: dict = None):
    st = stats or {}
    now_iso = datetime.now().isoformat(timespec="seconds")
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO channel_posts
                (video_id, chat_id, message_id, video_url, posted_at, last_updated_at, last_plays, last_likes, last_comments)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(video_id) DO UPDATE SET
                chat_id = excluded.chat_id,
                message_id = excluded.message_id,
                video_url = excluded.video_url,
                last_updated_at = excluded.last_updated_at,
                last_plays = excluded.last_plays,
                last_likes = excluded.last_likes,
                last_comments = excluded.last_comments
            """,
            (
                str(video_id),
                int(chat_id),
                int(message_id),
                video_url,
                now_iso,
                now_iso,
                int(st.get("playCount") or 0),
                int(st.get("diggCount") or 0),
                int(st.get("commentCount") or 0),
            ),
        )


def get_channel_post(video_id: str):
    with get_conn() as conn:
        return conn.execute(
            "SELECT chat_id, message_id, video_url, last_plays, last_likes, last_comments FROM channel_posts WHERE video_id = ?",
            (str(video_id),),
        ).fetchone()


def get_stored_video_url(video_id: str):
    vid = str(video_id)
    with get_conn() as conn:
        row = conn.execute("SELECT video_url FROM channel_posts WHERE video_id = ?", (vid,)).fetchone()
        if row and row[0]:
            return row[0]
        row = conn.execute("SELECT account_url FROM sent_videos WHERE video_id = ?", (vid,)).fetchone()
        if row and row[0]:
            return f"{row[0].rstrip('/')}/video/{vid}"
        return None


def update_channel_post_stats_db(video_id: str, plays: int, likes: int, comments: int):
    now_iso = datetime.now().isoformat(timespec="seconds")
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE channel_posts
            SET last_updated_at = ?, last_plays = ?, last_likes = ?, last_comments = ?
            WHERE video_id = ?
            """,
            (now_iso, int(plays), int(likes), int(comments), str(video_id)),
        )


def get_posts_due_for_stats_refresh(max_items: int = 15):
    now = datetime.now()
    cutoff = (now - timedelta(hours=48)).isoformat(timespec="seconds")
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT video_id, chat_id, message_id, video_url, posted_at, last_updated_at,
                   last_plays, last_likes, last_comments
            FROM channel_posts
            WHERE posted_at >= ?
            ORDER BY posted_at DESC
            """,
            (cutoff,),
        ).fetchall()

    due = []
    for row in rows:
        _, _, _, _, posted_at, last_upd, _, _, _ = row
        try:
            posted_dt = datetime.fromisoformat(posted_at)
            age_hours = (now - posted_dt).total_seconds() / 3600.0
            last_dt = datetime.fromisoformat(last_upd) if last_upd else posted_dt
            since_upd_min = (now - last_dt).total_seconds() / 60.0
        except ValueError:
            continue

        if age_hours < 1:
            interval_min = 15
        elif age_hours < 6:
            interval_min = 60
        elif age_hours < 24:
            interval_min = 180
        else:
            interval_min = 720

        if since_upd_min >= interval_min:
            due.append(row)
            if len(due) >= max_items:
                break
    return due


def is_account_fully_scraped(account_url: str) -> bool:
    with get_conn() as conn:
        row = conn.execute("SELECT full_scraped FROM tiktok_accounts WHERE url = ?", (account_url,)).fetchone()
        return bool(row and row[0] == 1)


def mark_account_fully_scraped(account_url: str):
    with get_conn() as conn:
        conn.execute("UPDATE tiktok_accounts SET full_scraped = 1 WHERE url = ?", (account_url,))


def reset_account_for_rescan(account_url: str):
    with get_conn() as conn:
        conn.execute("UPDATE tiktok_accounts SET full_scraped = 0 WHERE url = ?", (account_url,))


def reset_all_accounts_for_rescan():
    with get_conn() as conn:
        conn.execute("UPDATE tiktok_accounts SET full_scraped = 0")


def get_all_accounts() -> list[str]:
    with get_conn() as conn:
        return [row[0] for row in conn.execute("SELECT url FROM tiktok_accounts ORDER BY url").fetchall()]


def _row_to_account_dict(row, processing_set: set[str]) -> dict:
    acc_id, url, full_scraped, sent_cnt, fails, last_err, last_notif, muted_until = row
    username = url.replace("https://www.tiktok.com/@", "")
    return {
        "id": acc_id,
        "url": url,
        "username": username,
        "full_scraped": bool(full_scraped),
        "sent_count": sent_cnt,
        "consecutive_fails": fails,
        "last_error": last_err or "",
        "last_notified_at": last_notif,
        "muted_until": muted_until,
        "is_processing": url in processing_set,
    }


def get_accounts_detailed(processing_set: set[str] = None) -> list[dict]:
    proc = processing_set or set()
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT
                a.id,
                a.url,
                COALESCE(a.full_scraped, 0),
                COALESCE(s.cnt, 0),
                COALESCE(f.consecutive_fails, 0),
                f.last_error,
                f.last_notified_at,
                f.muted_until
            FROM tiktok_accounts a
            LEFT JOIN (
                SELECT account_url, COUNT(*) AS cnt
                FROM sent_videos
                GROUP BY account_url
            ) s ON s.account_url = a.url
            LEFT JOIN account_failures f ON f.url = a.url
            ORDER BY
                CASE WHEN COALESCE(f.consecutive_fails, 0) > 0 THEN 0 ELSE 1 END,
                a.url ASC
        """).fetchall()
    return [_row_to_account_dict(r, proc) for r in rows]


def get_account_by_id(account_id: int, processing_set: set[str] = None):
    """Быстрый запрос одного аккаунта по первичному ключу без полного GROUP BY по всем."""
    proc = processing_set or set()
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
                a.id,
                a.url,
                COALESCE(a.full_scraped, 0),
                (SELECT COUNT(*) FROM sent_videos s WHERE s.account_url = a.url),
                COALESCE(f.consecutive_fails, 0),
                f.last_error,
                f.last_notified_at,
                f.muted_until
            FROM tiktok_accounts a
            LEFT JOIN account_failures f ON f.url = a.url
            WHERE a.id = ?
            """,
            (int(account_id),),
        ).fetchone()
    return _row_to_account_dict(row, proc) if row else None


def get_account_id_by_url(url: str):
    with get_conn() as conn:
        row = conn.execute("SELECT id FROM tiktok_accounts WHERE url = ?", (url,)).fetchone()
        return row[0] if row else None


def get_stats(processing_set: set[str] = None) -> dict:
    detailed = get_accounts_detailed(processing_set)
    total_accounts = len(detailed)
    problem_accounts = sum(1 for a in detailed if a["consecutive_fails"] > 0)
    scanning_accounts = sum(
        1 for a in detailed if (not a["full_scraped"] or a["is_processing"]) and a["consecutive_fails"] == 0
    )
    healthy_accounts = total_accounts - problem_accounts - scanning_accounts

    with get_conn() as conn:
        total_sent = conn.execute("SELECT COUNT(*) FROM sent_videos").fetchone()[0]
        total_failed_videos = conn.execute("SELECT COUNT(*) FROM failed_videos WHERE fail_count >= 3").fetchone()[0]

    return {
        "total_accounts": total_accounts,
        "healthy_accounts": healthy_accounts,
        "problem_accounts": problem_accounts,
        "scanning_accounts": scanning_accounts,
        "total_sent": total_sent,
        "total_failed_videos": total_failed_videos,
    }


def add_account(url: str) -> bool:
    try:
        with get_conn() as conn:
            conn.execute("INSERT INTO tiktok_accounts (url, full_scraped) VALUES (?, 0)", (url,))
        return True
    except sqlite3.IntegrityError:
        return False


def delete_account(url: str) -> bool:
    with get_conn() as conn:
        c = conn.execute("DELETE FROM tiktok_accounts WHERE url = ?", (url,))
        affected = c.rowcount
        conn.execute("DELETE FROM account_failures WHERE url = ?", (url,))
        return affected > 0


def delete_account_by_id(account_id: int):
    acc = get_account_by_id(account_id)
    if not acc:
        return None
    if delete_account(acc["url"]):
        return acc["url"]
    return None


def record_account_success(url: str):
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE account_failures
            SET consecutive_fails = 0, notified = 0, last_notified_at = NULL,
                last_error = NULL, muted_until = NULL
            WHERE url = ?
            """,
            (url,),
        )


def record_account_failure(url: str, error_reason: str = ""):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO account_failures (url, consecutive_fails, notified, last_error)
            VALUES (?, 1, 0, ?)
            ON CONFLICT(url) DO UPDATE SET
                consecutive_fails = consecutive_fails + 1,
                last_fail_time = CURRENT_TIMESTAMP,
                last_error = CASE WHEN excluded.last_error != '' THEN excluded.last_error ELSE account_failures.last_error END
            """,
            (url, error_reason),
        )
        row = conn.execute(
            "SELECT consecutive_fails, last_notified_at, muted_until FROM account_failures WHERE url = ?",
            (url,),
        ).fetchone()
    return row if row else (0, None, None)


def mark_account_notified(url: str):
    now_iso = datetime.now().isoformat(timespec="seconds")
    with get_conn() as conn:
        conn.execute(
            "UPDATE account_failures SET notified = 1, last_notified_at = ? WHERE url = ?",
            (now_iso, url),
        )


def mute_account_notifications(url: str, days: int = 7) -> str:
    until_iso = (datetime.now() + timedelta(days=days)).isoformat(timespec="seconds")
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO account_failures (url, consecutive_fails, notified, muted_until)
            VALUES (?, 0, 1, ?)
            ON CONFLICT(url) DO UPDATE SET muted_until = excluded.muted_until
            """,
            (url, until_iso),
        )
    return until_iso


def should_notify_account_down(fails: int, last_notified_at: str, muted_until: str) -> bool:
    if fails < config.FAIL_ALERT_THRESHOLD:
        return False

    now = datetime.now()
    if muted_until:
        try:
            if now < datetime.fromisoformat(muted_until):
                return False
        except ValueError:
            pass

    if not last_notified_at:
        return True

    try:
        last_dt = datetime.fromisoformat(last_notified_at)
        return (now - last_dt) >= timedelta(hours=config.FAIL_REPEAT_HOURS)
    except ValueError:
        return True
