"""Правила бакета с копиями: `scripts/offsite.sh rules` и `scripts/bucket_rules.py`.

Скрипт запускается настоящим bash, а хранилище — подставной сервер: он помнит версии файлов, сроки
и политику и отказывает ключу, которому политика запретила действие. Вопросы теста: запрещает ли
`lock` то, что обещает; заметит ли `probe`, что запрета нет, и не испортит ли при этом правила;
может ли другой ключ поменять сроки; не утёк ли ключ в вывод. Подпись сверяется с примером
из документации AWS. С настоящим хранилищем скрипт проверен живым прогоном 16.12.2026.
"""

from __future__ import annotations

import json
import re
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from scripts.bucket_rules import Store
from tests.ops_fakes import Host

SERVER_KEY, OTHER_KEY = "key-of-the-server", "key-from-the-console"
SECRET = "s3-secret-value-for-tests"  # pragma: allowlist secret
BUCKET = "outreach-backups"
OWNER = "1234567"


class Storage(ThreadingHTTPServer):
    """Бакет в памяти: файлы с версиями, настройки и политика, которая действует."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Answers)
        self.files: dict[str, list[str]] = {}
        self.settings: dict[str, str] = {}

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def forbids(self, key: str, action: str) -> bool:
        policy = json.loads(self.settings.get("policy", '{"Statement": []}'))
        return any(
            rule["Principal"]["AWS"] == f"arn:aws:iam:::user/p{OWNER}:{key}"
            and f"s3:{action}" in rule["Action"]
            for rule in policy["Statement"]
        )


class _Answers(BaseHTTPRequestHandler):
    server: Storage

    def log_message(self, *args: Any) -> None:
        """Молча: журнал сервера в выводе теста не нужен."""

    def _say(self, code: int, body: str = "") -> None:
        raw = body.encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self) -> None:
        parts = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
        _, bucket, *rest = unquote(parts.path).split("/", 2)
        name = rest[0] if rest else ""
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        key = re.search(r"Credential=([^/]+)/", self.headers["authorization"])
        assert key is not None
        action = self._action(name, query)
        if self.server.forbids(key.group(1), action):
            return self._say(403, f"<Code>AccessDenied</Code><Message>{key.group(1)}</Message>")
        if not bucket:
            return self._say(200, f"<Owner><ID>{OWNER}</ID></Owner>")
        return self._file(name, query, body) if name else self._setting(query, body)

    def _action(self, name: str, query: dict[str, str]) -> str:
        if name:
            return f"{self.command.title()}Object{'Version' if 'versionId' in query else ''}"
        what = {
            "lifecycle": "LifecycleConfiguration",
            "versioning": "BucketVersioning",
            "policy": "BucketPolicy",
        }
        return self.command.title() + next((what[k] for k in query if k in what), "")

    def _setting(self, query: dict[str, str], body: str) -> None:
        if "versions" in query:
            count = len(self.server.files.get(query["prefix"], []))
            ids = "".join(
                f"<Version><VersionId>{i}</VersionId></Version>" for i in reversed(range(count))
            )
            return self._say(200, f"<ListVersionsResult>{ids}</ListVersionsResult>")
        [name] = query
        if self.command == "PUT":
            self.server.settings[name] = body
            return self._say(200)
        found = self.server.settings.get(name)
        if found is None and name == "versioning":
            return self._say(200, "<VersioningConfiguration/>")
        return self._say(200 if found else 404, found or f"<Code>NoSuch{name}</Code>")

    def _file(self, name: str, query: dict[str, str], body: str) -> None:
        versions = self.server.files.setdefault(name, [])
        if self.command == "PUT":
            versions.append(body)
            return self._say(200)
        if self.command == "DELETE":
            versions.clear()
            return self._say(204)
        index = int(query.get("versionId") or -1)
        return self._say(200, versions[index]) if versions else self._say(404)

    do_GET = do_PUT = do_DELETE = _handle  # noqa: N815 — имена задаёт http.server


@pytest.fixture
def storage() -> Iterator[Storage]:
    server = Storage()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def host(tmp_path: Path, storage: Storage) -> Host:
    """Сервер, у которого в `.env.ops` — ключ от этого хранилища."""
    machine = Host(tmp_path).install()
    # На сервере python3 — 3.12; на машине разработки python3 из PATH бывает старее.
    python = machine.bin / "python3"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    machine.write_settings(
        ".env.ops",
        f"BACKUP_S3_ENDPOINT={storage.url}\nBACKUP_S3_BUCKET={BUCKET}\n"
        f"BACKUP_S3_ACCESS_KEY_ID={SERVER_KEY}\nBACKUP_S3_SECRET={SECRET}\n",
    )
    return machine


def _rules(host: Host, command: str) -> tuple[int, str]:
    done = host.run("offsite.sh", "rules", command)
    said = done.stdout + done.stderr
    for hidden in (SECRET, SERVER_KEY, OTHER_KEY, BUCKET, OWNER):
        assert hidden not in said, f"в выводе {command} — {hidden}"
    return done.returncode, said


def test_signature_matches_the_published_example() -> None:
    """Пример «GET Bucket Lifecycle» из документации AWS по подписи v4."""
    store = Store(
        endpoint="https://examplebucket.s3.amazonaws.com",
        bucket="",
        key="AKIAIOSFODNN7EXAMPLE",
        secret="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",  # pragma: allowlist secret
        region="us-east-1",
        prefix="",
    )

    headers = store.signed("GET", "/", "lifecycle=", b"", datetime(2013, 5, 24, tzinfo=UTC))

    assert headers["authorization"].endswith(
        "Signature=fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"
    )


def test_set_gives_every_shelf_its_own_term(host: Host, storage: Storage) -> None:
    code, said = _rules(host, "set")

    assert code == 0, said
    assert "версии: Enabled" in said
    assert "срок outreach-donors/daily/: 7 дн., прежняя версия ещё 7" in said
    assert "срок outreach-donors/weekly/: 28 дн., прежняя версия ещё 28" in said
    assert "запрет: не стоит" in said


def test_locked_key_can_neither_delete_nor_change_the_rules(host: Host, storage: Storage) -> None:
    _rules(host, "set")

    code, said = _rules(host, "lock")
    assert code == 0, said
    assert "запрет нынешнему ключу: DeleteObject, DeleteObjectVersion" in said

    code, said = _rules(host, "probe")
    assert code == 0, said
    assert "✗" not in said
    assert said.count("✓") == 6
    assert _rules(host, "set")[0] != 0


def test_probe_notices_a_missing_ban_and_breaks_nothing(host: Host, storage: Storage) -> None:
    """Запрета нет — проба обязана упасть, а не отчитаться; и сроки с версиями после неё те же."""
    _rules(host, "set")
    before = dict(storage.settings)

    code, said = _rules(host, "probe")

    assert code == 1
    assert "✗ файл удалить нельзя" in said
    assert "✗ сроки не поменять" in said
    assert "✗ запрет не снять" in said
    assert storage.settings == before, "проба ничего не меняет и запрет сама не ставит"


def test_new_key_has_no_ban_until_it_is_locked(host: Host, storage: Storage) -> None:
    """Запрет стоит на ключ: после замены ключа его ставят заново, а сроки другой ключ
    поменять может — иначе их не поменял бы уже никто."""
    _rules(host, "set")
    _rules(host, "lock")
    host.env["BACKUP_S3_ACCESS_KEY_ID"] = OTHER_KEY

    assert "запрет другому ключу" in _rules(host, "state")[1]
    assert _rules(host, "set")[0] == 0
    assert "запрет другому ключу" in _rules(host, "state")[1]

    assert "запрет нынешнему ключу" in _rules(host, "lock")[1]
    assert _rules(host, "probe")[0] == 0


def test_silent_storage_is_a_refusal_not_a_traceback(host: Host) -> None:
    host.env["BACKUP_S3_ENDPOINT"] = "http://127.0.0.1:9"

    code, said = _rules(host, "state")

    assert code == 1
    assert said.startswith("ОТКАЗ:")
    assert "Traceback" not in said


def test_unknown_command_explains_itself(host: Host) -> None:
    done = host.run("offsite.sh", "rules", "unlock")

    assert done.returncode == 2
    assert "lock" in done.stdout
