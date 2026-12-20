"""
/bot/handlers/callbacks.py
Server Monitoring System v9.0.18
Copyright (c) 2025 Aleksandr Sukhanov
License: MIT
A single router for callbacks.
Система мониторинга серверов
Версия: 9.0.18
Автор: Александр Суханов (c)
Лицензия: MIT
Единый router callback’ов.
"""

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from bot.handlers.base import check_access, deny_access
from bot.handlers.extensions import extensions_callback_handler, show_extensions_menu
from bot.handlers.settings_handlers import BACKUP_SETTINGS_CALLBACKS, settings_callback_handler
from bot.menu.handlers import show_main_menu
from core.monitor_core import (
    control_panel_handler,
    manual_check_handler,
    monitor_status,
    silent_status_handler,
    toggle_monitoring_handler,
)
from extensions.extension_manager import extension_manager
from lib.logging import debug_log
from modules.targeted_checks import targeted_checks


def _safe_answer(query, **kwargs):
    try:
        query.answer(**kwargs)
    except BadRequest as e:
        # Callback query can be too old or already answered; ignore.
        debug_log(f"⚠️ callback answer skipped: {e}")


def _server_result_keyboard(server_ip: str) -> InlineKeyboardMarkup:
    row_actions = [
        InlineKeyboardButton("📡 Доступность", callback_data=f"check_availability_{server_ip}")
    ]
    row_menus = [
        InlineKeyboardButton("🖥 Доступность сервера", callback_data="show_availability_menu")
    ]

    if extension_manager.is_extension_enabled("resource_monitor"):
        row_actions.append(
            InlineKeyboardButton("📊 Ресурсы", callback_data=f"check_resources_{server_ip}")
        )
        row_menus.append(
            InlineKeyboardButton("💻 Ресурсы сервера", callback_data="show_resources_menu")
        )

    return InlineKeyboardMarkup(
        [
            row_actions,
            row_menus,
            [
                InlineKeyboardButton("🏠 На главную", callback_data="main_menu"),
                InlineKeyboardButton("✖️ Закрыть", callback_data="close"),
            ],
        ]
    )


def handle_check_single_callback(update, context, server_ip):
    """Обработка callback проверки одного сервера"""
    query = update.callback_query
    _safe_answer(query)

    from bot.handlers.commands import handle_check_single_server

    result = handle_check_single_server(update, context, server_ip)

    query.edit_message_text(
        text=result,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "📊 Проверить ресурсы", callback_data=f"check_resources_{server_ip}"
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🔄 Проверить снова", callback_data=f"check_single_{server_ip}"
                    )
                ],
                [InlineKeyboardButton("↩️ Выбрать другой", callback_data="check_single_menu")],
                [
                    InlineKeyboardButton("🏠 На главную", callback_data="main_menu"),
                    InlineKeyboardButton("✖️ Закрыть", callback_data="close"),
                ],
            ]
        ),
    )


def handle_check_resources_callback(update, context, server_ip):
    """Обработка callback проверки ресурсов сервера"""
    query = update.callback_query
    _safe_answer(query)

    if not extension_manager.is_extension_enabled("resource_monitor"):
        query.edit_message_text("📊 Мониторинг ресурсов отключён")
        return

    from bot.handlers.commands import handle_check_server_resources

    result = handle_check_server_resources(update, context, server_ip)

    query.edit_message_text(
        text=result,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔄 Обновить", callback_data=f"check_resources_{server_ip}")],
                [
                    InlineKeyboardButton(
                        "📡 Проверить доступность", callback_data=f"check_single_{server_ip}"
                    )
                ],
                [InlineKeyboardButton("↩️ Выбрать другой", callback_data="check_resources_menu")],
                [
                    InlineKeyboardButton("🏠 На главную", callback_data="main_menu"),
                    InlineKeyboardButton("✖️ Закрыть", callback_data="close"),
                ],
            ]
        ),
    )


def handle_server_selection_menu(update, context, action="check_single"):
    """Показывает меню выбора сервера"""
    query = update.callback_query
    _safe_answer(query)

    from bot.handlers.commands import create_server_selection_keyboard

    if action == "check_single":
        message = "📡 *Выберите сервер для проверки доступности:*"
    elif action == "check_resources":
        if not extension_manager.is_extension_enabled("resource_monitor"):
            query.edit_message_text("📊 Мониторинг ресурсов отключён")
            return
        message = "📊 *Выберите сервер для проверки ресурсов:*"
    else:
        message = "🔍 *Выберите сервер:*"

    keyboard = create_server_selection_keyboard(action=action)

    query.edit_message_text(text=message, parse_mode="Markdown", reply_markup=keyboard)


