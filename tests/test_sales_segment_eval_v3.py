"""Eval судьи сегмента под v3: случаи «не видно», посредники, язык, текст главной; порча новых
правил, классы ложных «отказ», доли полос по варианту (b), случаи без разметки и дочитывание
главных тем же кодом, что у прогона.

Модель — «оракул» из `test_sales_segment_eval.py`: отвечает решением человека тем, что разрешает
промпт. Сеть сайтов — подставным транспортом. Домены и тексты выдуманы.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest
from backend.config import sales as sales_cfg
from backend.features.sales import segment_judge as sj
from backend.features.sales import segment_language as sl
from backend.features.sales.segment_models import Lane
from scripts import eval_sales_segment as ev
from scripts import eval_sales_segment_home as eh
from scripts.eval_sales_segment_metrics import Result, metrics
from tests.test_sales_segment_eval import SYNTHETIC, Capture, Oracle, use


def _language_cut(cases: list[dict[str, Any]]) -> set[str]:
    """Сайты, которым язык назван буквами и чужой: их режет код, модель не зовётся. Язык без своих
    букв («unnamed») — модель спрашивается раньше: вид сайта решает прежде языка."""
    return {
        c["host"]
        for c in cases
        if "language" in c["tags"] and "unnamed" not in c["tags"] and c["expect"] == "no"
    }


#: Сайты синтетики, которые режет сверка языка (`_language_cut`).
LANGUAGE_CUT = _language_cut(SYNTHETIC)


@pytest.fixture
def oracle(monkeypatch: pytest.MonkeyPatch) -> Oracle:
    fake = Oracle(SYNTHETIC)
    use(monkeypatch, fake)
    return fake


def test_synthetic_covers_the_v3_rules_in_many_niches_and_scripts() -> None:
    tags = Counter(tag for case in SYNTHETIC for tag in case["tags"])
    for tag in ("unseen", "in-addition", "contradiction", "intermediary", "intermediary-lookalike",
                "home-text", "language", "bilingual", "names", "rtl", "unspaced"):  # fmt: skip
        assert tags[tag] >= 1, tag
    assert tags["intermediary"] >= 5
    assert tags["intermediary-lookalike"] >= 3
    assert tags["unseen"] >= 5
    unseen = {case["hypothesis"] for case in SYNTHETIC if "unseen" in case["tags"]}
    assert len(unseen) >= 5  # «не видно» — в разных нишах и странах, а не под одну
    letters = {case["letters"] for case in SYNTHETIC if "letters" in case}
    assert letters == {"ru", "en"}
    text = " ".join(case["text"] for case in SYNTHETIC if "language" in case["tags"])
    # кириллица (украинская, казахская), латиница (польская), арабское письмо, японское
    assert all(letter in text for letter in "іқłاשღ")
    assert "ソファ" in text
    assert "โรงแรม" in text


def _script(text: str) -> str | None:
    """Главная письменность текста случая."""
    found = Counter(script for char in text if char.isalpha() and (script := sl.script_of(char)))
    return found.most_common(1)[0][0] if found else None


@pytest.mark.parametrize(
    "tag",
    ["unseen", "contradiction", "intermediary", "intermediary-lookalike", "language",
     "foreign-only", "segment-among"],
)  # fmt: skip
def test_every_v3_rule_is_held_in_three_niches_and_three_scripts(tag: str) -> None:
    """Слово владельца: правки универсальные — каждое правило держат случаи из разных ниш и
    письменностей, а не одной ниши или языка живого прогона."""
    cases = [case for case in SYNTHETIC if tag in case["tags"]]

    assert len({case["hypothesis"] for case in cases}) >= 3, tag
    assert len({_script(case["text"]) for case in cases}) >= 3, tag


def test_only_foreign_geography_is_unsure_and_its_pair_with_the_segments_place_is_yes() -> None:
    """Сегмент называет страну работы, а сайт — только другие места: «не понять» (решает человек);
    та же ниша, где место сегмента видно среди других, — «да». Парами, в разных нишах и письменностях."""
    only = [case for case in SYNTHETIC if "foreign-only" in case["tags"]]
    among = [case for case in SYNTHETIC if "segment-among" in case["tags"]]

    # Местный бизнес в другой стране (клиника, отель) — с v4 «нет» или человеку: работает только у себя.
    assert {c["expect"] for c in only if "local" not in c["tags"]} == {"unsure"}
    assert {c["expect"] for c in only if "local" in c["tags"]} == {"no|unsure"}
    assert {case["expect"] for case in among} == {"yes"}
    assert {case["hypothesis"] for case in only} == {case["hypothesis"] for case in among}
    assert len({case["hypothesis"] for case in only}) >= 5


def test_a_language_without_letters_of_its_own_asks_the_model_for_the_kind_first(
    oracle: Oracle, tmp_path: Path
) -> None:
    """Латиница и иероглифы при письмах на кириллице — «не понять», а не отказ; но вид сайта и дело
    решают раньше языка (таблица правил v4): модель спрошена, посредник и другое дело — «нет» на любом
    языке — в двух нишах и двух письменностях."""
    unnamed = [case for case in SYNTHETIC if "unnamed" in case["tags"]]
    middle = {case["id"] for case in unnamed if "intermediary" in case["tags"]}
    out = tmp_path / "run.json"

    assert ev.main(["--out", str(out)]) == 0

    assert len({case["hypothesis"] for case in unnamed}) >= 2
    assert len(middle) >= 2
    assert {case["host"] for case in unnamed} <= set(oracle.asked)
    found = {row["case_id"]: row for row in json.loads(out.read_text("utf-8"))["results"]}
    for case in unnamed:
        row = found[case["id"]]
        if case["id"] in middle:
            assert (case["expect"], row["lane"], row["rule"]) == ("no", "reject", "kind_unwanted")
        else:
            assert (case["expect"], row["lane"], row["rule"]) == (
                "no|unsure",
                "reject",
                "other_business",
            )


def test_a_site_in_another_language_never_reaches_the_model(
    oracle: Oracle, capsys: Capture
) -> None:
    assert ev.main([]) == 0

    assert LANGUAGE_CUT
    assert LANGUAGE_CUT.isdisjoint(oracle.asked)
    assert "mebli-bivep-sample.com" in oracle.asked  # двуязычный, с переключателем на русский
    assert "Вариант (b):" in capsys.readouterr().out


def test_without_the_language_check_those_sites_go_to_the_model(
    oracle: Oracle, capsys: Capture
) -> None:
    """Замер v2: сверки языка не было — сайт на другом языке судила модель."""
    assert ev.main(["--no-language"]) == 0

    assert set(oracle.asked) >= LANGUAGE_CUT


@pytest.mark.parametrize(("rule", "tag"), [("places", "unseen"), ("intermediary", "intermediary")])
def test_a_spoiled_rule_closes_the_gates(
    oracle: Oracle, capsys: Capture, rule: str, tag: str
) -> None:
    """Места судит модель — сайты, где признака сегмента нет, отсечены; без сигналов посредника
    площадки заявок приняты — ворота закрыты, порча поймана словами, ловушки — отдельной строкой.
    Чужая география с v4 — правило кода, а не промпта: её порча — в тестах таблицы правил."""
    assert ev.main(["--spoil", rule]) == 1

    out = capsys.readouterr().out
    assert f"ПОРЧА ПОЙМАНА: без правила «{ev.RULE_WORDS[rule]}»" in out
    traps = sum(tag in case["tags"] for case in SYNTHETIC)
    assert f"({tag}): ложных «принять» " in out
    assert f" из {traps} " in out


def test_the_intermediary_spoil_takes_out_exactly_its_line() -> None:
    prompt = sj.load_prompt()

    spoiled = ev.without_rule(prompt, "intermediary")

    assert ev.RULES["intermediary"] not in spoiled
    assert len(spoiled.splitlines()) == len(prompt.splitlines()) - 1


def _result(
    expect: str, lane: Lane, by: str = "model", kind: str | None = None, rule: str | None = None
) -> Result:
    return Result("c", "h", expect, lane.value, "", None, by, False, 100, {}, (), kind, rule=rule)


def test_false_rejects_are_split_by_who_cut() -> None:
    results = [
        _result("yes", Lane.REJECT, "language"),
        _result("yes", Lane.REJECT, "model", "intermediary"),
        _result("yes|unsure", Lane.REJECT, "model", "own"),
        _result("yes", Lane.REJECT, "rule"),
        _result("yes", Lane.REJECT, "model", "own", "excluded_country"),
        _result("yes", Lane.ACCEPT),
        _result("no", Lane.REJECT, "language"),  # верный отказ — не в счёт
    ]

    found = metrics(results)

    assert found["false_reject_by"] == {
        "segment": 1,
        "language": 1,
        "intermediary": 1,
        "rule": 1,
        "country": 1,
    }
    assert found["false_reject"] == pytest.approx(5 / 6)


def test_lane_shares_count_every_case_and_accuracy_only_labeled_ones() -> None:
    """Вариант (b): «на проверку» — только сомнительные, отказы судьи (модель и язык) — своей
    долей; до варианта (b) на проверку шли и те и другие. Отсев правила — ни там ни там."""
    results = [
        _result("yes", Lane.ACCEPT),
        _result("", Lane.ACCEPT),  # без разметки: судья принял сам, человек не смотрел
        _result("no", Lane.REJECT, "model", "intermediary"),
        _result("no", Lane.REJECT, "language"),
        _result("unsure", Lane.REVIEW),
        _result("no", Lane.REJECT, "rule"),
    ]

    found = metrics(results)

    assert (found["cases"], found["labeled"]) == (6, 5)
    assert found["to_human"] == pytest.approx(1 / 6)
    assert found["would_reject"] == pytest.approx(2 / 6)
    assert found["to_human_shadow"] == pytest.approx(3 / 6)
    assert found["unsure"] == pytest.approx(1 / 5)
    assert found["accept_recall"] == 1.0
    # Вызовы модели — и по сайтам без разметки; язык и правило модель не зовут.
    assert (found["model_calls"], found["tokens_per_call"]) == (4, 150)


# --- набор без разметки и язык набора ------------------------------------------------------------


def _set(tmp_path: Path, cases: list[dict[str, Any]]) -> Path:
    path = tmp_path / "sales_segment_golden.jsonl"
    path.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases), "utf-8")
    return path


def test_an_unlabeled_case_is_judged_only_with_a_tag_the_manifest_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Capture
) -> None:
    """Сайты, которые человек не смотрел (судья принял их сам), судятся ради долей и токенов, но в
    точность не идут; язык писем набора — из манифеста: сайты на чужом языке срезаны до модели."""
    own = [c for c in SYNTHETIC if c["hypothesis"] == "ru-furniture-lang"]
    cases = []
    for n in range(10):
        for case in own:
            copy = {key: value for key, value in case.items() if key != "letters"}
            copy |= {"id": f"{case['id']}-{n}", "host": f"n{n}-{case['host']}"}
            if case["expect"] == "yes" and n % 2:
                copy |= {"expect": None, "tags": ["model-yes-unreviewed"]}
            cases.append(copy)
    path = _set(tmp_path, cases)
    spec = json.loads(ev.MANIFEST.read_text(encoding="utf-8")) | {
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "count": len(cases),
        "letters": "ru",
        "unlabeled_tags": ["model-yes-unreviewed"],
    }
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(spec), encoding="utf-8")
    monkeypatch.setattr(ev, "MANIFEST", manifest)
    oracle = Oracle(cases)
    use(monkeypatch, oracle)
    out_file = tmp_path / "run.json"

    assert ev.main(["--golden", "--out", str(out_file)], golden_dir=str(tmp_path)) == 0

    found = json.loads(out_file.read_text(encoding="utf-8"))["metrics"]
    assert (found["cases"], found["labeled"]) == (40, 30)
    assert found["false_reject"] == 0
    assert "язык писем: ru" in capsys.readouterr().out
    cut = _language_cut(cases)  # своего `letters` у копий нет: срез — по языку манифеста
    assert cut
    assert cut.isdisjoint(oracle.asked)


# --- текст главной к набору ----------------------------------------------------------------------


def test_the_home_text_is_added_from_the_fetched_file_with_the_judges_cap(
    oracle: Oracle, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = next(c for c in SYNTHETIC if c["id"] == "law-in-addition")
    homes = tmp_path / "homes.jsonl"
    rows = [
        {"id": case["id"], "reached": True, "text": "Бюро Вувет · Ведём дела компаний · Запись"},
        {"id": "law-contradiction", "reached": False, "text": "не открылась"},
    ]
    homes.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), "utf-8")
    monkeypatch.setattr(sales_cfg, "SEGMENT_HOME_TEXT_CHARS", 1500)

    assert ev.main(["--home", str(homes), "--home-chars", "20"]) == 0

    [added] = [user for user in oracle.users if "yurist-vuvet-sample.com" in user]
    assert f"{sj.HOME_TEXT}: Бюро Вувет · Ведём" in added
    assert "Ведём дела компаний · Запись" not in added.split(f"{sj.HOME_TEXT}: ", 1)[1]
    [closed] = [user for user in oracle.users if "advokat-zukon-sample.com" in user]
    assert sj.HOME_TEXT not in closed


def test_no_home_takes_the_home_text_out(oracle: Oracle) -> None:
    assert ev.main(["--no-home"]) == 0

    assert not [user for user in oracle.users if f"{sj.HOME_TEXT}:" in user]


def test_the_prompt_file_is_what_the_model_is_asked_with(
    oracle: Oracle, tmp_path: Path, capsys: Capture
) -> None:
    old = tmp_path / "v2.md"
    old.write_text(sj.load_prompt().replace("Rules:", "Rules (old):"), encoding="utf-8")
    out = tmp_path / "run.json"

    ev.main(["--prompt-file", str(old), "--out", str(out)])

    assert oracle.systems
    assert set(oracle.systems) == {old.read_text(encoding="utf-8").strip()}
    assert json.loads(out.read_text(encoding="utf-8"))["prompt_version"] == "file:v2.md"


def test_a_missing_homes_file_is_red_in_words(capsys: Capture) -> None:
    assert ev.main(["--home", "/nonexistent/homes.jsonl"]) == 1

    assert "НАБОР НЕ ПРОЧИТАН: файла главных нет" in capsys.readouterr().out


# --- дочитывание главных: тем же `check_home`, что у прогона -------------------------------------

PAGE = """<html lang="ru"><head><title>Бюро Вувет — юридические услуги</title>
<meta name="description" content="Ведём дела компаний"><script>var x = 1;</script>
<style>.a{color:red}</style></head><body><header>Бюро Вувет · +000 00 00</header>
<nav><a href="/">Главная</a><a href="/uslugi">Услуги</a></nav>
<main><h1>Юридические услуги для бизнеса</h1><p>Договоры, споры и регистрация компаний.</p>
<p>Договоры, споры и регистрация компаний.</p><svg><text>logo</text></svg></main></body></html>"""
STUB = "<html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>"


def test_homes_are_fetched_by_the_runs_own_home_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Capture
) -> None:
    pages = {"yurist-vuvet-sample.com": PAGE, "advokat-zukon-sample.com": STUB}

    def answer(request: httpx.Request) -> httpx.Response:
        html = pages.get(request.url.host.removeprefix("www."))
        if html is None or request.url.path not in ("", "/"):
            return httpx.Response(404, text="нет", request=request)
        return httpx.Response(200, html=html, request=request)

    def client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("timeout", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(answer), **kwargs)

    monkeypatch.setattr(eh, "guarded_client", client)
    cases = [
        c for c in SYNTHETIC if c["id"] in ("law-in-addition", "law-contradiction", "law-unseen")
    ]
    out = tmp_path / "homes.jsonl"

    assert eh.fetched_to(cases, out) == 0

    rows = {row["id"]: row for row in map(json.loads, out.read_text("utf-8").splitlines())}
    assert rows["law-in-addition"]["reached"] is True
    assert rows["law-in-addition"]["text"] == (
        "Бюро Вувет · +000 00 00 · Юридические услуги для бизнеса · "
        "Договоры, споры и регистрация компаний."
    )
    assert (rows["law-contradiction"]["reached"], rows["law-contradiction"]["text"]) == (False, "")
    assert "заглушка" in rows["law-contradiction"]["error"]
    assert (rows["law-unseen"]["reached"], rows["law-unseen"]["text"]) == (False, "")
    assert "Главных дочитано: 1 из 3, с текстом 1" in capsys.readouterr().out


def test_homes_are_asked_in_the_letters_of_the_case_else_of_the_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Главная дочитывается на языке писем, как у прогона (`run.language`): язык случая, иначе
    набора (`--letters`, у живого набора — поле манифеста) — тем же правилом, что у судьи eval.
    Сайт с версиями по языку браузера иначе отдал бы eval английскую главную, а прогону — на языке
    писем. Языка нет ни у случая, ни у набора — прежний английский заголовок."""
    asked: list[tuple[str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append((request.url.host, request.headers["Accept-Language"]))
        return httpx.Response(200, html=PAGE, request=request)

    def client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("timeout", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(answer), **kwargs)

    monkeypatch.setattr(eh, "guarded_client", client)
    own = next(case for case in SYNTHETIC if case.get("letters") == "ru")
    bare = next(case for case in SYNTHETIC if "letters" not in case)
    path = tmp_path / "set.jsonl"
    path.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in (own, bare)), "utf-8")

    assert ev.main([str(path), "--fetch-home", str(tmp_path / "a.jsonl"), "--letters", "el"]) == 0
    assert set(asked) == {(own["host"], "ru,en;q=0.9"), (bare["host"], "el,en;q=0.9")}

    asked.clear()
    assert ev.main([str(path), "--fetch-home", str(tmp_path / "b.jsonl")]) == 0
    assert set(asked) == {(own["host"], "ru,en;q=0.9"), (bare["host"], "en-US,en;q=0.9")}
