"""
/bot/handlers/commands.py
Server Monitoring System v9.0.17
Copyright (c) 2025 Aleksandr Sukhanov
License: MIT
Only commands, no inline buttons.
Система мониторинга серверов
Версия: 9.0.17
Автор: Александр Суханов (c)
Лицензия: MIT
Только команды, никаких inline-кнопок
"""

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.handlers.base import check_access, deny_access
from bot.menu.handlers import show_main_menu
from core.monitor_core import (
    control_command,
    manual_check_handler,
    monitor_status,
    send_morning_report_handler,
    silent_command,
)
from lib.common import debug_log


def start_command(update, context):
    show_main_menu(update, context)


def help_command(update, context):
    if not check_access(update):
        deny_access(update)
        return

    update.message.reply_text(
        "ℹ️ Используйте меню для управления мониторингом\n/history — история уведомлений чата"
        "\n/objects — серверы и поставщики в личном чате"
        "\n/channels — диагностика каналов для администратора",
        parse_mode="Markdown",
    )


def objects_command(update, context):
    from bot.handlers.base import current_user
    from lib.object_settings import allowed, interact

    actor = current_user(update)
    if (not check_access(update) or not allowed(actor)
            or update.effective_chat.id != getattr(update.effective_user, "id", None)):
        deny_access(update)
        return
    query = update.callback_query
    if query:
        query.answer()
        action = query.data.partition("|")[2]
    else:
        action = update.message.text.partition(" ")[2]
    page = interact(actor, action, "telegram")
    text = page["text"]
    if page["input"]:
        text += "\nВведите одной строкой\n/objects " + page["input"] + " значение"
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(item["label"], callback_data="objects|" + item["action"])]
        for item in page["buttons"]
    ])
    reply = query.edit_message_text if query else update.message.reply_text
    reply(text, reply_markup=keyboard, disable_web_page_preview=True)


