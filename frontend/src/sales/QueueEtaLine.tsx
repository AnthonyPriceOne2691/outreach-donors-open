/**
 * Прогноз для первых писем, уже стоящих в очереди всех гипотез. Будущая сборка и письма,
 * требующие исправления, в срок не входят. Подробности — на вкладке «Рассылка».
 *
 * День — из прогноза рассылки (`queue_eta.day`), тем же ответом и ключом кэша, что у вкладки
 * «Рассылка» (`useSalesForecast`): срок на двух вкладках — одно число. Прогноза нет (не пришёл,
 * отказ) или срока нет (очередь пуста, письма не уходят) — нет и строки: почему, говорит вкладка
 * «Рассылка», а на очереди причины не уйти — свои, словами сервера (подключение, цепочки).
 */

import { Anchor, Text } from '@mantine/core';
import { Link } from 'react-router-dom';

import { salesTabLink } from './leadFilters';
import { dayLabel, useSalesForecast } from './mailingData';

interface MailingLinkProps {
  hypothesis: number | null;
  children: string;
}

/** Подчёркивание и цвет чернил сохраняют контраст ссылки на светлом фоне. */
export function MailingLink({ hypothesis, children }: MailingLinkProps) {
  return (
    <Anchor
      component={Link}
      to={salesTabLink('mailing', hypothesis)}
      size="sm"
      fw={500}
      c="var(--ink)"
      underline="always"
      className="inkLink"
    >
      {children}
    </Anchor>
  );
}

export function QueueEtaLine({ hypothesis }: { hypothesis: number | null }) {
  const forecast = useSalesForecast();
  const view = forecast.data;
  if (view === undefined || view.queue_eta.day === null) return null;
  const day = view.queue_eta.day;
  return (
    <Text size="sm" px="md" className="queueEta">
      Прогноз для первых писем, которые уже в очереди всех гипотез, — к {dayLabel(day)}.
      {(view.queued_stuck?.letters ?? 0) > 0 && ' Письма, требующие исправления, не учтены.'}
      {view.paused !== null && ' Срок верен при условии снятия паузы.'}{' '}
      <MailingLink hypothesis={hypothesis}>подробнее в «Рассылке»</MailingLink>
    </Text>
  );
}
