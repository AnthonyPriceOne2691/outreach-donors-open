"""Бэкап с копией вне машины: `scripts/backup.sh` и `scripts/offsite.sh`.

Скрипты запускаются настоящим bash с подставными `docker`, `curl` и `age`
(`tests/ops_fakes.py`). Вопросы теста: что сочтено отказом, что ушло
в тревогу, где лежит копия после каждого исхода, не уехала ли она открытой
и не утёк ли ключ хранилища, ключ расшифровки или токен бота в аргументы
и вывод. Живая выгрузка в хранилище
и восстановление из неё проверяются отдельно — настоящим rclone и базой.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from tests.ops_fakes import ROOT, Host

SECRET = "s3-secret-value-for-tests"
TOKEN = "555:bot-token-for-tests"
#: Закрытый ключ, которым подставной age открывает зашифрованное для `age1owner`.
IDENTITY = "AGE-SECRET-KEY-1OWNER"

STORAGE = f"""
# хранилище копий
BACKUP_S3_ENDPOINT=https://acc123.r2.cloudflarestorage.com
BACKUP_S3_BUCKET=outreach-backups
BACKUP_S3_ACCESS_KEY_ID=key-id-for-tests
BACKUP_S3_SECRET="{SECRET}"
BACKUP_AGE_RECIPIENT=age1owner
"""

BOT = f"""
ALERT_TELEGRAM_BOT_TOKEN={TOKEN}
ALERT_TELEGRAM_CHAT_ID=-100500
"""


@pytest.fixture
def host(tmp_path: Path) -> Host:
    """Машина, на которой всё настроено: хранилище в `.env.ops`, бот в `.env`.
    Каталог копий — с пробелом в пути, как у рабочей копии разработки."""
    machine = Host(tmp_path).install()
    machine.write_settings(".env.ops", STORAGE)
    machine.write_settings(".env", BOT)
    machine.env["BACKUP_DIR"] = str(tmp_path / "копии бэкапа")
    return machine


def _copies(host: Host) -> list[str]:
    folder = Path(host.env["BACKUP_DIR"])
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def _rclone(host: Host) -> list[dict[str, object]]:
    return [c for c in host.calls("docker") if str(c["key"]).startswith("rclone")]


def _made(host: Host, name: str) -> Path:
    """Готовая копия с заданным именем — чтобы выбрать её дату."""
    copy = Path(host.env["BACKUP_DIR"]) / name
    copy.mkdir(parents=True)
    (copy / "outreach.dump").write_bytes(b"PGDMP-made-up")
    (copy / "alembic_version.txt").write_text("5946299ccd9a\n")
    return copy


def _shelves(host: Host) -> list[str]:
    """Куда копировали, без бакета и папки проекта: `daily/<имя>`."""
    root = "offsite:outreach-backups/outreach-donors/"
    return [
        arg.removeprefix(root)
        for call in _rclone(host)
        if call["key"] == "rclone copy"
        for arg in call["argv"]  # type: ignore[attr-defined]
        if arg.startswith(root)
    ]


def _leaks(host: Host, done: object, *secrets: str) -> list[str]:
    """Где нашёлся секрет: в выводе скрипта или в аргументах команд."""
    found = []
    for secret in secrets:
        if secret in str(getattr(done, "stdout", "")) + str(getattr(done, "stderr", "")):
            found.append(f"{secret} в выводе")
        for call in host.calls():
            if any(secret in arg for arg in call["argv"]):
                found.append(f"{secret} в аргументах {call['tool']}")
    return found


class TestUpload:
    def test_copy_goes_to_the_storage_and_is_checked_there(self, host: Host) -> None:
        done = host.run("backup.sh")

        assert done.returncode == 0, done.stderr
        [stamp] = _copies(host)
        calls = _rclone(host)
        put = ["rclone copy", "rclone check"]
        assert [c["key"] for c in calls] == ["rclone lsf", *put, "rclone lsf", *put], (
            "проба хранилища, дневная полка, нет ли уже недельной, недельная; "
            "после каждого копирования — сверка с хранилищем"
        )
        remote = f"offsite:outreach-backups/outreach-donors/daily/{stamp}"
        assert calls[1]["argv"][-4:-2] == ["/backup", remote]
        assert calls[2]["argv"][-4:] == ["check", "/backup", remote, "--one-way"]
        sealed = f"{host.env['BACKUP_DIR']}/.{stamp}.sealed"
        assert calls[1]["listed"][f"{sealed}:/backup:ro"] == [
            "README.txt",
            "alembic_version.txt",
            "outreach.dump.age",
        ], "в хранилище уезжает готовая копия, и дамп в ней — только зашифрованный"
        [seal] = host.calls("age")
        assert seal["argv"][:2] == ["-r", "age1owner"]
        assert not Path(sealed).exists(), "зашифрованная копия на диске не копится"
        assert host.alerts() == [], "удачный бэкап молчит"
        assert "Копия ушла во внешнее хранилище" in done.stdout

    def test_storage_key_travels_by_name_not_by_value(self, host: Host) -> None:
        """Аргументы `docker run` видны в `ps` любому на машине: ключ едет
        в контейнер окружением, а в аргументах — только имя переменной."""
        done = host.run("backup.sh")

        assert done.returncode == 0, done.stderr
        for call in _rclone(host):
            assert "RCLONE_CONFIG_OFFSITE_SECRET_ACCESS_KEY" in call["argv"]
            assert call["secret_in_env"] == SECRET
        assert _leaks(host, done, SECRET, TOKEN) == []

    @pytest.mark.parametrize("locale", ["C", "C.UTF-8"])
    @pytest.mark.parametrize("failing", ["rclone copy", "rclone check"])
    def test_upload_or_check_failure_is_a_failed_backup_and_one_alert(
        self, host: Host, failing: str, locale: str
    ) -> None:
        """Копия легла не целиком — это не «бэкап с замечанием», а бэкап,
        которого вне машины нет. Локальная копия при этом остаётся.

        В двух локалях: у крона C, у человека UTF-8. 28.09.2026 живая
        проверка в UTF-8 нашла, что тревога об отказе падала сама —
        bash 3.2 читал `$STEP»` как другое имя."""
        host.locale = locale
        host.scenario[failing] = {"code": 1, "err": "ERROR : outreach.dump: file not found\n"}

        done = host.run("backup.sh")

        assert done.returncode != 0
        assert len(_copies(host)) == 1, "локальная копия остаётся — ей откатываются"
        [alert] = host.alerts()
        assert alert.startswith("🔴 <b>outreach-donors · бэкап НЕ снят или не уехал с машины</b>")
        assert "Шаг «выгрузка»" in alert
        assert "file not found" in alert, "причина из вывода rclone — в тревоге"
        assert _leaks(host, done, SECRET, TOKEN) == []

    def test_silent_storage_is_named_by_its_own_reason(self, host: Host) -> None:
        """При недоступном адресе копирование у rclone кончается словами
        «is a file not a directory» — тревога с чужой причиной. Проба перед
        копированием называет настоящую."""
        host.scenario["rclone lsf"] = {
            "code": 1,
            "err": "NOTICE: Failed to lsf: dial tcp: lookup acc123.r2.cloudflarestorage.com: no such host\n",
        }

        done = host.run("backup.sh")

        assert done.returncode != 0
        assert [c["key"] for c in _rclone(host)] == ["rclone lsf"], (
            "копировать некуда — и не пробуем"
        )
        [alert] = host.alerts()
        assert "хранилище не отвечает или не пускает" in alert
        assert "no such host" in alert

    def test_without_storage_the_copy_stays_and_says_so(self, host: Host) -> None:
        """Хранилище не настроено: бэкап снят, выгрузки нет — и об этом
        говорится вслух, а не молчанием."""
        host.write_settings(".env.ops", "")

        done = host.run("backup.sh")

        assert done.returncode == 0
        assert _rclone(host) == []
        assert "Выгрузка не настроена — копия осталась на этой же машине" in done.stderr
        [alert] = host.alerts()
        assert alert.startswith(
            "🟡 <b>outreach-donors · бэкап снят, но остался на этой же машине</b>"
        )

    def test_empty_upload_in_the_environment_switches_it_off_once(self, host: Host) -> None:
        host.env["BACKUP_UPLOAD"] = ""

        done = host.run("backup.sh")

        assert done.returncode == 0
        assert _rclone(host) == []
        assert "копия осталась на этой же машине" in done.stderr

    def test_own_upload_command_gets_the_path_whole(self, host: Host, tmp_path: Path) -> None:
        """Своя команда выгрузки заменяет хранилище, а путь с пробелом
        приходит ей одним аргументом."""
        seen = tmp_path / "выгружено.txt"
        host.env["BACKUP_UPLOAD"] = f"printf '%s' {{}} > '{seen}'"

        done = host.run("backup.sh")

        assert done.returncode == 0, done.stderr
        [stamp] = _copies(host)
        assert seen.read_text() == f"{host.env['BACKUP_DIR']}/{stamp}"
        assert _rclone(host) == []

    def test_dump_does_not_swallow_the_callers_script(self, host: Host) -> None:
        """`exec -T` пересылает в контейнер stdin скрипта. Бэкап, запущенный
        из выкатки, которую кормят через stdin (`ssh … bash -s < выкатка.sh`),
        отдавал pg_dump её остаток, и всё после бэкапа молча не выполнялось.
        Найдено живой проверкой 28.09.2026."""
        done = host.run("backup.sh", stdin="docker compose pull && docker compose up -d\n")

        assert done.returncode == 0, done.stderr
        execs = [c for c in host.calls("docker") if str(c["key"]).startswith("compose exec")]
        assert [c["key"] for c in execs] == ["compose exec pg_dump", "compose exec psql"]
        assert [c["stdin"] for c in execs] == ["", ""], "остаток вызывающего не ушёл в контейнер"


class TestShelves:
    """Каждая копия — на дневную полку, раз в семь дней — ещё и на недельную.
    Сроки полок держит правило бакета, поэтому путь здесь и решает, сколько
    копия проживёт."""

    @pytest.mark.parametrize(
        ("name", "weekly", "kept"),
        [
            ("2026-12-16-030005", "", True),
            ("2026-12-16-030005", "2026-12-09-030005/\n", True),
            ("2026-12-16-030005", "2026-12-10-030005/\n", False),
            ("2026-12-16-030005", "2026-12-15-235959/\n2026-12-08-030005/\n", False),
            ("2027-01-06-030005", "2026-12-30-030005/\n", True),
            ("2027-01-05-030005", "2026-12-30-030005/\n", False),
            ("2028-03-07-030005", "2028-02-29-030005/\n", True),
            ("2028-03-06-030005", "2028-02-29-030005/\n", False),
            ("2026-12-16-030005", "заметка/\n", True),
        ],
    )
    def test_weekly_shelf_gets_a_copy_every_seven_days(
        self, host: Host, name: str, weekly: str, kept: bool
    ) -> None:
        """Сорвалась ночь — недельной станет следующая копия: считаются дни
        от последней недельной, а не «сегодня воскресенье»."""
        host.scenario["rclone lsf weekly"] = {"out": weekly}

        done = host.run("offsite.sh", "upload", str(_made(host, name)))

        assert done.returncode == 0, done.stderr
        assert _shelves(host) == [f"daily/{name}", *([f"weekly/{name}"] if kept else [])]

    def test_first_weekly_copy_goes_to_a_shelf_that_is_not_there_yet(self, host: Host) -> None:
        host.scenario["rclone lsf weekly"] = {"code": 3, "err": "directory not found\n"}

        done = host.run("offsite.sh", "upload", str(_made(host, "2026-12-16-030005")))

        assert done.returncode == 0, done.stderr
        assert _shelves(host) == ["daily/2026-12-16-030005", "weekly/2026-12-16-030005"]

    def test_unreadable_weekly_shelf_is_a_failure_not_a_guess(self, host: Host) -> None:
        host.scenario["rclone lsf weekly"] = {"code": 1, "err": "AccessDenied\n"}

        done = host.run("backup.sh")

        assert done.returncode != 0
        assert len(_shelves(host)) == 1, "дневная уже в хранилище"
        [alert] = host.alerts()
        assert "недельная полка не читается" in alert

    def test_copy_without_a_date_in_its_name_is_refused(self, host: Host) -> None:
        done = host.run("offsite.sh", "upload", str(_made(host, "старая-копия")))

        assert done.returncode != 0
        assert "начинается не с даты" in done.stderr
        assert _rclone(host) == []

    @pytest.mark.parametrize(
        ("missing", "found"),
        [
            ([], "daily/"),
            (["daily/"], "weekly/"),
            (["daily/", "weekly/"], ""),
        ],
    )
    def test_fetch_finds_the_copy_on_any_shelf(
        self, host: Host, tmp_path: Path, missing: list[str], found: str
    ) -> None:
        """Человек называет копию по дате, а не по полке; копии до 16.12.2026
        лежат без полки."""
        name = "2026-12-15-114643"
        for shelf in missing:
            host.scenario[f"rclone lsf {shelf}{name}"] = {"code": 3}
        host.scenario.setdefault(f"rclone lsf {found}{name}", {"out": "outreach.dump.age\n"})

        done = host.run("offsite.sh", "fetch", name, str(tmp_path / "сюда"))

        assert done.returncode == 0, done.stderr
        assert _shelves(host) == [f"{found}{name}"]

    def test_fetch_of_a_copy_that_is_nowhere_says_so(self, host: Host, tmp_path: Path) -> None:
        name = "2020-01-01-000000"
        host.scenario[f"rclone lsf daily/{name}"] = {"code": 3}

        done = host.run("offsite.sh", "fetch", name, str(tmp_path / "сюда"))

        assert done.returncode != 0
        assert "в хранилище нет" in done.stderr
        assert _shelves(host) == []


class TestFailuresBeforeUpload:
    def test_failed_dump_is_an_alert_and_leaves_nothing_half_made(self, host: Host) -> None:
        host.scenario["compose exec pg_dump"] = {
            "code": 1,
            "err": "pg_dump: error: connection to server failed: FATAL: the database system is starting up\n",
        }

        done = host.run("backup.sh")

        assert done.returncode != 0
        assert _copies(host) == [], "ни копии, ни недоснятого каталога"
        assert _rclone(host) == [], "выгружать нечего"
        [alert] = host.alerts()
        assert "Шаг «дамп базы»" in alert
        assert "the database system is starting up" in alert

    def test_text_instead_of_an_archive_is_not_a_backup(self, host: Host) -> None:
        """`exec` отдал в stdout текст ошибки, а код — ноль: без проверки
        подписи PGDMP такой «бэкап» нашёлся бы в день восстановления."""
        host.scenario["compose exec pg_dump"] = {"code": 0, "out": "Error: no such service\n"}

        done = host.run("backup.sh")

        assert done.returncode != 0
        assert _copies(host) == []
        [alert] = host.alerts()
        assert "не похож на архив pg_dump" in alert

    def test_silent_compose_is_named_as_such(self, host: Host) -> None:
        host.scenario["compose ps running"] = {
            "code": 1,
            "err": "Cannot connect to the Docker daemon at unix:///var/run/docker.sock\n",
        }

        done = host.run("backup.sh")

        assert done.returncode != 0
        [alert] = host.alerts()
        assert "docker compose не отвечает" in alert
        assert "Cannot connect to the Docker daemon" in alert

    def test_unconfigured_bot_does_not_hide_the_failure(self, host: Host) -> None:
        """Бот не настроен: бэкап всё равно падает с кодом, а о несостоявшейся
        тревоге — громкая строка в журнале крона."""
        host.write_settings(".env", "")
        host.scenario["rclone check"] = {"code": 1}

        done = host.run("backup.sh")

        assert done.returncode != 0
        assert host.alerts() == []
        assert "ТРЕВОГА НЕ ОТПРАВЛЕНА" in done.stderr
        assert "бэкап НЕ снят" in done.stderr, "текст тревоги не пропадает вместе с ней"


def test_no_variable_runs_into_a_letter() -> None:
    """`$ИМЯ` вплотную к букве не латиницей — в скобки: bash 3.2 в локали UTF-8
    берёт первый байт буквы в имя, и под `set -u` скрипт падает на пустом
    месте. Правило проверяется здесь, а не помнится."""
    pattern = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*(?=[^\x00-\x7f])")
    found = [
        f"{script.name}:{number}: {line.strip()[:80]}"
        for script in sorted((ROOT / "scripts").glob("*.sh"))
        for number, line in enumerate(script.read_text(encoding="utf-8").splitlines(), 1)
        if not line.lstrip().startswith("#") and pattern.search(line)
    ]
    assert found == [], "взять в скобки: ${ИМЯ}"


class TestFetch:
    def test_fetch_downloads_checks_and_names_the_next_step(
        self, host: Host, tmp_path: Path
    ) -> None:
        into = tmp_path / "восстановление"

        done = host.run("offsite.sh", "fetch", "2026-09-27-030000", str(into))

        assert done.returncode == 0, done.stderr
        assert (into / "2026-09-27-030000" / "outreach.dump.age").exists()
        assert not (into / "2026-09-27-030000" / "outreach.dump").exists(), "ключ ещё не введён"
        assert not (into / "2026-09-27-030000.partial").exists()
        calls = _rclone(host)
        assert [c["key"] for c in calls] == ["rclone lsf"] * 2 + ["rclone copy", "rclone check"]
        assert calls[3]["argv"][-3:-1] == [
            "offsite:outreach-backups/outreach-donors/daily/2026-09-27-030000",
            "/restore/2026-09-27-030000.partial",
        ]
        assert f"scripts/offsite.sh unseal {into}/2026-09-27-030000" in done.stdout

    def test_fetch_that_does_not_check_out_is_not_offered_for_restore(
        self, host: Host, tmp_path: Path
    ) -> None:
        host.scenario["rclone check"] = {"code": 1, "err": "ERROR : 1 differences found\n"}
        into = tmp_path / "восстановление"

        done = host.run("offsite.sh", "fetch", "2026-09-27-030000", str(into))

        assert done.returncode != 0
        assert not (into / "2026-09-27-030000").exists()
        assert "не восстанавливать" in done.stderr

    def test_fetch_never_overwrites_a_copy(self, host: Host, tmp_path: Path) -> None:
        into = tmp_path / "восстановление"
        (into / "2026-09-27-030000").mkdir(parents=True)

        done = host.run("offsite.sh", "fetch", "2026-09-27-030000", str(into))

        assert done.returncode != 0
        assert "уже есть" in done.stderr
        assert _rclone(host) == []

    def test_list_shows_the_dumps(self, host: Host) -> None:
        host.scenario["rclone lsl"] = {
            "out": "  4096 2026-09-27 03:00:12.000000000 2026-09-27-030000/outreach.dump.age\n"
        }

        done = host.run("offsite.sh", "list")

        assert done.returncode == 0
        assert "2026-09-27-030000/outreach.dump.age" in done.stdout


class TestSealing:
    """Наружу — только зашифрованное: ключ хранилища лежит на сервере, а в дампе — переписка."""

    @pytest.mark.parametrize(
        "recipient", ["", "BACKUP_AGE_RECIPIENT=\n", 'BACKUP_AGE_RECIPIENT=" "\n']
    )
    def test_without_a_public_key_nothing_leaves_the_machine(
        self, host: Host, recipient: str
    ) -> None:
        plain = STORAGE.replace("BACKUP_AGE_RECIPIENT=age1owner\n", recipient)
        host.write_settings(".env.ops", plain)

        done = host.run("backup.sh")

        assert done.returncode != 0
        assert _rclone(host) == [], "открытая копия не уехала, хранилище даже не спрошено"
        assert len(_copies(host)) == 1, "локальная копия остаётся"
        [alert] = host.alerts()
        assert "не задан BACKUP_AGE_RECIPIENT" in alert

    def test_private_key_in_the_settings_is_refused_and_not_printed(self, host: Host) -> None:
        """Перепутать ключи легко: закрытый на сервере открыл бы все копии."""
        host.write_settings(".env.ops", STORAGE.replace("age1owner", IDENTITY))

        done = host.run("backup.sh")

        assert done.returncode != 0
        assert [c["key"] for c in _rclone(host)] == ["rclone lsf"]
        assert "не открытый ключ age" in done.stderr
        assert _leaks(host, done, IDENTITY) == []
        assert IDENTITY not in str(host.alerts())

    @pytest.mark.parametrize(
        ("answer", "words"),
        [
            ({"code": 1, "err": "age: error: no space left on device\n"}, "дамп не зашифрован"),
            ({"plain": True}, "не файл age"),
        ],
    )
    def test_failed_sealing_uploads_nothing(
        self, host: Host, answer: dict[str, object], words: str
    ) -> None:
        host.scenario["age seal"] = answer

        done = host.run("backup.sh")

        assert done.returncode != 0
        assert [c["key"] for c in _rclone(host)] == ["rclone lsf"], "копирования не было"
        assert words in done.stderr
        assert len(_copies(host)) == 1, "остались только сама копия, без зашифрованной половины"

    def test_without_age_the_refusal_names_the_package(self, host: Host) -> None:
        (host.bin / "age").unlink()
        host.env["PATH"] = f"{host.bin}:/usr/bin:/bin"

        done = host.run("backup.sh")

        assert done.returncode != 0
        assert "apt install age" in done.stderr
        assert [c["key"] for c in _rclone(host)] == ["rclone lsf"]

    def test_every_public_key_gets_its_own_access(self, host: Host) -> None:
        host.env["BACKUP_AGE_RECIPIENT"] = "age1owner age1second"

        done = host.run("backup.sh")

        assert done.returncode == 0, done.stderr
        [seal] = host.calls("age")
        assert seal["argv"][:4] == ["-r", "age1owner", "-r", "age1second"]


class TestUnseal:
    @pytest.fixture
    def fetched(self, host: Host, tmp_path: Path) -> Path:
        """Скачанная и сверенная копия: дамп в ней ещё зашифрован."""
        into = tmp_path / "восстановление"
        assert host.run("offsite.sh", "fetch", "2026-09-27-030000", str(into)).returncode == 0
        return into / "2026-09-27-030000"

    def test_owner_key_opens_the_dump_and_stays_out_of_sight(
        self, host: Host, fetched: Path
    ) -> None:
        done = host.run("offsite.sh", "unseal", str(fetched), stdin=f"{IDENTITY}\n")

        assert done.returncode == 0, done.stderr
        assert (fetched / "outreach.dump").read_bytes() == b"PGDMP-from-storage"
        assert (fetched / "outreach.dump").stat().st_mode & 0o077 == 0, "читает только владелец"
        assert f"scripts/restore.sh {fetched}" in done.stdout
        assert _leaks(host, done, IDENTITY) == []

    def test_wrong_key_leaves_no_half_open_dump(self, host: Host, fetched: Path) -> None:
        done = host.run("offsite.sh", "unseal", str(fetched), stdin="AGE-SECRET-KEY-1OTHER\n")

        assert done.returncode != 0
        assert "ключ не тот или файл испорчен" in done.stderr
        assert sorted(p.name for p in fetched.iterdir()) == [
            "alembic_version.txt",
            "outreach.dump.age",
        ]

    def test_empty_key_is_a_refusal(self, host: Host, fetched: Path) -> None:
        done = host.run("offsite.sh", "unseal", str(fetched))

        assert done.returncode != 0
        assert "закрытый ключ не введён" in done.stderr

    def test_opened_copy_is_not_opened_over(self, host: Host, fetched: Path) -> None:
        (fetched / "outreach.dump").write_bytes(b"PGDMP-was-here")

        done = host.run("offsite.sh", "unseal", str(fetched), stdin=f"{IDENTITY}\n")

        assert done.returncode != 0
        assert (fetched / "outreach.dump").read_bytes() == b"PGDMP-was-here"


class TestStorageSettings:
    @pytest.mark.parametrize(
        ("endpoint", "provider", "region"),
        [
            ("https://acc123.r2.cloudflarestorage.com", "Cloudflare", "auto"),
            ("https://s3.eu-central-003.backblazeb2.com", "Other", "eu-central-003"),
        ],
    )
    def test_provider_and_region_follow_the_endpoint(
        self, host: Host, endpoint: str, provider: str, region: str
    ) -> None:
        """Адрес человек копирует из кабинета целиком, а поставщика и регион
        легко перепутать: B2 подписывает запросы своим регионом из адреса."""
        host.env["BACKUP_S3_ENDPOINT"] = endpoint

        host.run("offsite.sh", "list")

        [call] = _rclone(host)
        assert call["env"]["RCLONE_CONFIG_OFFSITE_PROVIDER"] == provider
        assert call["env"]["RCLONE_CONFIG_OFFSITE_REGION"] == region

    def test_unconfigured_storage_names_what_is_missing(self, host: Host) -> None:
        host.write_settings(".env.ops", "BACKUP_S3_BUCKET=outreach-backups\n")

        done = host.run("offsite.sh", "list")

        assert done.returncode != 0
        assert "BACKUP_S3_ENDPOINT" in done.stderr
        assert "BACKUP_S3_SECRET" in done.stderr
        assert "BACKUP_S3_BUCKET" not in done.stderr.split("не заданы:")[1]
        assert _rclone(host) == []
