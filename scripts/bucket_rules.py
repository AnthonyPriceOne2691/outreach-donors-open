"""Правила бакета с копиями базы: версии, сроки полок и запрет ключу сервера их трогать.

Зовёт его `scripts/offsite.sh rules <команда>` — тот же скрипт, что выгружает копии: настройки
хранилища (BACKUP_S3_*) читает он и отдаёт строками `ИМЯ=значение` на вход. Не аргументами:
их видно в `ps` любому на машине.

    state   что стоит сейчас: версии, сроки, запреты
    set     включить версии и поставить сроки: daily/ — 7 дней, weekly/ — 28
    lock    запретить нынешнему ключу удалять копии и менять версии, сроки и сам запрет
    probe   проверить запрет делом: пробный файл и попытки переписать правила — ждём отказы

**Зачем запрет.** Ключ хранилища лежит на сервере. Без запрета тот, кто получил машину, стёр бы
вместе с базой и все её копии. После `lock` снять его может только другой ключ того же проекта,
выпущенный в кабинете хранилища (deploy/README.md, «Новый ключ хранилища»).

**Запрет стоит на ключ, а не на сервер:** ключ сменили — `lock` выполняется заново, новым ключом.

**Прежняя версия живёт ещё один срок полки.** Бакет хранит версии: копия, удалённая по сроку или
перезаписанная, уходит совсем только через 7 или 28 дней после этого.

Только стандартная библиотека: на сервере нет ни venv проекта, ни клиента S3, который умеет
политики (rclone не умеет), а кабинет хранилища ставит только бакет и ключи.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TextIO
from urllib.parse import quote, urlsplit

TIMEOUT_SEC = 60.0
XMLNS = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'
SAFE = "-_.~"

#: Полка → дней жизни копии; столько же живёт потом её прежняя версия. «20» — копии до 16.12.2026,
#: лежавшие без полок (их имена начинаются с года), probe/ — пробные файлы этого скрипта.
SHELVES = {"daily/": 7, "weekly/": 28, "20": 28, "probe/": 1}

DELETING = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
CHANGING = [
    "s3:PutLifecycleConfiguration",
    "s3:PutBucketVersioning",
    "s3:DeleteBucket",
    "s3:PutBucketAcl",
    "s3:PutObjectAcl",
    "s3:PutBucketPolicy",
    "s3:DeleteBucketPolicy",
]


class RefusedError(RuntimeError):
    """Хранилище не сделало, что просили. Сообщение говорит, что именно."""


@dataclass(frozen=True)
class Answer:
    code: int
    body: str

    @property
    def why(self) -> str:
        """Слова хранилища об отказе: код и пояснение из ответа."""
        return " ".join(filter(None, (_tag(self.body, "Code"), _tag(self.body, "Message"))))


@dataclass(frozen=True)
class Store:
    """Бакет и ключ к нему."""

    endpoint: str
    bucket: str
    key: str
    secret: str
    region: str
    prefix: str

    @classmethod
    def of(cls, text: str) -> Store:
        got = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        names = ("ENDPOINT", "BUCKET", "ACCESS_KEY_ID", "SECRET", "REGION", "PREFIX")
        empty = [name for name in (f"BACKUP_S3_{name}" for name in names) if not got.get(name)]
        if empty:
            raise RefusedError(
                f"не заданы {', '.join(empty)} — звать через scripts/offsite.sh rules"
            )
        endpoint, bucket, key, secret, region, prefix = (got[f"BACKUP_S3_{n}"] for n in names)
        return cls(endpoint.rstrip("/"), bucket, key, secret, region, prefix)

    def hide(self, text: str) -> str:
        """Вывод без ключа, имени бакета и номера проекта: его пересылают."""
        for secret, word in (
            (self.secret, "<секрет>"),
            (self.key, "<ключ>"),
            (self.bucket, "<бакет>"),
        ):
            text = text.replace(secret, word)
        return re.sub(r"\bp\d{4,}\b", "<проект>", text)

    def signed(
        self, method: str, path: str, query: str, body: bytes, at: datetime
    ) -> dict[str, str]:
        """Заголовки запроса с подписью AWS v4."""
        stamp, day = at.strftime("%Y%m%dT%H%M%SZ"), at.strftime("%Y%m%d")
        digest = hashlib.sha256(body).hexdigest()
        headers = {
            "host": urlsplit(self.endpoint).netloc,
            "x-amz-content-sha256": digest,
            "x-amz-date": stamp,
        }
        if body:  # без суммы тела S3 не принимает сроки полок
            md5 = hashlib.md5(body, usedforsecurity=False).digest()
            headers["content-md5"] = base64.b64encode(md5).decode()
        names = ";".join(sorted(headers))
        lines = "".join(f"{name}:{headers[name]}\n" for name in sorted(headers))
        canon = "\n".join([method, path, query, lines, names, digest])
        scope = f"{day}/{self.region}/s3/aws4_request"
        whole = hashlib.sha256(canon.encode()).hexdigest()
        signing = f"AWS4{self.secret}".encode()
        for part in scope.split("/"):
            signing = hmac.new(signing, part.encode(), hashlib.sha256).digest()
        text = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, whole])
        signature = hmac.new(signing, text.encode(), hashlib.sha256).hexdigest()
        headers["authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self.key}/{scope}, "
            f"SignedHeaders={names}, Signature={signature}"
        )
        return headers

    def ask(self, method: str, name: str = "", body: str = "", **query: str) -> Answer:
        """Один запрос. Отказ хранилища — тоже ответ: его код решает вызывающий."""
        parts = urlsplit(self.endpoint)
        path = "/" + quote("/".join(filter(None, (self.bucket, name))), safe=f"/{SAFE}")
        line = "&".join(f"{k}={quote(v, safe=SAFE)}" for k, v in sorted(query.items()))
        payload = body.encode()
        link = (
            http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        )
        connection = link(parts.netloc, timeout=TIMEOUT_SEC)
        try:
            headers = self.signed(method, path, line, payload, datetime.now(UTC))
            connection.request(method, f"{path}?{line}" if line else path, payload, headers)
            response = connection.getresponse()
            return Answer(response.status, response.read().decode(errors="replace"))
        finally:
            connection.close()

    def must(self, what: str, answer: Answer) -> Answer:
        if answer.code not in (200, 204):
            raise RefusedError(f"{what}: хранилище ответило {answer.code} {answer.why}")
        return answer


def _tag(text: str, name: str) -> str:
    found = re.search(rf"<{name}>([^<]*)</{name}>", text)
    return found.group(1) if found else ""


def versions_on() -> str:
    return f"<VersioningConfiguration {XMLNS}><Status>Enabled</Status></VersioningConfiguration>"


def terms(prefix: str) -> str:
    """Сроки полок. Последнее правило убирает пометки удаления, за которыми версий уже нет."""
    rules = "".join(
        f"<Rule><ID>{shelf.rstrip('/')}-{days}</ID>"
        f"<Filter><Prefix>{prefix}/{shelf}</Prefix></Filter><Status>Enabled</Status>"
        f"<Expiration><Days>{days}</Days></Expiration>"
        f"<NoncurrentVersionExpiration><NoncurrentDays>{days}</NoncurrentDays>"
        "</NoncurrentVersionExpiration><AbortIncompleteMultipartUpload>"
        "<DaysAfterInitiation>2</DaysAfterInitiation></AbortIncompleteMultipartUpload></Rule>"
        for shelf, days in SHELVES.items()
    )
    marks = (
        f"<Rule><ID>markers</ID><Filter><Prefix>{prefix}/</Prefix></Filter>"
        "<Status>Enabled</Status><Expiration><ExpiredObjectDeleteMarker>true"
        "</ExpiredObjectDeleteMarker></Expiration></Rule>"
    )
    return f"<LifecycleConfiguration {XMLNS}>{rules}{marks}</LifecycleConfiguration>"


def ban(store: Store, project: str) -> str:
    """Политика: этому ключу нельзя удалять копии и менять правила. Остальным ключам проекта —
    можно: иначе сроки не поменял бы уже никто."""
    where = [f"arn:aws:s3:::{store.bucket}", f"arn:aws:s3:::{store.bucket}/*"]
    who = {"AWS": f"arn:aws:iam:::user/{project}:{store.key}"}
    statements = [
        {"Sid": sid, "Effect": "Deny", "Principal": who, "Action": actions, "Resource": where}
        for sid, actions in (("NoDelete", DELETING), ("NoChange", CHANGING))
    ]
    return json.dumps({"Version": "2012-10-17", "Statement": statements})


def project_of(store: Store) -> str:
    """Номер проекта для политики — из ответа хранилища: владелец бакетов."""
    root = Store(store.endpoint, "", store.key, store.secret, store.region, store.prefix)
    owner = _tag(store.must("номер проекта", root.ask("GET")).body, "ID")
    name = f"p{owner}" if owner.isdigit() else owner
    if not re.fullmatch(r"p\d+", name):
        raise RefusedError("номер проекта в ответе хранилища не вида p<число> — запрет не ставлю")
    return name


def state(store: Store) -> list[str]:
    said = [f"версии: {_tag(store.ask('GET', versioning='').body, 'Status') or 'выключены'}"]
    shelves = store.ask("GET", lifecycle="")
    for rule in re.findall(r"<Rule>.*?</Rule>", shelves.body, re.S):
        days, old = _tag(rule, "Days"), _tag(rule, "NoncurrentDays")
        if days:
            said.append(f"срок {_tag(rule, 'Prefix')}: {days} дн., прежняя версия ещё {old or '—'}")
    if len(said) == 1:
        said.append("сроки: не заданы")
    policy = store.ask("GET", policy="")
    if policy.code != http.client.OK:
        return [*said, "запрет: не стоит"]
    for rule in json.loads(policy.body)["Statement"]:
        mine = "нынешнему ключу" if store.key in json.dumps(rule["Principal"]) else "другому ключу"
        said.append(f"запрет {mine}: {', '.join(name[3:] for name in rule['Action'])}")
    return said


def probe(store: Store) -> list[tuple[str, bool]]:
    """Запрет — делом. Попытки поменять правила пишут то же, что стоит сейчас (или ставит
    `set`): если запрета нет, проба это покажет, но ничего не испортит и сама его не поставит."""
    name = f"{store.prefix}/probe/{datetime.now(UTC):%Y%m%d-%H%M%S}.txt"
    store.must("пробный файл", store.ask("PUT", name, "первая запись"))
    first = _tag(store.ask("GET", versions="", prefix=name).body, "VersionId")
    refused = http.client.FORBIDDEN
    done = [
        ("файл удалить нельзя", store.ask("DELETE", name).code == refused),
        ("версию удалить нельзя", store.ask("DELETE", name, versionId=first).code == refused),
    ]
    store.must("перезапись", store.ask("PUT", name, "вторая запись"))
    before = store.ask("GET", name, versionId=first).body
    policy = store.ask("GET", policy="")
    return [
        *done,
        ("прежняя запись цела после перезаписи", before == "первая запись"),
        ("версии не выключить", store.ask("PUT", "", versions_on(), versioning="").code == refused),
        (
            "сроки не поменять",
            store.ask("PUT", "", terms(store.prefix), lifecycle="").code == refused,
        ),
        (
            "запрет не снять",
            policy.code == http.client.OK
            and store.ask("PUT", "", policy.body, policy="").code == refused,
        ),
    ]


def run(command: str, store: Store) -> tuple[list[str], bool]:
    if command == "set":
        store.must("версии", store.ask("PUT", "", versions_on(), versioning=""))
        store.must("сроки", store.ask("PUT", "", terms(store.prefix), lifecycle=""))
    if command == "lock":
        store.must("запрет", store.ask("PUT", "", ban(store, project_of(store)), policy=""))
    if command == "probe":
        checks = probe(store)
        return [f"{'✓' if ok else '✗'} {what}" for what, ok in checks], all(ok for _, ok in checks)
    return state(store), True


def main(argv: list[str], settings: TextIO) -> int:
    known = len(argv) == 1 and argv[0] in ("state", "set", "lock", "probe")
    if not known or settings.isatty():
        print(__doc__)
        return 2
    try:
        store = Store.of(settings.read())
    except RefusedError as exc:
        print(f"ОТКАЗ: {exc}", file=sys.stderr)
        return 1
    try:
        said, good = run(argv[0], store)
    except (RefusedError, OSError, http.client.HTTPException) as exc:
        print(store.hide(f"ОТКАЗ: {exc}"), file=sys.stderr)
        return 1
    print(store.hide("\n".join(said)))
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin))
