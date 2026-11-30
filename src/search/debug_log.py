"""1回の検索に属する診断イベントを、journalで照合できるJSON行にする。"""

import json
import logging
import os
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from urllib.parse import quote, quote_plus

from psycopg.types.json import Json, Jsonb
from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


logger = logging.getLogger("search.debug")
# 非ASCII文字や再エスケープを含めてもjournalの通常の行長に収まる単位。
PART_CHARS = 3000


def configured_secrets(config):
    values = {config.api_key, os.environ.get("OPENAI_API_KEY"), os.environ.get("PGPASSWORD")}
    database_url = os.environ.get("FILE_SCAN_DATABASE_URL")
    if config.ingestion:
        values.update((config.ingestion.embedding.api_key, config.ingestion.image_analysis.api_key))
        database_url = config.ingestion.database_url
    if database_url:
        try:
            url = make_url(database_url)
        except (ArgumentError, ValueError):
            # テストモードでは使用しない接続文字列が不正でも起動できる。
            values.add(database_url)
        else:
            for password in (url.password, *url.normalized_query.get("password", ())):
                if password:
                    values.update((password, quote(password, safe=""), quote_plus(password)))
    return tuple(sorted(filter(None, values), key=len, reverse=True))


class DailyDebugFileHandler(logging.FileHandler):
    """サービスのローカル日付を付けたファイルに追記する。"""

    def __init__(self, filename):
        self.template = Path(filename).absolute()
        self.day = date.today()
        super().__init__(self.dated_path(self.day), mode="a", encoding="utf-8")

    def dated_path(self, day):
        return self.template.with_stem(f"{self.template.stem}-{day.isoformat()}")

    def _open(self):
        return open(self.baseFilename, self.mode, encoding=self.encoding,
                    opener=lambda path, flags: os.open(path, flags, 0o600))

    def emit(self, record):
        day = date.fromtimestamp(record.created)
        try:
            if day != self.day:
                if self.stream:
                    self.stream.close()
                    self.stream = None
                self.baseFilename = str(self.dated_path(day))
                self.day = day
            super().emit(record)
        except OSError:
            self.handleError(record)

    def handleError(self, record):
        # 本文を含むLogRecordをファイル障害時にstderrへ転記しない。
        logging.getLogger(__name__).error("search_debug_file_write_failed path=%s", self.baseFilename)


def uvicorn_debug_config(defaults, filename=None):
    message_format = "%(message)s"
    if filename is None:
        handler = {"class": "logging.StreamHandler", "stream": "ext://sys.stderr"}
        stderr = os.fstat(2)
        if os.environ.get("JOURNAL_STREAM") == f"{stderr.st_dev}:{stderr.st_ino}":
            message_format = "<7>%(message)s"
    else:
        handler = {"()": DailyDebugFileHandler, "filename": filename}
    return defaults | {
        "formatters": defaults["formatters"] | {
            "search_debug": {"format": message_format},
        },
        "handlers": defaults["handlers"] | {
            "search_debug": handler | {"formatter": "search_debug"},
        },
        "loggers": defaults["loggers"] | {
            "search.debug": {"handlers": ["search_debug"], "level": "DEBUG", "propagate": False},
        },
    }


class SearchDebugLog:
    def __init__(self, request_id, secrets):
        self.request_id = request_id
        self.secrets = secrets
        self.sequence = 0
        self.embedding_dimensions = None
        self.sensitive_query = False

    def request(self, payload):
        self.sensitive_query = any(secret in payload.query for secret in self.secrets)
        self.write("request", body=payload.model_dump(exclude_unset=True))

    def _redact(self, value):
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "[REDACTED]")
            return value
        if isinstance(value, Mapping):
            return {self._redact(k): self._redact(v) for k, v in value.items()}
        if isinstance(value, (Json, Jsonb)):
            return self._redact(value.obj)
        if isinstance(value, (list, tuple)):
            return [self._redact(item) for item in value]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        # DBドライバー固有の値や接続オブジェクトのreprを出力しない。
        return f"<{type(value).__name__}>"

    def write(self, name, **fields):
        self.sequence += 1
        header = {"level": "DEBUG", "event": name, "request_id": self.request_id, "seq": self.sequence}
        entry = header | self._redact(fields)
        message = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        if len(message) <= PART_CHARS:
            logger.debug("%s", message)
            return
        parts = (len(message) + PART_CHARS - 1) // PART_CHARS
        for n in range(parts):
            fragment = message[n * PART_CHARS : (n + 1) * PART_CHARS]
            logger.debug("%s", json.dumps(
                header | {"part": n + 1, "parts": parts, "fragment": fragment},
                ensure_ascii=False, separators=(",", ":"),
            ))

    def capture_sql(self, connection, trace):
        # SQLAlchemyのConnectionごとに登録。プールへ返されるDBAPI接続に保持しない。
        @event.listens_for(connection.sync_connection, "before_cursor_execute")
        def before_execute(conn, cursor, statement, parameters, context, executemany):
            binds = parameters
            if isinstance(binds, Mapping) and "query_embedding" in binds:
                binds = dict(binds, query_embedding={"dimensions": self.embedding_dimensions})
            if self.sensitive_query and isinstance(binds, Mapping):
                # PGroongaによる分割・正規化後の語から質問中のキーを復元させない。
                binds = {k: "[REDACTED]" if k.startswith(("search_text_", "identifiers_")) else v
                         for k, v in binds.items()}
            self.write("sql", stage=trace.stage.name.lower(), statement=statement, parameters=binds)

    def capture_response(self, send):
        status = None
        body = bytearray()

        async def send_logged(message):
            nonlocal status
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    self.write("response", status=status, body=json.loads(body))

        return send_logged

    def candidates(self, lanes, ranked, rows):
        results = {}
        for name, lane in zip(("vector", "fulltext", "identifier"), lanes, strict=True):
            hits = [
                {"rank": i, "publication_id": pub, "chunk_id": chunk}
                for i, (pub, chunk) in enumerate(lane, 1)
            ]
            results[name] = {"count": len(hits), "hits": hits}
        self.write("candidates", lanes=results, count=len(ranked))
        for rank, (key, score) in enumerate(ranked, 1):
            row = rows[key]
            self.write("candidate", rank=rank, score=score, **{
                field: row[field] for field in (
                    "publication_id", "chunk_id", "document_id", "generation_id",
                    "title", "search_text", "content_text",
                )
            })
