# -*- coding: utf-8 -*-
"""스쿼드 추천 자료(카드 능력치·팀컬러·시세·랭커 집계)를 파일 하나로 만들어 Cloudflare R2 에 올린다.

추천 서버(메인 저장소 recommend/snapshot.py)가 추천마다 Supabase 에서 카드 수천 장을 읽으면 이용자가 늘 때
전송량 한도를 넘는다. 하루 한 번만 DB 에서 읽어 파일로 두고, 추천 서버는 그 파일을 본다.

DB 에서 받는 양을 줄이는 방법:
  - 시세와 랭커 집계는 날마다 통째로 받는다.
  - 능력치는 시즌마다 요약값(md5)을 DB 에서 셈해 직전 파일과 비교하고, 달라진 시즌만 받는다.
직전 파일이 없거나 형식 번호(SCHEMA)가 다르면 전부 새로 받는다.

R2(비공개 버킷)에 두는 것:
  recommend/<만든 때>-<요약값>.sqlite.gz   KEEP 개만 남긴다
  recommend/latest.json                    쓸 파일의 이름. 검사를 통과한 뒤에만 바꾼다

환경변수: DATABASE_URL, R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET
SNAPSHOT_OUT 에 폴더를 적으면 R2 대신 그 폴더에 쓴다(시험용).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from sqlalchemy import text

from crawler_job import make_engine

KST = timezone(timedelta(hours=9))
# 파일의 표나 열이 바뀌면 올린다. 추천 서버(recommend/snapshot.py)의 SCHEMA 와 같아야 서버가 쓴다.
SCHEMA = 1
PREFIX = "recommend/"
LATEST = PREFIX + "latest.json"
KEEP = 7

TEXTS = ("name", "main_position", "body_type", "preferred_foot")
NUMBERS = (
    "season_id", "pay", "height", "weight", "skill_moves", "weak_foot",
    "pace", "acceleration", "finishing", "shot_power", "long_shot", "positioning", "volley", "penalty_kick",
    "short_pass", "vision", "crossing", "long_pass", "free_kick", "curve", "dribble", "ball_control",
    "agility", "balance", "reactions", "marking", "tackle", "interception", "heading", "sliding_tackle",
    "strength", "stamina", "aggression", "jumping", "composure",
    "gk_diving", "gk_handling", "gk_kick", "gk_reflexes", "gk_positioning",
)
LISTS = ("trait_ids", "team_color_ids")
CARD_COLUMNS = ("spid",) + TEXTS + ("created_at",) + NUMBERS + ("trait_ids",)

_ROW = ", ".join(("spid",) + TEXTS + ("created_at",) + NUMBERS + LISTS)
_HASHES = text(
    f"SELECT season_id, md5(string_agg(md5(ROW({_ROW})::text), '' ORDER BY spid)) AS hash"
    " FROM player.players WHERE NOT hidden GROUP BY season_id"
)
# 숫자는 한 글로 이어 받는다. 열마다 받으면 길이 표시만으로 크기가 두 배가 된다.
_CARDS = text(
    f"SELECT spid, {', '.join(TEXTS)}, created_at,"
    f" array_to_string(ARRAY[{', '.join(NUMBERS)}]::int[], ',', '') AS numbers,"
    " array_to_string(trait_ids, ',') AS trait_ids, array_to_string(team_color_ids, ',') AS team_color_ids"
    " FROM player.players WHERE NOT hidden AND season_id = ANY(CAST(:seasons AS smallint[]))"
)
_PRICES = text(
    "SELECT spid, array_to_string(prices[8:13], ',', '') AS prices,"
    " array_to_string(price_dates[8:13], ',', '') AS dates FROM player.player_price_strongs"
)
_USAGE = text(
    "SELECT collected_on, team_color_id, position_group, spid, user_cnt, position_user_cnt"
    " FROM player.team_color_player_usage WHERE team_color_id IS NOT NULL AND collected_on ="
    " (SELECT MAX(collected_on) FROM player.team_color_player_usage)"
)
_TEAMS = text("SELECT id FROM player.team_colors")


class BadSnapshot(Exception):
    """만든 파일이 이상해 올리지 않는다. 추천 서버는 직전 파일을 계속 쓴다."""


def numbers(value: Optional[str]) -> List[Optional[int]]:
    return [int(part) if part else None for part in value.split(",")] if value else []


def as_json(values: Iterable) -> str:
    return json.dumps(list(values), separators=(",", ":"))


def create_tables(out: sqlite3.Connection) -> None:
    columns = ", ".join(
        "spid INTEGER PRIMARY KEY" if name == "spid"
        else f"{name} {'INTEGER' if name in NUMBERS else 'TEXT'}"
        for name in CARD_COLUMNS
    )
    out.executescript(f"""
        CREATE TABLE cards ({columns});
        CREATE TABLE team_cards (team_color_id INTEGER, spid INTEGER, PRIMARY KEY (team_color_id, spid)) WITHOUT ROWID;
        CREATE TABLE prices (spid INTEGER PRIMARY KEY, prices TEXT, price_dates TEXT);
        CREATE TABLE usage (team_color_id INTEGER, position_group TEXT, spid INTEGER, user_cnt INTEGER,
            position_user_cnt INTEGER, collected_on TEXT);
        CREATE TABLE teams (id INTEGER PRIMARY KEY);
        CREATE TABLE seasons (season_id INTEGER PRIMARY KEY, hash TEXT);
        CREATE TABLE meta (name TEXT PRIMARY KEY, value TEXT);
    """)


def copy_unchanged(out: sqlite3.Connection, previous: Path, hashes: Dict[int, str]) -> set:
    """직전 파일에서 그대로인 시즌의 카드를 옮기고, 그 시즌들을 돌려준다."""
    out.execute("ATTACH ? AS old", (str(previous),))
    try:
        old = dict(out.execute("SELECT season_id, hash FROM old.seasons"))
        same = {season for season, value in hashes.items() if old.get(season) == value}
        out.execute("CREATE TEMP TABLE same (season_id INTEGER PRIMARY KEY)")
        out.executemany("INSERT INTO same VALUES (?)", [(season,) for season in same])
        names = ", ".join(CARD_COLUMNS)
        out.execute(
            f"INSERT INTO cards ({names}) SELECT {names} FROM old.cards WHERE season_id IN (SELECT season_id FROM same)"
        )
        out.execute(
            "INSERT INTO team_cards SELECT t.team_color_id, t.spid FROM old.team_cards t"
            " JOIN old.cards c ON c.spid = t.spid WHERE c.season_id IN (SELECT season_id FROM same)"
        )
        out.commit()
    finally:
        out.execute("DETACH old")
    return same


def add_cards(out: sqlite3.Connection, rows: Iterable) -> int:
    count = 0
    marks = ", ".join("?" * len(CARD_COLUMNS))
    for row in rows:
        out.execute(f"INSERT INTO cards ({', '.join(CARD_COLUMNS)}) VALUES ({marks})", (
            row.spid, *(getattr(row, name) for name in TEXTS),
            row.created_at.isoformat() if row.created_at else None,
            *numbers(row.numbers), as_json(numbers(row.trait_ids)),
        ))
        out.executemany(
            "INSERT OR IGNORE INTO team_cards VALUES (?, ?)", [(team, row.spid) for team in numbers(row.team_color_ids)]
        )
        count += 1
    return count


def build(engine, path: Path, previous: Optional[Path]) -> Dict[str, int]:
    out = sqlite3.connect(str(path))
    try:
        create_tables(out)
        # 받는 도중 크롤러가 고쳐도 한 시점의 자료가 되게 한 거래로 읽는다.
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            hashes = {row.season_id: row.hash for row in conn.execute(_HASHES)}
            same = copy_unchanged(out, previous, hashes) if previous else set()
            changed = sorted(set(hashes) - same)
            fetched = 0
            if changed:
                fetched = add_cards(out, conn.execute(_CARDS, {"seasons": "{" + ",".join(map(str, changed)) + "}"}))
            out.executemany("INSERT INTO prices VALUES (?, ?, ?)", (
                (row.spid, as_json(numbers(row.prices)),
                 as_json(day or None for day in row.dates.split(",")) if row.dates else "[]")
                for row in conn.execute(_PRICES)
            ))
            out.executemany("INSERT INTO usage VALUES (?, ?, ?, ?, ?, ?)", (
                (row.team_color_id, row.position_group, row.spid, row.user_cnt, row.position_user_cnt,
                 row.collected_on.isoformat())
                for row in conn.execute(_USAGE)
            ))
            out.executemany("INSERT INTO teams VALUES (?)", (tuple(row) for row in conn.execute(_TEAMS)))
        out.execute("CREATE INDEX usage_team ON usage (team_color_id)")
        out.executemany("INSERT INTO seasons VALUES (?, ?)", hashes.items())
        out.executemany("INSERT INTO meta VALUES (?, ?)", [
            ("schema", str(SCHEMA)), ("made_at", datetime.now(KST).isoformat(timespec="seconds")),
        ])
        out.commit()
        out.execute("VACUUM")
        return {"seasons": len(changed), "fetched": fetched}
    finally:
        out.close()


def totals(path: Path) -> Dict[str, int]:
    db = sqlite3.connect(str(path))
    try:
        return {
            name: db.execute(sql).fetchone()[0] for name, sql in {
                "cards": "SELECT COUNT(*) FROM cards",
                "team_cards": "SELECT COUNT(*) FROM team_cards",
                "priced": "SELECT COUNT(*) FROM prices WHERE prices <> '[]'",
                "usage": "SELECT COUNT(*) FROM usage",
                "teams": "SELECT COUNT(*) FROM teams",
            }.items()
        }
    finally:
        db.close()


def check(path: Path, previous: Optional[Path], today: date) -> Dict[str, int]:
    """비었거나 직전보다 크게 줄었거나 시세가 멈춘 파일은 올리지 않는다."""
    now = totals(path)
    empty = [name for name, count in now.items() if not count]
    if empty:
        raise BadSnapshot(f"빈 자료: {empty}")
    if previous:
        before = totals(previous)
        # 랭커 집계는 회차마다 크기가 달라 비었는지만 본다.
        less = [name for name in ("cards", "team_cards", "priced", "teams") if now[name] < before[name] * 0.9]
        if less:
            raise BadSnapshot(f"직전보다 10% 넘게 줄었습니다: {less} {before} → {now}")
    db = sqlite3.connect(str(path))
    try:
        latest = db.execute("SELECT MAX(d.value) FROM prices, json_each(prices.price_dates) d").fetchone()[0]
    finally:
        db.close()
    if not latest or date.fromisoformat(latest) < today - timedelta(days=4):
        raise BadSnapshot(f"시세가 오래됐습니다: 가장 새 날짜 {latest}")
    return now


class R2:
    def __init__(self) -> None:
        import boto3

        self.bucket = os.environ["R2_BUCKET"]
        self.client = boto3.client(
            "s3", endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID'].strip()}.r2.cloudflarestorage.com", region_name="auto",
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"].strip(),
        )

    def get(self, key: str) -> Optional[bytes]:
        try:
            return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except self.client.exceptions.NoSuchKey:
            return None

    def put(self, key: str, body: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=body)

    def names(self) -> List[str]:
        found = self.client.list_objects_v2(Bucket=self.bucket, Prefix=PREFIX).get("Contents", [])
        return [item["Key"] for item in found]

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)


class Folder:
    """시험용. R2 대신 폴더에 쓴다."""

    def __init__(self, root: str) -> None:
        self.root = Path(root)

    def get(self, key: str) -> Optional[bytes]:
        path = self.root / key
        return path.read_bytes() if path.exists() else None

    def put(self, key: str, body: bytes) -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)

    def names(self) -> List[str]:
        return [path.relative_to(self.root).as_posix() for path in (self.root / PREFIX).glob("*")]

    def delete(self, key: str) -> None:
        (self.root / key).unlink()


def previous_file(store, folder: Path) -> Optional[Path]:
    body = store.get(LATEST)
    latest = json.loads(body) if body else None
    if not latest or latest["schema"] != SCHEMA:
        return None
    packed = store.get(latest["key"])
    if packed is None or hashlib.sha256(packed).hexdigest() != latest["sha256"]:
        print("[snapshot] 직전 파일이 없거나 깨져 전부 새로 받습니다")
        return None
    path = folder / "previous.sqlite"
    path.write_bytes(gzip.decompress(packed))
    return path


def publish(store, path: Path, now: datetime) -> Dict[str, object]:
    packed = gzip.compress(path.read_bytes(), 6)
    digest = hashlib.sha256(packed).hexdigest()
    latest = {
        "key": f"{PREFIX}{now:%Y%m%d-%H%M%S}-{digest[:8]}.sqlite.gz",
        "sha256": digest, "schema": SCHEMA, "made_at": now.isoformat(timespec="seconds"),
    }
    store.put(latest["key"], packed)
    store.put(LATEST, json.dumps(latest).encode("utf-8"))
    files = sorted(name for name in store.names() if name.endswith(".sqlite.gz"))
    for old in files[:-KEEP]:
        store.delete(old)
    return {**latest, "mb": round(len(packed) / 1e6, 1)}


def run(engine=None, store=None) -> None:
    started = time.monotonic()
    store = store or (Folder(os.environ["SNAPSHOT_OUT"]) if os.environ.get("SNAPSHOT_OUT") else R2())
    folder = Path(tempfile.mkdtemp())
    try:
        previous = previous_file(store, folder)
        path = folder / "new.sqlite"
        received = build(engine or make_engine(), path, previous)
        now = datetime.now(KST)
        counts = check(path, previous, now.date())
        done = publish(store, path, now)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print(f"[snapshot] {done['key']} {done['mb']}MB · {counts} · 새로 받은 시즌 {received['seasons']}개"
          f" 카드 {received['fetched']}장 · {time.monotonic() - started:.0f}초")


if __name__ == "__main__":
    try:
        run()
    except BadSnapshot as error:
        print(f"[snapshot] 올리지 않았습니다 — {error}")
        sys.exit(1)