def channels_command(update, context):
    from bot.handlers.base import current_user
    from lib import channel_diagnostics

    if not check_access(update) or not channel_diagnostics.allowed(current_user(update)):
        deny_access(update)
        return
    from lib.tunnel_control import LABELS

    args = getattr(context, "args", None) or []
    if args and args[0] == "history":
        from lib.route_stats import history

        update.message.reply_text(history(" ".join(args[1:]), "/channels")[0])
        return
    if update.effective_chat.id == getattr(getattr(update, "effective_user", None), "id", None):
        keyboard = [
            [InlineKeyboardButton(label, callback_data="tunnel|" + key)]
            for key, label in LABELS.items()
        ]
        update.message.reply_text(
            channel_diagnostics.report() + "\n/channels history — все переключения",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    else:
        update.message.reply_text(channel_diagnostics.report())


def tunnel_callback(update):
    from datetime import datetime, timezone

    from core.users import resolve_telegram_user
    from lib import channel_diagnostics, tunnel_control

    query = update.callback_query
    sender = query.from_user.id
    actor = resolve_telegram_user(str(sender))
    if update.effective_chat.id != sender or not channel_diagnostics.allowed(actor):
        query.answer("Только для администратора в личном чате", show_alert=True)
        return
    if not 0 <= (datetime.now(timezone.utc) - query.message.date).total_seconds() < 300:
        query.answer("Откройте /channels заново", show_alert=True)
        return
    action = query.data.partition("|")[2]
    query.answer("Запрос принят")
    _, text = tunnel_control.execute(action, actor, "telegram")
    query.message.reply_text(text)


def history_command(update, context):
    if not check_access(update):
        deny_access(update)
        return
    from lib.alerts import queue_history

    update.message.reply_text(
        queue_history("telegram", update.effective_chat.id, " ".join(context.args))
    )


def check_command(update, context):
    manual_check_handler(update, context)


def status_command(update, context):
    monitor_status(update, context)


def silent_mode_command(update, context):
    silent_command(update, context)


def control_panel_command(update, context):
    control_command(update, context)


def report_command(update, context):
    send_morning_report_handler(update, context)


def send_alert(message, force=False, category=None):
    """Отправляет сообщение через единый канал оповещений.

    Раньше здесь был прямой цикл по `CHAT_IDS`, который игнорировал реестр
    пользователей: сообщение уходило во все чаты независимо от личных
    подписок получателей. Теперь вызов делегируется
    `core.monitor_core.send_alert` → `lib.alerts.send_alert`, который
    раскладывает сообщение по личным каналам с учётом персональных
    фильтров (уровень, категория, тихие часы).
    """
    try:
        from core.monitor_core import send_alert as unified_send_alert

        return unified_send_alert(message, force=force, category=category)
    except Exception as e:
        debug_log(f"❌ Ошибка отправки сообщения: {e}")
        return False


def handle_check_single_server(update, context, server_ip):
    """Обработка проверки одного сервера"""
    try:
        from extensions.server_checks import check_server_availability, get_server_by_ip

        server = get_server_by_ip(server_ip)
        if not server:
            return "❌ Сервер не найден"

        is_up = check_server_availability(server)

        if is_up:
            return f"✅ Сервер {server['name']} ({server_ip}) доступен"
        return f"🔴 Сервер {server['name']} ({server_ip}) недоступен"

    except Exception as e:
        debug_log(f"❌ Ошибка проверки сервера {server_ip}: {e}")
        return f"❌ Ошибка проверки: {str(e)[:100]}"


def handle_check_server_resources(update, context, server_ip):
    """Обработка проверки ресурсов одного сервера"""
    try:
        from extensions.extension_manager import extension_manager

        if not extension_manager.is_extension_enabled("resource_monitor"):
            return "📊 Мониторинг ресурсов отключён"

        from modules.resources import resource_monitor

        resources = resource_monitor.check_single_server(server_ip)

        if not resources:
            return "❌ Не удалось получить ресурсы сервера"

        from extensions.server_checks import get_server_by_ip

        server = get_server_by_ip(server_ip)

        message = f"📊 **Ресурсы сервера {server['name']} ({server_ip})**\n\n"
        message += f"• CPU: {resources.get('cpu', 0)}%\n"
        message += f"• RAM: {resources.get('ram', 0)}%\n"
        message += f"• Disk: {resources.get('disk', 0)}%\n"
        message += f"• Метод доступа: {resources.get('access_method', 'неизвестно')}\n"
        message += f"• Время проверки: {resources.get('timestamp', 'N/A')}\n"

        from config.db_settings import RESOURCE_THRESHOLDS

        alerts = []

        cpu = resources.get("cpu", 0)
        ram = resources.get("ram", 0)
        disk = resources.get("disk", 0)

        if cpu >= RESOURCE_THRESHOLDS["cpu_critical"]:
            alerts.append(f"🚨 CPU: {cpu}% (критично)")
        elif cpu >= RESOURCE_THRESHOLDS["cpu_warning"]:
            alerts.append(f"⚠️ CPU: {cpu}% (высокая нагрузка)")

        if ram >= RESOURCE_THRESHOLDS["ram_critical"]:
            alerts.append(f"🚨 RAM: {ram}% (критично)")
        elif ram >= RESOURCE_THRESHOLDS["ram_warning"]:
            alerts.append(f"⚠️ RAM: {ram}% (мало свободной памяти)")

        if disk >= RESOURCE_THRESHOLDS["disk_critical"]:
            alerts.append(f"🚨 Disk: {disk}% (критично)")
        elif disk >= RESOURCE_THRESHOLDS["disk_warning"]:
            alerts.append(f"⚠️ Disk: {disk}% (мало места)")

        if alerts:
            message += "\n**⚠️ Предупреждения:**\n"
            for alert in alerts:
                message += f"• {alert}\n"

        return message

    except Exception as e:
        debug_log(f"❌ Ошибка проверки ресурсов сервера {server_ip}: {e}")
        return f"❌ Ошибка: {str(e)[:100]}"


def create_server_selection_keyboard(server_type=None, action="check_single"):
    """Создает клавиатуру для выбора сервера"""
    try:
        from extensions.server_checks import initialize_servers

        servers = initialize_servers()

        if server_type:
            servers = [s for s in servers if s["type"] == server_type]

        keyboard = []
        current_row = []

        for i, server in enumerate(servers):
            button_text = f"{server['name'][:15]}"
            callback_data = f"{action}_{server['ip']}"

            current_row.append(InlineKeyboardButton(button_text, callback_data=callback_data))

            if len(current_row) == 2 or i == len(servers) - 1:
                keyboard.append(current_row)
                current_row = []

        keyboard.append(
            [
                InlineKeyboardButton("🏠 На главную", callback_data="main_menu"),
                InlineKeyboardButton("✖️ Закрыть", callback_data="close"),
            ]
        )

        return InlineKeyboardMarkup(keyboard)

    except Exception as e:
        debug_log(f"❌ Ошибка создания клавиатуры выбора сервера: {e}")
        return InlineKeyboardMarkup([[]])
