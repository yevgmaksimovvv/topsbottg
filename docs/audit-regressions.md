# Регрессии из аудита TOPSBOT

Десять сценариев [#133][issue]. Ссылки на тесты зафиксированы на [срезе main][base] со всеми десятью исправлениями. Ссылки в последнем столбце ведут на запуск нужного набора в GitHub Actions при слиянии соответствующего исправления.

В колонке проверки RED показывает, как падает постоянный тест при возврате исходной логики или на версии до исправления. GREEN показывает результат того же теста с исправлением. Для восстановления API оба режима проверяет один Linux-тест.

| Сбой | Ожидание | Постоянный тест | Что различает проверка | Job CI |
| --- | --- | --- | --- | --- |
| 01. [#93] Кнопка со старыми реквизитами А подтверждала изменённые Б. | Старая кнопка не создаёт снимок. Подтверждение Б выполняется только новой кнопкой после показа Б. | [Старая и новая кнопки][t01] | RED — старая кнопка отвечает «Данные подтверждены.» и создаёт снимок Б. GREEN — при неопределённом исходе обновления снимка нет. При успешном обновлении только новая кнопка сохраняет Б. | [`python`][ci93] |
| 02. [#97] В отправку вместе с выбранным Б попадал скрытый А. | До подтверждения полного состава запрос получает 409. После явного подтверждения ставятся в очередь А и Б. | [Состав и старый запрос][t02], [конкурентное редактирование][t02pg], [подтверждение в Mini App][t02ui] | RED — запрос без подтверждённых ID получает 200, выплата переходит в `sending` с обоими получателями. GREEN — 409 до подтверждения и проверка состава после него. | [`python`][ci97], [`postgres`][ci97pg], [`browser`][ci97ui] |
| 03. [#96] После прерывания сохранения и рестарта обычный вопрос перезаписывал профиль. | Сохранение реквизитов и завершение FSM фиксируются вместе. После перезапуска повтор update не меняет профиль, вопрос поступает в чат при включённом inbox. | [Commit и новый dispatcher][t03], [откат до commit][t03before] | RED — после прерывания профиль записан, но FSM остаётся в `payment_details`. GREEN — FSM завершена, ревизия профиля сохраняется, вопрос есть в чате. | [`postgres`][ci96] |
| 04. [#95] Встречные подтверждения приводили к взаимной блокировке и срыву одной транзакции. | Две независимые транзакции завершаются. Открытые снимки обновляются, оплаченные и завершённые остаются прежними. | [Конкурентное подтверждение][t04] | RED — прежний второй `FOR UPDATE` нарушает проверку общего порядка `ORDER BY payouts.id` до передачи запроса в PostgreSQL. GREEN — обе транзакции завершаются, тест сверяет строки. SQLSTATE `40P01` наблюдался в исходном опыте аудита. | [`postgres`][ci95] |
| 05. [#99] После потери успешного HTTP-ответа повтор создавал второй черновик. | Тот же ключ и тело возвращают прежний ID. В БД одна выплата и одна запись аудита создания. | [Потерянный ответ API][t05], [одновременный повтор][t05pg], [повтор из Mini App][t05ui] | RED — без передачи ключа сервису повтор возвращает ID 2 вместо 1. При новом ключе на клиенте Mini App получает 42 вместо 41. GREEN — исходные ID, ключ и тело сохраняются, тест сверяет число записей. | [`python`][ci99], [`postgres`][ci99pg], [`browser`][ci99ui] |
| 06. [#94] Маркер доходил до 212, хотя 201 оставалось непросмотренным. | При недоступном списке разделитель остаётся перед 201. POST с маркером 212 для текущего администратора отправляется только после просмотра обоих сообщений. | [История с двумя непрочитанными][t06] | RED — разделитель уже на 212 и отправлен преждевременный POST. GREEN — до просмотра 201 разделитель на 201 и POST отсутствует, после просмотра отправляется один POST, маркер другого администратора независим. | [`browser`][ci94] |
| 07. [#103] Обновление списка оставляло 50 из 54 загруженных диалогов. | SSE и переподключение сохраняют загруженную глубину, выбранный диалог, позицию и фокус якоря. | [Обновление и SSE][t07] | RED — приходит первая страница из 50 строк, запрос следующего курсора отсутствует. GREEN — обе страницы дают 54 строки, тест сверяет смещение и фокус. | [`browser`][ci103] |
| 08. [#102] При повторе неотправленного ответа пропадали исходная цитата и независимый черновик. | Повтор использует цитату исходного сообщения. Текст, отдельная цитата, выделение и вложение редактора сохраняются. | [Повтор ответа и черновик][t08] | RED на родителе слияния — в POST отсутствует цитата 202, очищены текст, отдельная цитата и выделение. GREEN — один assertion сверяет POST и состояние редактора, отдельно проверяется ключ идемпотентности. | [`browser`][ci102] |
| 09. [#101] Документ в 20 000 001 байт принимался с 202 и затем не скачивался. | Документ до 20 000 000 байт включительно загружается и доступен обоими способами чтения. Превышение даёт 413 до записи сообщения и outbox. | [Граница загрузки и скачивание][t09], [превышение при чтении][t09read] | RED — прежний порог загрузки 20 MiB даёт 202 вместо 413. GREEN — API отклоняет превышение до очереди, на границе работают оба способа скачивания и одноразовый билет. | [`python` проверяет границы API в байтах][ci101], [`package` проверяет настройку Nginx `client_max_body_size 21m`][ci101pkg] |
| 10. [#98] При отказе активного API штатная выкладка останавливалась до запуска кандидата. | Штатная остановка сохраняется. Явное аварийное восстановление при выполнении предусловий переключает здоровый слот и возвращает HTTP, статику и SSE с прежними PostgreSQL, polling, worker и staging. | [`test_switch[recover_api]`][t10] | На одном отказе обычный deploy завершается ошибкой без нового слота. Recovery с нарушенными предусловиями сохраняет маршрут и маркеры. После успешного recovery тест проверяет новый маршрут, обе версии статики, SSE, БД, staging и идентичность фоновых контейнеров. [Проверка Linux Compose][proof98] | [`package`][ci98] |

[Workflow](../.github/workflows/ci.yml) запускает `python` с `-m "not postgres"`, `postgres` с `-m postgres` на PostgreSQL 16, `browser` через `npm run test:browser` в Chromium и сценарий 10 на Linux Docker отдельным шагом `package` с `TOPSBOT_BLUEGREEN_TEST=1`. При выполнении обычного `python` этот сценарий пропускается.

[Фильтры путей](../.github/ci-paths.yml) выбирают нужные jobs по изменённым файлам, а [`checks`](../scripts/ci/check-results.mjs) требует их успешного результата. Серверный diff может пропустить `browser`, поэтому контракт API проверяют также Python-тесты. Для сценария 10 к прямым входам `package` относятся `.env.example`, общие Python-фикстуры, скрипты deploy и backup, Compose и Nginx. [Тесты маршрутизации](../tests/js/ci-paths.test.mjs) проверяют отдельные пути и применимость CD. [Правила CI и поставки](ci.md)

Проверки используют синтетические данные, отдельную БД и подменённый транспорт Telegram. Браузерные результаты относятся к Chromium на стенде. Telegram WebView и рабочая БД в этих проверках не использовались.

[issue]: https://github.com/yevgmaksimovvv/topsbottg/issues/133
[base]: https://github.com/yevgmaksimovvv/topsbottg/commit/0db6d8d702bf4f45161256b0afd927531d33b267
[#93]: https://github.com/yevgmaksimovvv/topsbottg/issues/93
[#97]: https://github.com/yevgmaksimovvv/topsbottg/issues/97
[#96]: https://github.com/yevgmaksimovvv/topsbottg/issues/96
[#95]: https://github.com/yevgmaksimovvv/topsbottg/issues/95
[#99]: https://github.com/yevgmaksimovvv/topsbottg/issues/99
[#94]: https://github.com/yevgmaksimovvv/topsbottg/issues/94
[#103]: https://github.com/yevgmaksimovvv/topsbottg/issues/103
[#102]: https://github.com/yevgmaksimovvv/topsbottg/issues/102
[#101]: https://github.com/yevgmaksimovvv/topsbottg/issues/101
[#98]: https://github.com/yevgmaksimovvv/topsbottg/issues/98
[t01]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/test_bot.py#L675
[t02]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/test_api.py#L571
[t02pg]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/test_postgres_additional_payout.py#L340
[t02ui]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/browser/additional-payout.test.mjs#L816
[t03]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/test_postgres_chat_rollout.py#L583
[t03before]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/test_postgres_chat_rollout.py#L686
[t04]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/test_postgres_crossed_snapshot_updates.py#L99
[t05]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/test_api.py#L1117
[t05pg]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/test_postgres_api.py#L283
[t05ui]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/browser/frontend.test.mjs#L444
[t06]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/browser/inbox-integration.test.mjs#L807
[t07]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/browser/inbox-integration.test.mjs#L507
[t08]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/browser/inbox-integration.test.mjs#L2898
[t09]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/test_outgoing_attachments.py#L156
[t09read]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/test_chat_attachments.py#L414
[t10]: https://github.com/yevgmaksimovvv/topsbottg/blob/0db6d8d702bf4f45161256b0afd927531d33b267/tests/test_bluegreen_deploy.py#L231
[proof98]: https://github.com/yevgmaksimovvv/topsbottg/pull/143#issuecomment-7871911751
[ci93]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50517430907/job/155875068105
[ci97]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50519322322/job/155880953100
[ci97pg]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50519322322/job/155880953114
[ci97ui]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50519322322/job/155880953067
[ci96]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50522957194/job/155892290724
[ci95]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50515342030/job/155868567921
[ci99]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50542961825/job/155954784185
[ci99pg]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50542961825/job/155954784239
[ci99ui]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50542961825/job/155954784203
[ci94]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50511741260/job/155857425379
[ci103]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50552781494/job/155985449286
[ci102]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50572704687/job/156048131260
[ci101]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50550263576/job/155977631627
[ci101pkg]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50550263576/job/155977631306
[ci98]: https://github.com/yevgmaksimovvv/topsbottg/actions/runs/50521371902/job/155887339626
