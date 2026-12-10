/**
 * Доставка нашего письма в ленте переписки: галочки под письмом и строка о том, что почта сказала
 * о доставке (`letters/deliveryLine.ts`, 29.10.2026). Своим файлом: лента (`ThreadFeed.tsx`) у
 * потолка длины.
 */

import { Badge, Group, Text } from '@mantine/core';
import { IconCheck, IconChecks, IconClock } from '@tabler/icons-react';

import { MESSAGE_STATUSES } from '../api/labels';
import type { MessageStatus } from '../api/types';
import { deliveryLine } from '../letters/deliveryLine';
import type { DeliveryFacts } from '../letters/deliveryLine';

/** Одна галочка — принято платформой, две — доставлено; остальное — словами. */
export function DeliveryMark({ status }: { status: MessageStatus }) {
  const said = MESSAGE_STATUSES[status];
  if (status === 'delivered') return <IconChecks size={16} aria-label={said} />;
  if (status === 'sent') return <IconCheck size={16} aria-label={said} />;
  if (status === 'bounced') {
    return (
      <Badge variant="light" color="red" size="sm">
        {said}
      </Badge>
    );
  }
  return (
    <Group gap={4} wrap="nowrap">
      <IconClock size={14} aria-hidden />
      <Text size="xs" c="dimmed">
        {said}
      </Text>
    </Group>
  );
}

/** Доставка словами — под письмом, над временем и галочками: отсрочка, отказ, «дошло не сразу». */
export function DeliveryNote({ letter }: { letter: DeliveryFacts }) {
  const line = deliveryLine(letter);
  if (line === null) return null;
  return (
    <Text size="xs" c="dimmed" mt={4} data-delivery={line.tone}>
      {line.text}
    </Text>
  );
}
