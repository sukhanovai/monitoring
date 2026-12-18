#!/usr/bin/env python3
"""
/main.py
Server Monitoring System v9.0.14
Copyright (c) 2025 Aleksandr Sukhanov
License: MIT
Main launch module
Система мониторинга серверов
Версия: 9.0.14
Автор: Александр Суханов (c)
Лицензия: MIT
Основной модуль запуска
"""

import argparse
import os
import sys
import threading
import time
from pathlib import Path

from lib.logging import setup_logging

PROJECT_ROOT = Path(__file__).resolve().parent
BASE_DIR = Path(os.environ.get("MONITORING_BASE_DIR", PROJECT_ROOT)).resolve()
BASE_DIR.mkdir(parents=True, exist_ok=True)
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


def build_arg_parser() -> argparse.ArgumentParser:
    """Создаёт парсер аргументов для CLI."""
    parser = argparse.ArgumentParser(description="Server Monitoring System")
    parser.add_argument(
        "--service",
        choices=("all", "core", "api", "matrix", "telegram"),
        default="all",
        help="Роль процесса. По умолчанию запускаются все компоненты.",
    )
    try:
        from core.task_router import TASK_ROUTES

        parser.add_argument(
            "--check",
            choices=list(TASK_ROUTES.keys()),
            help="Выполнить задачу проверки и завершиться",
        )
    except Exception:
        parser.add_argument(
            "--check",
            help="Выполнить задачу проверки и завершиться",
        )

    parser.add_argument(
        "--server",
        help="IP или имя сервера для точечной проверки",
    )
    parser.add_argument(
        "--mode",
        choices=["availability", "resources"],
        default="availability",
        help="Тип точечной проверки (для targeted_checks)",
    )
    parser.add_argument(
        "--reload-servers",
        action="store_true",
        help="Принудительно перечитать список серверов перед проверкой",
    )
    parser.add_argument(
        "--bot",
        action="store_true",
        help="Запустить Telegram-бота (по умолчанию включено при отсутствии других действий)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Тестовый запуск без сетевых действий и опроса Telegram",
    )
    parser.add_argument(
        "--silent-start",
        action="store_true",
        help=(
            "Не отправлять стартовое уведомление в Telegram и Matrix "
            "(тихий перезапуск). Эквивалент MONITOR_SILENT_START=1"
        ),
    )
    return parser


def run_cli_checks(args: argparse.Namespace) -> tuple[bool, int]:
    """
    Обрабатывает CLI-команды без запуска Telegram-бота.

    Returns:
        handled: Был ли обработан CLI-режим
        exit_code: Код завершения для sys.exit
    """
    if not args.check:
        return False, 0

    setup_logging("cli", level="INFO")

    from core.task_router import run_task

    success, payload = run_task(
        args.check,
        server_id=args.server,
        mode=args.mode,
        force_reload=args.reload_servers,
    )

    if not success:
        print(payload)
        return True, 1

    if args.check == "availability":
        up = len(payload.get("up", []))
        down = payload.get("down", [])
        print(f"📡 Доступность: {up} доступно, {len(down)} недоступно")
        if down:
            print("⚠️ Недоступные серверы:")
            for server in down:
                name = server.get("name", server.get("ip", ""))
                method = server.get("check_method", "неизвестно")
                print(f" - {name} ({server.get('ip', '')}): {method}")
    elif args.check == "resources":
        results = payload.get("results", [])
        stats = payload.get("stats", {})
        print(
            "📊 Ресурсы: "
            f"{stats.get('success', 0)}/{stats.get('total', 0)} успешно, "
            f"{stats.get('failed', 0)} ошибок"
        )
        for item in results:
            server = item.get("server", {})
            name = server.get("name", server.get("ip", ""))
            resources = item.get("resources") or {}
            if item.get("success"):
                print(
                    f" - {name}: CPU {resources.get('cpu', '?')}%, "
                    f"RAM {resources.get('ram', '?')}%, "
                    f"Disk {resources.get('disk', '?')}%"
                )
            else:
                print(f" - {name}: ресурсы недоступны")
    elif args.check == "targeted_checks":
        message = payload.get("message", "")
        print("🎯 Целевая проверка:")
        print(message)

    return True, 0 if success else 1


