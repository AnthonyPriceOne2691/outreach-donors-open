/**
 * Письмо диалога, которое уходит без человека, — меткой состояния и словами сервера рядом: так их
 * показывают переадресация (`RedirectLine.tsx`) и письмо лиду (`LeadLetterLine.tsx`). Цветной
 * мелкий текст на стекле не держит контраст, метка держит, поэтому слова — обычным цветом, а пока
 * письмо не ушло — приглушённым.
 */

import { Badge, Text } from '@mantine/core';

interface Props {
  label: { title: string; color: string };
  words: string;
  /** Ещё в пути: решение не окончательное. */
  dimmed: boolean;
}

export function AutoLetterWords({ label, words, dimmed }: Props) {
  return (
    <>
      <Badge variant="light" color={label.color} size="sm" style={{ flexShrink: 0 }}>
        {label.title}
      </Badge>
      <Text size="sm" {...(dimmed ? { c: 'dimmed' } : {})} style={{ overflowWrap: 'anywhere' }}>
        {words}
      </Text>
    </>
  );
}
