/**
 * Окно записи базы знаний: заведение новой и правка существующей.
 *
 * **Отказ — до нажатия, где он ясен заранее, и словами сервера, где нет.**
 * Пустое и слишком длинное поле видно сразу, границами сервера (`kbDraft.ts`);
 * код языка, занятый заголовок и прочее судит сервер — его отказ встаёт над
 * формой целиком, а введённое остаётся на месте.
 *
 * **Включение — в той же форме**: новая запись может сразу лечь выключенной —
 * так её готовят, не показывая агенту. В таблице включают переключателем строки.
 *
 * **Без права отправки писем окно — смотреть** (`WriteRight`): поля и «Сохранить» закрыты.
 *
 * **В окне одна прокрутка** (`OneScrollForm`): текст записи — до 20 000 знаков, и поле с потолком
 * в 14 строк прокручивалось внутри окна, которое прокручивалось само; кнопки уезжали под край
 * экрана на всех замеренных экранах от 1440 × 900. Теперь поле растёт по тексту, а
 * прокручивается середина окна.
 */

import { Modal, Select, Switch, TagsInput, Textarea, TextInput } from '@mantine/core';
import { useMutation } from '@tanstack/react-query';
import { useRef, useState } from 'react';

import { addKbEntry, changeKbEntry } from '../api/sales';
import { KB_KINDS, kbKindTitle } from '../api/salesLabels';
import type { KbEntryCard, KbKind, KbLimits } from '../api/salesTypes';
import { formatNumber } from '../format';
import { changesOf, draftOf, refusalsOf } from './kbDraft';
import type { KbDraft } from './kbDraft';
import { OneScrollForm } from './OneScrollForm';
import { SaveActions } from './SaveActions';
import { SaveRefusal } from './SaveRefusal';
import { WriteRight } from './WriteRight';

interface Props {
  /** Правка — запись; новая — `null`. */
  entry: KbEntryCard | null;
  kinds: KbKind[];
  limits: KbLimits;
  /** Право записи (`WriteRight`); без него окно — смотреть. */
  mayWrite: boolean;
  onClose: () => void;
  onSaved: (saved: KbEntryCard) => void;
}

/** Вид — коротким словом в поле: на телефоне длинная подпись резалась краем поля
 *  («о компании — кто мы и что делаем — фо…»). Что в такую запись пишут — под
 *  полем, для выбранного вида. */
function kindOptions(kinds: KbKind[]) {
  return kinds.map((kind) => ({ value: kind, label: kbKindTitle(kind) }));
}

/** Поля записи. Ошибки — уже посчитанные: форма их только показывает. */
function KbFields({
  draft,
  kinds,
  limits,
  refusals,
  disabled,
  onChange,
}: {
  draft: KbDraft;
  kinds: KbKind[];
  limits: KbLimits;
  refusals: ReturnType<typeof refusalsOf>;
  disabled: boolean;
  onChange: (patch: Partial<KbDraft>) => void;
}) {
  return (
    <>
      <Select
        label="Вид"
        description={KB_KINDS[draft.kind].hint}
        allowDeselect={false}
        data={kindOptions(kinds)}
        value={draft.kind}
        disabled={disabled}
        onChange={(value) => value !== null && onChange({ kind: value as KbKind })}
      />
      <TextInput
        label="Язык"
        description="код языка письма: ru, en, pt-br"
        value={draft.language}
        error={refusals.language}
        disabled={disabled}
        onChange={(event) => onChange({ language: event.currentTarget.value })}
      />
      <TextInput
        label="Заголовок"
        description="по виду, языку и заголовку запись узнаёт и повторная загрузка файла"
        value={draft.title}
        error={refusals.title}
        disabled={disabled}
        onChange={(event) => onChange({ title: event.currentTarget.value })}
      />
      <Textarea
        label="Текст"
        description={`то, что прочтёт агент; до ${formatNumber(limits.text)} знаков`}
        // Без `maxRows`: поле длиннее потолка прокручивалось само — вторая прокрутка в окне.
        autosize
        minRows={4}
        value={draft.text}
        error={refusals.text}
        disabled={disabled}
        onChange={(event) => onChange({ text: event.currentTarget.value })}
      />
      <TagsInput
        label="Теги"
        description="метки выборки: цена, аудит, b2b — Enter после каждой"
        value={draft.tags}
        error={refusals.tags}
        disabled={disabled}
        onChange={(tags) => onChange({ tags })}
      />
      <Switch
        label="Агент видит запись"
        checked={draft.active}
        disabled={disabled}
        onChange={(event) => onChange({ active: event.currentTarget.checked })}
      />
    </>
  );
}

export function KbEntryModal({ entry, kinds, limits, mayWrite, onClose, onSaved }: Props) {
  const [draft, setDraft] = useState<KbDraft>(() => draftOf(entry, kinds[0] ?? 'brief'));
  // Тронутые поля: пустая новая форма не краснеет сразу — отказ «впишите»
  // встаёт под полем, которое правили и оставили пустым или слишком длинным.
  const [touched, setTouched] = useState<ReadonlySet<string>>(() => new Set());
  // Два события могут прийти до перерисовки кнопки после первого Enter.
  const submitting = useRef(false);
  const changes = entry === null ? null : changesOf(draft, entry);
  const save = useMutation({
    mutationFn: () =>
      entry === null || changes === null ? addKbEntry(draft) : changeKbEntry(entry.id, changes),
    onSuccess: onSaved,
    onError: () => {
      submitting.current = false;
    },
  });
  const busy = save.isPending;
  const close = () => {
    if (!submitting.current && !busy) onClose();
  };
  const refusals = refusalsOf(draft, limits);
  const hasChanges = changes === null || Object.keys(changes).length > 0;
  const ready = mayWrite && !busy && Object.keys(refusals).length === 0 && hasChanges;
  const shown = Object.fromEntries(
    Object.entries(refusals).filter(([field]) => touched.has(field)),
  ) as typeof refusals;

  return (
    <Modal
      opened
      onClose={close}
      closeOnEscape={!busy}
      closeOnClickOutside={!busy}
      withCloseButton={!busy}
      size="lg"
      title={entry === null ? 'Новая запись базы знаний' : `Запись №${entry.id}`}
      classNames={{ content: 'oneScroll' }}
    >
      <OneScrollForm
        onSubmit={(event) => {
          event.preventDefault();
          if (!ready || submitting.current) return;
          submitting.current = true;
          save.mutate();
        }}
        top={save.error !== null && <SaveRefusal error={save.error} />}
        footer={
          <>
            <SaveActions
              ready={ready}
              busy={busy}
              cancelDisabled={busy}
              onCancel={close}
              label={entry === null ? 'Завести' : 'Сохранить'}
            />
            {!mayWrite && <WriteRight what="Правит базу знаний" />}
          </>
        }
      >
        <KbFields
          draft={draft}
          kinds={kinds}
          limits={limits}
          refusals={shown}
          disabled={!mayWrite || busy}
          onChange={(patch) => {
            setDraft((current) => ({ ...current, ...patch }));
            setTouched((current) => new Set([...current, ...Object.keys(patch)]));
          }}
        />
      </OneScrollForm>
    </Modal>
  );
}
