"""Аргументы команд прогона, демонстрации и поиска контактов для консоли outreach."""

from __future__ import annotations

import argparse


def add_run(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Зарегистрировать прогон с явным флагом подтверждения."""
    run = sub.add_parser("run", help="прогон: выдача, отбор доноров, сохранение")
    run.add_argument("--keywords", required=True, help="файл со списком ключей, по одному в строке")
    run.add_argument("--country", required=True, help="код страны ISO-2, например us")
    run.add_argument(
        "--depth", type=int, default=1, help="страниц выдачи по десять (по умолчанию 1)"
    )
    run.add_argument("--cap", type=int, help="потолок расхода на прогон, юнитов")
    run.add_argument("--yes", action="store_true", help="не спрашивать подтверждения")


def add_demo_seed(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Зарегистрировать создание и удаление демонстрационных данных."""
    demo = sub.add_parser(
        "demo-seed",
        help="выдуманные домены рассылки и переписка — чтобы посмотреть экраны",
    )
    demo.add_argument(
        "--clear",
        action="store_true",
        help="убрать выдуманные данные (всё на .example.test), не трогая остальные",
    )


def add_contacts(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Зарегистрировать параметры поиска контактов."""
    contacts = sub.add_parser("contacts", help="поиск контактов подходящим донорам")
    contacts.add_argument(
        "--limit", type=int, default=100, help="сколько доноров взять за раз (по умолчанию 100)"
    )
    contacts.add_argument(
        "--no-paid",
        action="store_true",
        help="только бесплатные ступени: MX, страницы (и RDAP, если включена)",
    )
    contacts.add_argument(
        "--browser",
        action="store_true",
        help="ступень браузера для сайтов, которые не открылись обычным запросом",
    )
    contacts.add_argument(
        "--paid-first",
        action="store_true",
        help="сначала платный сервис, добор скрейпером: быстрее, но платных запросов больше",
    )