def run_matrix():
    from config import db_settings as settings
    from lib.matrix_commands import run_matrix_command_bot

    def acl(value):
        return [s.strip() for s in str(value or "").split(",") if s.strip()]

    room = settings.MATRIX_ROOM_ID
    run_matrix_command_bot(
        homeserver=settings.MATRIX_HOMESERVER,
        access_token=settings.MATRIX_ACCESS_TOKEN,
        room_id=room,
        whitelist_user_ids=acl(settings.MATRIX_ALLOWED_USER_IDS),
        allowed_room_ids=acl(settings.MATRIX_ALLOWED_ROOM_IDS) or ([room] if room else []),
        bot_user_id=settings.MATRIX_BOT_USER_ID,
        bot_password=settings.MATRIX_BOT_PASSWORD,
        store_path=settings.MATRIX_STORE_PATH,
        device_name=settings.MATRIX_DEVICE_NAME,
    )


def run_component(role):
    """Run the owning component in the foreground so systemd tracks its lifecycle."""
    from lib import service_runtime

    service_runtime.heartbeat()
    if role == "matrix":
        run_matrix()
        raise RuntimeError("Matrix sync stopped")

    from extensions.extension_manager import extension_manager

    if role == "api":
        if not extension_manager.is_extension_enabled("web_interface"):
            return
        from extensions.web_interface import start_web_server

        start_web_server(start_scheduler=False)
        raise RuntimeError("API stopped")
    if role != "core":
        raise ValueError(role)
    if extension_manager.is_extension_enabled("supplier_stock_files"):
        from extensions.supplier_stock_files import start_supplier_stock_scheduler

        try:
            start_supplier_stock_scheduler()
        except Exception:
            setup_logging("main").exception("Supplier scheduler failed")
    from core.monitor import monitor

    monitor.start()
    raise RuntimeError("Core monitoring loop stopped")


def watch_dispatcher(updater):
    """Keep at most one local marker queued while Telegram commands are busy."""
    from telegram.ext import DispatcherHandlerStop, TypeHandler

    from lib import service_runtime

    class Marker:
        pass

    handled = threading.Event()

    def acknowledge(update, context):
        service_runtime.progress("dispatcher")
        handled.set()
        raise DispatcherHandlerStop

    updater.dispatcher.add_handler(TypeHandler(Marker, acknowledge), group=-10000)

    def send_markers():
        while True:
            updater.update_queue.put(Marker())
            handled.wait()
            handled.clear()
            time.sleep(15)

    threading.Thread(target=send_markers, name="telegram-dispatch-check", daemon=True).start()