def callback_router(update, context):
    debug_log("🧭 ROUTER MARKER v1: entered callback_router()")
    query = update.callback_query
    data = query.data

    debug_log(f"📥 CALLBACK DATA: {data}")

    if not check_access(update):
        deny_access(update)
        return

    if data.startswith("objects|"):
        from bot.handlers.commands import objects_command

        return objects_command(update, context)

    if data.startswith("tunnel|"):
        from bot.handlers.commands import tunnel_callback

        tunnel_callback(update)
        return

    # Кнопки секций утреннего/ручного отчёта («mrs|…»). Обрабатываются ДО
    # _safe_answer: обработчик сам отвечает на callback (в т.ч. alert
    # «отчёт устарел»), а повторный answer после ответа роутера не показался бы.
    if data.startswith("mrs|"):
        from modules.morning_report import handle_report_section_callback

        handle_report_section_callback(update, context)
        return

    _safe_answer(query)

    # ------------------------------------------------
    # Главное меню
    # ------------------------------------------------
    if data == "main_menu":
        from bot.menu.handlers import show_main_menu

        show_main_menu(update, context)

    elif data == "about_bot":
        from bot.menu.handlers import show_about_bot

        show_about_bot(update, context)

    # ------------------------------------------------
    # ДОСТУПНОСТЬ ВСЕХ СЕРВЕРОВ (ручная проверка)
    # ------------------------------------------------
    elif data == "manual_check":
        manual_check_handler(update, context)

    # ------------------------------------------------
    # ОДИН СЕРВЕР (доступность)
    # ------------------------------------------------
    elif data == "show_availability_menu":
        query.edit_message_text(
            "📡 *Выберите сервер для проверки доступности:*",
            parse_mode="Markdown",
            reply_markup=targeted_checks.create_server_selection_menu(action="check_availability"),
        )

    elif data.startswith("check_availability_"):
        server_id = data.replace("check_availability_", "")

        success, server, message = targeted_checks.check_single_server_availability(server_id)

        context.bot.send_message(
            chat_id=query.message.chat_id,
            text=message,
            parse_mode="Markdown",
            reply_markup=_server_result_keyboard(server_id),
        )

    # ------------------------------------------------
    # РЕСУРСЫ СЕРВЕРА
    # ------------------------------------------------
    elif data == "show_resources_menu":
        if not extension_manager.is_extension_enabled("resource_monitor"):
            query.edit_message_text("📊 Мониторинг ресурсов отключён")
            return
        query.edit_message_text(
            "📊 *Выберите сервер для проверки ресурсов:*",
            parse_mode="Markdown",
            reply_markup=targeted_checks.create_server_selection_menu(action="check_resources"),
        )

    elif data.startswith("check_resources_"):
        if not extension_manager.is_extension_enabled("resource_monitor"):
            query.edit_message_text("📊 Мониторинг ресурсов отключён")
            return
        server_id = data.replace("check_resources_", "")

        success, server, message = targeted_checks.check_single_server_resources(server_id)

        context.bot.send_message(
            chat_id=query.message.chat_id,
            text=message,
            parse_mode="Markdown",
            reply_markup=_server_result_keyboard(server_id),
        )

    # ------------------------------------------------
    # ПРОВЕРКА РЕСУРСОВ ВСЕХ СЕРВЕРОВ
    # ------------------------------------------------
    elif data == "check_resources":
        if not extension_manager.is_extension_enabled("resource_monitor"):
            query.edit_message_text("📊 Мониторинг ресурсов отключён")
            return
        query.edit_message_text(
            "📊 *Выберите сервер для проверки ресурсов:*",
            parse_mode="Markdown",
            reply_markup=targeted_checks.create_server_selection_menu(action="check_resources"),
        )

    # ------------------------------------------------
    # СТАТУС / ПРОВЕРКА / УПРАВЛЕНИЕ (monitor_core)
    # ------------------------------------------------
    elif data == "monitor_status":
        monitor_status(update, context)

    elif data == "manual_check":
        manual_check_handler(update, context)

    elif data == "silent_status":
        silent_status_handler(update, context)

    elif data == "force_silent":
        from core.monitor_core import force_silent_handler

        force_silent_handler(update, context)

    elif data == "force_loud":
        from core.monitor_core import force_loud_handler

        force_loud_handler(update, context)

    elif data == "auto_mode":
        from core.monitor_core import auto_mode_handler

        auto_mode_handler(update, context)

    elif data == "toggle_silent":
        from core.monitor_core import toggle_silent_mode_handler

        toggle_silent_mode_handler(update, context)

    elif data == "control_panel":
        control_panel_handler(update, context)

    elif data == "test_alert_telegram":
        from lib.alerts import send_test_telegram_alert

        sent = send_test_telegram_alert()
        query.edit_message_text(
            "✅ Тест Telegram отправлен" if sent else "❌ Тест Telegram не отправлен, смотри логи",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🧪 Повторить Telegram", callback_data="test_alert_telegram"
                        )
                    ],
                    [
                        InlineKeyboardButton("🏠 На главную", callback_data="main_menu"),
                        InlineKeyboardButton("✖️ Закрыть", callback_data="close"),
                    ],
                ]
            ),
        )

    elif data == "test_alert_matrix":
        from core.config_manager import config_manager
        from lib.alerts import init_matrix_bot, send_test_matrix_alert

        homeserver = config_manager.get_setting("MATRIX_HOMESERVER", "")
        access_token = config_manager.get_setting("MATRIX_ACCESS_TOKEN", "")
        room_id = config_manager.get_setting("MATRIX_ROOM_ID", "")
        init_matrix_bot(homeserver, access_token, room_id)

        sent = send_test_matrix_alert()
        query.edit_message_text(
            "✅ Тест Matrix отправлен" if sent else "❌ Тест Matrix не отправлен, смотри логи",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🧪 Повторить Matrix", callback_data="test_alert_matrix"
                        )
                    ],
                    [
                        InlineKeyboardButton("🏠 На главную", callback_data="main_menu"),
                        InlineKeyboardButton("✖️ Закрыть", callback_data="close"),
                    ],
                ]
            ),
        )

    elif data == "toggle_monitoring":
        toggle_monitoring_handler(update, context)

    elif data == "pause_monitoring":
        from core.monitor_core import pause_monitoring_handler

        pause_monitoring_handler(update, context)

    elif data == "resume_monitoring":
        from core.monitor_core import resume_monitoring_handler

        resume_monitoring_handler(update, context)

    elif data == "servers_list":
        from extensions.server_checks import servers_list_handler

        servers_list_handler(update, context)

    elif data == "zfs_menu":
        from bot.handlers.settings_handlers import show_zfs_main_menu

        show_zfs_main_menu(update, context)

    elif data == "zfs_pool_free_space_menu" or data.startswith("zfsp_"):
        from bot.handlers.zfs_pool_free_space_handlers import handle_callbacks

        handle_callbacks(update, context, data)
    elif data == "tls_cert_menu" or data.startswith("tls_"):
        if not extension_manager.is_extension_enabled("tls_cert_monitor"):
            query.edit_message_text("🔐 Мониторинг TLS-сертификатов отключён")
            return
        from bot.handlers.tls_cert_handlers import handle_callbacks as tls_handle_callbacks

        tls_handle_callbacks(update, context, data)
    elif data == "ids_menu" or data.startswith("ids_"):
        if not extension_manager.is_extension_enabled("ids_cert_monitor"):
            query.edit_message_text("🛡️ Мониторинг IDS и сертификата почты отключён")
            return
        from bot.handlers.ids_cert_handlers import handle_callbacks as ids_handle_callbacks

        ids_handle_callbacks(update, context, data)
    elif data == "snapshot_transfer_menu":
        if not extension_manager.is_extension_enabled("snapshot_transfer_monitor"):
            query.edit_message_text("📸 Мониторинг передачи снэпшотов отключён")
            return
        from bot.handlers.settings_handlers import show_snapshot_transfers

        show_snapshot_transfers(update, context)

    elif data.startswith("snapshot_transfer_host|"):
        if not extension_manager.is_extension_enabled("snapshot_transfer_monitor"):
            query.edit_message_text("📸 Мониторинг передачи снэпшотов отключён")
            return
        from bot.handlers.settings_handlers import show_snapshot_transfer_host_details

        host_name = data.split("|", 1)[1] if "|" in data else ""
        show_snapshot_transfer_host_details(update, context, host_name)

    elif data in ("full_report", "daily_report"):
        # в monitor_core это один и тот же handler в старом меню
        from core.monitor_core import send_morning_report_handler

        send_morning_report_handler(update, context)

    # ------------------------------------------------
    # НАСТРОЙКИ (settings_handlers)
    # ------------------------------------------------
    elif data.startswith(
        (
            "settings_",
            "set_",
            "manage_",
            "ssh_",
            "windows_",
            "server_type_",
            "report_ext_",
            # Многопользовательский режим: реестр и личные настройки доставки.
            "user_pref_",
            "user_card_",
            "user_toggle_",
            "user_role_",
            "user_delete_",
            "user_link_",
        )
    ) or data in {
        "add_chat",
        "remove_chat",
        "server_timeouts",
    }:
        # settings_handlers сам разбирает все эти ветки
        settings_callback_handler(update, context)

    # ------------------------------------------------
    # НАСТРОЙКИ БЭКАПОВ (settings_handlers)
    # ------------------------------------------------
    elif data in BACKUP_SETTINGS_CALLBACKS or data.startswith(
        (
            "delete_pattern_",
            "edit_pattern_",
            "db_default_",
            "stock_pattern_select_",
            "snapshot_host_",
        )
    ):
        settings_callback_handler(update, context)

    elif data.startswith("supplier_stock_"):
        settings_callback_handler(update, context)

    # ------------------------------------------------
    # РЕСУРСЫ: группы/списки (TargetedChecks)
    # ------------------------------------------------
    elif data.startswith("server_group_"):
        # формат: server_group_<type>_<action>
        # пример: server_group_ssh_check_resources
        parts = data.split("_", 3)
        # parts = ['server', 'group', '<type>', '<action>']
        if len(parts) == 4:
            server_type = parts[2]
            action = parts[3]
            query.edit_message_text(
                "📋 *Выберите сервер:*",
                parse_mode="Markdown",
                reply_markup=targeted_checks.create_server_group_menu(server_type, action),
            )
        else:
            query.edit_message_text("❌ Некорректные данные меню группы серверов")

    # (по желанию) QUICK SEARCH / REFRESH можно просто гасить
    elif data.startswith(("quick_search_", "refresh_")):
        _safe_answer(query, text="Функция отключена", show_alert=False)

    # ------------------------------------------------
    # БЭКАПЫ
    # ------------------------------------------------
    elif data.startswith("backup_") or data.startswith("db_"):
        backup_enabled = extension_manager.is_extension_enabled("backup_monitor")
        db_enabled = extension_manager.is_extension_enabled("database_backup_monitor")
        mail_enabled = extension_manager.is_extension_enabled("mail_backup_monitor")
        stock_enabled = extension_manager.is_extension_enabled("stock_load_monitor")

        if data.startswith("db_") and not db_enabled:
            query.edit_message_text("🗃️ Модуль бэкапов БД отключён")
            return

        if data == "backup_main" and not (
            backup_enabled or db_enabled or mail_enabled or stock_enabled
        ):
            query.edit_message_text("💾 Модуль бэкапов отключён")
            return

        if data == "backup_databases" and not db_enabled:
            query.edit_message_text("🗃️ Модуль бэкапов БД отключён")
            return

        if data == "backup_mail" and not mail_enabled:
            query.edit_message_text("📬 Модуль бэкапов почты отключён")
            return

        if data == "backup_stock_loads" and not stock_enabled:
            query.edit_message_text("📦 Модуль загрузки остатков отключён")
            return

        if (
            data.startswith("backup_")
            and data not in ("backup_main", "backup_databases", "backup_mail", "backup_stock_loads")
            and not backup_enabled
        ):
            query.edit_message_text("💾 Модуль бэкапов Proxmox отключён")
            return

        from extensions.backup_monitor.bot_handler import backup_callback

        backup_callback(update, context)
        return

    # ------------------------------------------------
    # РАСШИРЕНИЯ
    # ------------------------------------------------
    elif data == "extensions_menu":
        show_extensions_menu(update, context)

    elif data.startswith("ext_"):
        extensions_callback_handler(update, context)

    # ------------------------------------------------
    # Закрытие
    # ------------------------------------------------
    elif data == "close":
        query.delete_message()
