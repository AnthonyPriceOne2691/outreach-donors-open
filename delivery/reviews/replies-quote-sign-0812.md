## Ревью рисковых мест

- деньги (`Цена`): денежной логики дифф не трогает — «Цена 5000 рублей.» только в синтетических ответах новых
  тестов (`test_a_kept_signature_ends_where_a_list_footer_begins`,
  `test_an_empty_kept_signature_right_above_a_list_footer_keeps_no_footer`). Задето чтение цены у вызывающих
  `written_by_hand` (`outcome.amounts_in`, `donors/browse`): без `keep_signature` `_cut_signature` режет, как прежде.
- стык с номером для связи (`sales/reply_kind`, не класс маячка, но главный риск правки): с `keep_signature=True`
  подпись по-прежнему остаётся целиком до следующего разделителя — номер в ней модель видит
  (`test_signature_under_the_quote_is_cut_unless_asked_to_keep_it` без изменений); второй поиск разделителя идёт с
  `found.end()`, где «^» не совпадает, — тот же разделитель второй раз не найдётся (сверено соседней сессией).