def main(args: argparse.Namespace):
    # CLI-ключ тихого старта пробрасываем в окружение, чтобы фоновые
    # потоки мониторинга (core.monitor / monitor_core) тоже его видели.
    if getattr(args, "silent_start", False):
        os.environ["MONITOR_SILENT_START"] = "1"

    # ------------------------------------------------------------------
    # 1. Загрузка конфигурации
    # ------------------------------------------------------------------
    try:
        from config.db_settings import (
            CHAT_IDS,
            DEBUG_MODE,
            MATRIX_ACCESS_TOKEN,
            MATRIX_HOMESERVER,
            MATRIX_ROOM_ID,
            SILENT_END,
            SILENT_START,
            TELEGRAM_TOKEN,
        )
    except ImportError as e:
        print(f"❌ Не удалось загрузить db_settings: {e}")
        sys.exit(1)

    log_level = "DEBUG" if DEBUG_MODE else "INFO"
    logger = setup_logging("main", level=log_level)
    logger.info("🚀 Запуск системы мониторинга")

    from lib import service_runtime

    role = getattr(args, "service", "all")
    if not args.dry_run:
        from config.settings import DATA_DIR

        service_runtime.activate(role, DATA_DIR)
        if role != "all" and os.environ.get("COMDONE_ALERT_QUEUE") == "0":
            raise RuntimeError("Split services require the delivery queue")

    bot_token = TELEGRAM_TOKEN
    if role in ("all", "telegram") and (not bot_token or len(bot_token) < 10):
        if args.dry_run:
            bot_token = "000000:TESTTOKEN"
            logger.warning("⚠️ Telegram токен отсутствует, используем тестовую заглушку (dry-run)")
        else:
            print("❌ Telegram токен отсутствует или некорректен")
            sys.exit(1)

    # Применяем настройки алертов заранее
    if not args.dry_run:
        try:
            from lib.alerts import configure_alerts

            configure_alerts(
                silent_start=SILENT_START,
                silent_end=SILENT_END,
            )
        except Exception as e:
            logger.warning(f"⚠️ Не удалось применить настройки алертов: {e}")
    else:
        logger.info("🧪 Dry-run: настройка алертов пропущена")

    # ------------------------------------------------------------------
    if role in ("core", "api", "matrix"):
        if args.dry_run:
            logger.info("Dry run: %s", role)
            return
        from lib.alerts import init_matrix_bot, init_telegram_bot, start_delivery_queue

        init_telegram_bot(None, CHAT_IDS)
        init_matrix_bot(MATRIX_HOMESERVER, MATRIX_ACCESS_TOKEN, MATRIX_ROOM_ID)
        start_delivery_queue()
        if role == "core":
            from lib.route_alerts import start_observer

            start_observer()
        run_component(role)
        return

    # 3. Инициализация Telegram-бота
    # ------------------------------------------------------------------
    from telegram.ext import (
        Updater,
    )

    from lib.telegram_transport import make_request, request_options, routes

    selector = routes()
    if selector or role == "telegram":
        from telegram.ext import ExtBot

        class MonitoredBot(ExtBot):
            __slots__ = ()

            def get_updates(self, *args, **kwargs):
                try:
                    return super().get_updates(*args, **kwargs)
                finally:
                    # A failed request still proves the polling loop is moving.
                    service_runtime.progress("polling")

        updater = Updater(bot=MonitoredBot(token=bot_token, request=make_request()), use_context=True)
        if selector and not args.dry_run:
            threading.Thread(target=selector.run, name="telegram-routes", daemon=True).start()
    else:
        updater = Updater(token=bot_token, use_context=True, request_kwargs=request_options())
    dispatcher = updater.dispatcher

    def telegram_error_handler(update, context):
        """Глобальный обработчик ошибок Telegram для стабильного polling."""
        error = getattr(context, "error", None)
        if error is None:
            logger.error("❌ Неизвестная ошибка Telegram без контекста")
            return

        try:
            from telegram.error import NetworkError, TimedOut

            network_errors = (NetworkError, TimedOut, TimeoutError)
        except Exception:
            network_errors = (TimeoutError,)

        if isinstance(error, network_errors):
            logger.warning(f"⚠️ Сетевая ошибка Telegram API: {error}")
            return

        logger.exception("❌ Необработанная ошибка Telegram", exc_info=error)

    dispatcher.add_error_handler(telegram_error_handler)
    try:
        from lib.alerts import init_matrix_bot, init_telegram_bot

        init_telegram_bot(updater.bot, CHAT_IDS)
        init_matrix_bot(MATRIX_HOMESERVER, MATRIX_ACCESS_TOKEN, MATRIX_ROOM_ID)
    except Exception as e:
        logger.warning(f"⚠️ Не удалось инициализировать алерты: {e}")

    logger.info("✅ Telegram бот инициализирован")
    if not args.dry_run and os.environ.get("COMDONE_ALERT_QUEUE", "1") != "0":
        from lib.alerts import start_delivery_queue

        start_delivery_queue()
        logger.info("Очередь уведомлений запущена (%s)", role)
        service_runtime.heartbeat()
        if role == "telegram":
            watch_dispatcher(updater)

    # ------------------------------------------------------------------
    # 4. Команды бота
    # ------------------------------------------------------------------
    from bot.handlers import (
        get_callback_handlers,
        get_command_handlers,
        get_message_handlers,
    )

    for handler in get_command_handlers():
        dispatcher.add_handler(handler)

    logger.info("✅ Команды зарегистрированы")

    # ------------------------------------------------------------------
    # 5. Callback router (ЕДИНАЯ точка)
    # ------------------------------------------------------------------
    for handler in get_callback_handlers():
        dispatcher.add_handler(handler)
    logger.info("✅ Callback router подключён")

    # ------------------------------------------------------------------
    # 6. Обработчик текстового ввода (настройки)
    # ------------------------------------------------------------------
    message_handlers = get_message_handlers()
    if message_handlers:
        for handler in message_handlers:
            dispatcher.add_handler(handler)
        logger.info("✅ Обработчик ввода настроек подключён")
    else:
        logger.info("ℹ️ Обработчик ввода настроек недоступен")

    # ------------------------------------------------------------------
    # 7. Расширения
    # ------------------------------------------------------------------
    if not args.dry_run:
        try:
            from extensions.extension_manager import extension_manager

            if extension_manager.is_extension_enabled("backup_monitor"):
                from extensions.backup_monitor.bot_handler import setup_backup_handlers

                setup_backup_handlers(dispatcher)
                logger.info("✅ Расширение backup_monitor подключено")

            if role == "all" and extension_manager.is_extension_enabled("web_interface"):
                from extensions.web_interface import start_web_server

                threading.Thread(target=start_web_server, daemon=True).start()
                logger.info("✅ Веб-интерфейс запущен")

            if role == "all" and extension_manager.is_extension_enabled("supplier_stock_files"):
                from extensions.supplier_stock_files import start_supplier_stock_scheduler

                start_supplier_stock_scheduler()
                logger.info("✅ Планировщик остатков поставщиков запущен")

        except Exception as e:
            logger.warning(f"⚠️ Ошибка инициализации расширений: {e}")
    else:
        logger.info("🧪 Dry-run: загрузка расширений пропущена")

    # ------------------------------------------------------------------
    # 8. Основной мониторинг
    # ------------------------------------------------------------------
    if role == "all" and not args.dry_run:
        try:
            from core.monitor import monitor

            threading.Thread(target=monitor.start, daemon=True).start()
            logger.info("✅ Основной мониторинг запущен")
        except Exception as e:
            logger.error(f"❌ Ошибка запуска мониторинга: {e}")
    else:
        logger.info("Ядро не запускается в этом процессе")

    # ------------------------------------------------------------------
    # Matrix синхронизируется в отдельном потоке только в совместимом режиме.
    if role == "all" and not args.dry_run:
        threading.Thread(target=run_matrix, daemon=True).start()

    # ------------------------------------------------------------------
    # 9. Стартовое уведомление отправляется потоком мониторинга
    #    (core.monitor.Monitor._send_startup_notification), чтобы
    #    в Telegram/Matrix приходило одно объединённое сообщение.
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 10. Запуск
    # ------------------------------------------------------------------
    if args.dry_run:
        logger.info("🧪 Dry-run завершён: опрос Telegram не запускался")
        return

    retry_delay_sec = 5
    max_retry_delay_sec = 60

    while True:
        try:
            updater.start_polling(timeout=20, read_latency=2.0)
            logger.info("✅ Бот запущен и готов к работе")
            updater.idle()
            break
        except Exception as e:
            try:
                from telegram.error import NetworkError, TimedOut

                network_errors = (NetworkError, TimedOut, TimeoutError, ConnectionError, OSError)
            except Exception:
                network_errors = (TimeoutError, ConnectionError, OSError)

            if isinstance(e, network_errors):
                logger.warning(
                    "⚠️ Не удалось подключиться к Telegram API (%s). Повтор через %s сек.",
                    e.__class__.__name__,
                    retry_delay_sec,
                )
                try:
                    updater.stop()
                except Exception:
                    pass
                time.sleep(retry_delay_sec)
                retry_delay_sec = min(retry_delay_sec * 2, max_retry_delay_sec)
                continue

            logger.exception("❌ Критическая ошибка запуска Telegram polling")
            raise


if __name__ == "__main__":
    parser = build_arg_parser()
    cli_args = parser.parse_args()

    handled, exit_code = run_cli_checks(cli_args)
    if handled:
        sys.exit(exit_code)

    main(cli_args)
