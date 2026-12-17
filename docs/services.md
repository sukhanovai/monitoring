# Раздельный запуск ComDone на Linux

Вариант для одной машины с общим локальным каталогом data и одним виртуальным окружением. Шаблоны в [deploy/systemd](../deploy/systemd) рассчитаны на /opt/monitoring. Без аргументов main.py по-прежнему запускает все компоненты вместе.

| Служба | Роль main.py | Что перезапускается |
|---|---|---|
| comdone-core | --service core | Цикл проверок, отчёты по расписанию и планировщик поставщиков |
| comdone-telegram | --service telegram | Polling, проверка маршрутов и доставка Telegram |
| comdone-matrix | --service matrix | Синхронизация, команды, хранилище ключей и доставка Matrix |
| comdone-api | --service api | API Android и веб-панель |

Управляющий server-monitor.service имеет тип oneshot и состояние active (exited). Он объединяет четыре службы через Wants и PartOf. Проверяйте состояние самих процессов отдельно. Групповой запуск не затрагивает почту и туннели.

## Установка

1. Проверьте конфигурацию, зависимости Telegram и Matrix, привязку веб-сервера и доступность обоих туннелей. Сохраните исходный unit, все его drop-in и настройки окружения в закрытом каталоге. Вариант поставки запускается от root, как прежняя служба. При работе от другого пользователя адаптируйте права на data, logs, ключи и подготовку /run/samba.
2. Создайте /etc/comdone с правами 0700. Перенесите MOBILE_DEFAULT_TOKEN и MOBILE_SESSION_TOKEN_TTL_SEC в /etc/comdone/api.env. Используйте синтаксис EnvironmentFile (одна пара ИМЯ=значение на строку без префикса Environment=). Права файлов 0600. Не добавляйте секреты в Git.
3. В api.env и telegram.env укажите одинаковые COMDONE_TELEGRAM_SOCKS_PORT и COMDONE_TELEGRAM_BACKUP_PORT. API использует их только при явном тесте Telegram. Если прокси не требуется, оставьте telegram.env пустым. Для core и matrix персональные файлы окружения необязательны. Все службы должны видеть одну и ту же БД, привязки и настройки Matrix. Сохраните MATRIX_STORE_PATH и имя устройства. Для временного тихого старта добавьте MONITOR_SILENT_START=1 только в core.env.
4. Проверьте новые unit-файлы через systemd-analyze verify. Остановите старый server-monitor, сохраните data вместе с базами, WAL и хранилищем Matrix. Переместите старые drop-in server-monitor.service.d в резервный каталог. Старый ExecStart не должен попадать в управляющую службу.
5. Установите все пять файлов и запустите группу.

```bash
cd /opt/monitoring
install -m 0644 deploy/systemd/*.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now server-monitor.service
systemctl status comdone-{core,telegram,matrix,api} --no-pager
```

Для проверки после переключения сравните PID до и после индивидуального рестарта. Проверьте /health, запуск polling, Matrix whoami, обработку очереди, отметку последнего цикла и доступность Android. В GET /v1/control/status поле services показывает режим, PID и отметки активности процессов. Признак recent обновляется каждые 10 секунд и устаревает через 35 секунд. Он не подтверждает доставку сообщений. Отдельно проверяйте last_cycle и статусы очереди.

## Эксплуатация

```bash
systemctl restart comdone-telegram
systemctl restart comdone-matrix
systemctl restart comdone-api
systemctl restart comdone-core
journalctl -u comdone-core -u comdone-telegram -u comdone-matrix -u comdone-api -f
```

Используйте нужную команду перезапуска отдельно. После обновления общей версии выполните `systemctl restart server-monitor`. Если поменялись unit-файлы, сначала обновите установленные копии и перечитайте systemd. Для зависших заданий очереди действует срок резервирования 5 минут.

Ручная пауза и принудительный тихий режим сохраняются в data/runtime. При необходимости включите мониторинг и верните автоматический режим через меню. Файлы блокировок в этом каталоге защищают Linux от второго экземпляра роли. Не удаляйте их на работающей системе. Только ядро запускает планировщики. Только Matrix открывает хранилище ключей. Отправка уведомлений Matrix идёт через текущую сессию в комнаты, известные после синхронизации, с теми же правилами доверия к устройствам, что у ответов бота.

## Откат

Остановите группу, убедитесь в остановке всех четырёх процессов. Восстановите прежний unit server-monitor, его drop-in и совместимую версию приложения. Перечитайте конфигурацию systemd и запустите server-monitor. Сохраните актуальные данные и ключи. Почтовую службу и туннели останавливать не требуется.
