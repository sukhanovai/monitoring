package ru.monitoring.mobile.ui

import android.content.Context
import android.os.Build
import android.util.Log
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import java.io.PrintWriter
import java.io.StringWriter
import java.net.ConnectException
import java.net.InetSocketAddress
import java.net.URI
import java.net.SocketTimeoutException
import java.net.UnknownHostException
import java.time.LocalDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.temporal.ChronoUnit
import java.util.Date
import javax.net.ssl.SNIHostName
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLException
import javax.net.ssl.SSLSocket
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import retrofit2.HttpException
import ru.monitoring.mobile.BuildConfig
import ru.monitoring.mobile.api.ApiFactory
import ru.monitoring.mobile.api.AddWindowsCredentialRequest
import ru.monitoring.mobile.api.AddServerRequest
import ru.monitoring.mobile.api.AuthTokenExchangeRequest
import ru.monitoring.mobile.api.AvailabilityItem
import ru.monitoring.mobile.api.BotChatRequest
import ru.monitoring.mobile.api.CreateWindowsTypeRequest
import ru.monitoring.mobile.api.ControlActionRequest
import ru.monitoring.mobile.api.ControlActionResult
import ru.monitoring.mobile.api.ExtensionItem
import ru.monitoring.mobile.api.ReportExtensionOption
import ru.monitoring.mobile.api.SettingsReportRequest
import ru.monitoring.mobile.api.SettingsReportResponse
import ru.monitoring.mobile.api.ExtensionUpdateRequest
import ru.monitoring.mobile.api.ExtensionsActionRequest
import ru.monitoring.mobile.api.ExtensionsActionResponse
import ru.monitoring.mobile.api.AlertCategoryOption
import ru.monitoring.mobile.api.CreateUserRequest
import ru.monitoring.mobile.api.LinkChannelRequest
import ru.monitoring.mobile.api.MeNotificationsRequest
import ru.monitoring.mobile.api.MergeWindowsTypesRequest
import ru.monitoring.mobile.api.MenuOption
import ru.monitoring.mobile.api.MobileTokenRefresher
import ru.monitoring.mobile.api.MorningReportPayload
import ru.monitoring.mobile.api.ManagedServer
import ru.monitoring.mobile.api.RegistryUser
import ru.monitoring.mobile.api.RenameWindowsTypeRequest
import ru.monitoring.mobile.api.ServerAvailability
import ru.monitoring.mobile.api.SettingsAuthRequest
import ru.monitoring.mobile.api.SettingsBotRequest
import ru.monitoring.mobile.api.SettingsMatrixBotRequest
import ru.monitoring.mobile.api.SettingsMonitoringRequest
import ru.monitoring.mobile.api.SettingsTimeRequest
import ru.monitoring.mobile.api.SettingsWebAuthRequest
import ru.monitoring.mobile.api.TlsDiagnosticsRequest
import ru.monitoring.mobile.api.ToggleServerEnabledRequest
import ru.monitoring.mobile.api.UpdateServerRequest
import ru.monitoring.mobile.api.WindowsCredential
import ru.monitoring.mobile.api.WindowsTypeItem
import ru.monitoring.mobile.logging.ConnectionLogger
import ru.monitoring.mobile.notifications.MorningReportWorker
import ru.monitoring.mobile.notifications.ServerDownAlertWorker
import ru.monitoring.mobile.storage.AppPreferences

class MainViewModel(
    private val appContext: Context,
    private val preferences: AppPreferences
) : ViewModel() {
    private companion object {
        private const val TAG_SYNC = "MonitoringSync"
    }
    // Берём реальную версию сборки из BuildConfig (gradle.properties → ANDROID_VERSION_NAME),
    // отрезая суффикс flavor'а (-legacy/-compactops), чтобы не хардкодить и не отставать
    // от канонической версии. Раньше тут была зашитая строка, которую забывали бампать.
    private val projectVersion: String =
        Regex("""^\d+\.\d+\.\d+""").find(BuildConfig.VERSION_NAME)?.value
            ?: BuildConfig.VERSION_NAME
    private val certificateExpiryWarningDays = 14L
    private val syncTimeFormatter = DateTimeFormatter.ofPattern("HH:mm:ss")
    private val problemBackupMarkers = listOf("❌", "⚠️", "🚨", "🆘", "⛔", "🔴", "🟠", "⚪")
    private val problemBackupKeywords = listOf("failed", "error", "problem", "down", "ошиб", "проблем", "недоступ", "не найден", "no backup")
    private val fallbackUpdateUrl = "https://github.com/sukhanovai/monitoring/releases/latest"
    private val mailBackupHistoryRegexes = listOf(
        Regex(pattern = """^([✅✔❌⚠️🚨])\s*(.+?)\s*[—-]\s*(.+?)\s*\(([^()]+)\)\s*$"""),
        Regex(pattern = """^([✅✔❌⚠️🚨])\s*(?:Почта:\s*)?(.+?)\s+(/.+?)\s*\(([^()]+)\)\s*$""")
    )
    private val mailBackupVolumeRegexes = listOf(
        Regex("""([0-9]+(?:[.,][0-9]+)?\s*(?:B|KB|MB|GB|TB|KiB|MiB|GiB|TiB|байт(?:а|ов)?))""", RegexOption.IGNORE_CASE),
        Regex("""об(?:ъ|ь)ем\s*[:=-]?\s*([0-9]+(?:[.,][0-9]+)?\s*\S+)""", RegexOption.IGNORE_CASE),
        Regex("""size\s*[:=-]?\s*([0-9]+(?:[.,][0-9]+)?\s*\S+)""", RegexOption.IGNORE_CASE)
    )
    private val extensionMainMenuActions = setOf(
        "zfs",
        "zfs_menu",
        "zfs_pool_free_space_menu",
        "snapshot_transfer_menu",
        "backup_hosts",
        "backup_databases",
        "backup_mail",
        "backup_stock_loads",
        "backup_nas_transfer",
        "backup_config_console",
        "tls_cert_monitor_status",
        "ids_cert_monitor_status",
        "supplier_stock_reports",
        "settings_patterns_proxmox"
    )
    private val extensionControlActions = setOf(
        "zfs",
        "zfs_menu",
        "zfs_pool_free_space_menu",
        "snapshot_transfer_menu",
        "backup_proxmox",
        "backup_stock_loads",
        "backup_nas_transfer",
        "backup_config_console",
        "tls_cert_monitor_status",
        "ids_cert_monitor_status",
        "supplier_stock_reports",
    )
    private val extensionSettingsControlActions = extensionControlActions + setOf("open_extensions_settings")
    private val extensionActionToIdMatchers = listOf<Pair<(String) -> Boolean, String>>(
        Pair({ action -> action == "check_resources" }, "resource_monitor"),
        Pair({ action -> action == "zfs" || action == "zfs_menu" || action.startsWith("settings_zfs") }, "zfs_monitor"),
        Pair({ action -> action == "zfs_pool_free_space_menu" || action.startsWith("zfsp_") }, "zfs_pool_free_space_monitor"),
        Pair({ action -> action == "snapshot_transfer_menu" || action.startsWith("snapshot_transfer_host_") }, "snapshot_transfer_monitor"),
        Pair({ action -> action == "backup_proxmox" || action.startsWith("backup_host_") }, "backup_monitor"),
        Pair({ action -> action == "backup_databases" || action.startsWith("db_detail_") }, "database_backup_monitor"),
        Pair({ action -> action.startsWith("backup_mail") }, "mail_backup_monitor"),
        Pair({ action -> action == "backup_stock_loads" }, "stock_load_monitor"),
        Pair({ action -> action == "backup_nas_transfer" }, "nas_transfer_monitor"),
        Pair({ action -> action == "backup_config_console" || action.startsWith("backup_cc_host|") || action == "backup_cc_final" }, "config_console_backup_monitor"),
        Pair({ action -> action == "tls_cert_monitor_status" }, "tls_cert_monitor"),
        Pair({ action -> action == "ids_cert_monitor_status" || action.startsWith("ids_") }, "ids_cert_monitor"),
        Pair({ action -> action == "supplier_stock_reports" || action.startsWith("supplier_stock_reports_") || action.startsWith("supplier_stock_report_source_day|") }, "supplier_stock_files")
    )
    private val extensionSettingsFallbackActions = listOf(
        Triple("zfs_monitor", "🧊 zfs статусы", "settings_zfs"),
        Triple("backup_monitor", "💾 Бэкапы Proxmox", "settings_ext_backup_proxmox"),
        Triple("database_backup_monitor", "🗃️ Бэкапы БД", "settings_ext_backup_db"),
        Triple("mail_backup_monitor", "📬 Бэкапы почты", "settings_ext_backup_mail"),
        Triple("zfs_pool_free_space_monitor", "💽 zfs место", "zfs_pool_free_space_menu"),
        Triple("stock_load_monitor", "📦 Загрузка остатков 1С", "settings_ext_stock_load"),
        Triple("nas_transfer_monitor", "📤 Передача на NAS", "settings_ext_nas"),
        Triple("config_console_backup_monitor", "🗂️ Конфиги и истории", "settings_ext_config_console"),
        Triple("supplier_stock_files", "📦 Остатки поставщиков", "settings_ext_supplier_stock"),
        Triple("resource_monitor", "💻 Ресурсы", "settings_resources")
    )
    private val localExtensionsSettingsBackAction = "settings_extensions_back_local"
    private val localExtensionsSettingsCloseAction = "settings_extensions_close_local"
    private val localResourceThresholdActions = setOf(
        "set_cpu_warning",
        "set_cpu_critical",
        "set_ram_warning",
        "set_ram_critical",
        "set_disk_warning",
        "set_disk_critical"
    )
    private val localResourcesSettingsActions = listOf(
        MenuOption(label = "💻 CPU предупреждение", action = "set_cpu_warning"),
        MenuOption(label = "💻 CPU критический", action = "set_cpu_critical"),
        MenuOption(label = "🧠 RAM предупреждение", action = "set_ram_warning"),
        MenuOption(label = "🧠 RAM критический", action = "set_ram_critical"),
        MenuOption(label = "💾 Disk предупреждение", action = "set_disk_warning"),
        MenuOption(label = "💾 Disk критический", action = "set_disk_critical"),
        MenuOption(label = "↩️ Назад", action = localExtensionsSettingsBackAction),
        MenuOption(label = "✖️ Закрыть", action = localExtensionsSettingsCloseAction)
    )
    private val morningReportActions = listOf("send_morning_report", "morning_report")
    private val syncProgressPartsTotal = 2
    private var syncProgressSessionId = 0
    private var syncProgressCompletedParts = 0


    private fun currentApi() = ApiFactory.createApi(
        tokenProvider = { normalizeToken(state.token.ifBlank { preferences.apiToken }) },
        baseUrlProvider = { normalizeBaseUrlInput(state.baseUrlInput.ifBlank { preferences.apiBaseUrl }) },
        tokenRefresher = ::refreshSessionToken
    )

    // Без tokenRefresher → у клиента нет Authenticator → переобмен по bootstrap
    // не зациклится сам на себя (reissue, получивший 401, не дёргает reissue снова).
    private fun apiForToken(rawToken: String) = ApiFactory.createApi(
        tokenProvider = { normalizeToken(rawToken) },
        baseUrlProvider = { normalizeBaseUrlInput(state.baseUrlInput.ifBlank { preferences.apiBaseUrl }) }
    )

    private val sharedTokenRefresher = MobileTokenRefresher.forPreferences(preferences)

    // Вызывается из OkHttp Authenticator (фоновый поток) при ответе 401. Сам
    // переобмен bootstrap→session и его персист — в MobileTokenRefresher (общий
    // с фоновыми воркерами). Здесь дополнительно синхронизируем Compose-state:
    // tokenProvider у currentApi() читает state.token раньше preferences.apiToken,
    // без обновления state повтор запроса ушёл бы со старым (мёртвым) токеном.
    private fun refreshSessionToken(): String? {
        val newToken = sharedTokenRefresher()
        if (!newToken.isNullOrBlank()) {
            state = state.copy(token = newToken)
        }
        return newToken
    }

    var state by mutableStateOf(MainUiState())
        private set

    private fun normalizeToken(rawToken: String): String = rawToken
        .trim()
        .removePrefix("Bearer ")
        .removePrefix("bearer ")
        .replace("\\s+".toRegex(), "")
        .trim()

    private fun normalizeBaseUrlInput(rawUrl: String): String {
        val trimmed = rawUrl.trim()
        if (trimmed.isBlank()) return "https://api.202020.ru:8443/"
        return if (trimmed.endsWith('/')) trimmed else "$trimmed/"
    }

    private fun isProblemBackupLabel(label: String): Boolean {
        val normalized = label.lowercase()
        return problemBackupMarkers.any { marker -> label.contains(marker) } ||
            problemBackupKeywords.any { keyword -> normalized.contains(keyword) }
    }

    private fun isProblemBackupOption(option: MenuOption): Boolean {
        val label = option.label?.trim().orEmpty()
        val action = option.action?.trim().orEmpty()
        val callbackAction = option.callbackData?.trim().orEmpty()
        val callbackActionCamel = option.callbackDataCamel?.trim().orEmpty()
        val normalizedAction = listOf(action, callbackAction, callbackActionCamel)
            .joinToString(" ")
            .lowercase()
        return isProblemBackupLabel(label) ||
            problemBackupKeywords.any { keyword -> normalizedAction.contains(keyword) }
    }

    private data class BackupTileSummary(
        val ratioText: String,
        val hasProblem: Boolean
    )

    private fun isDisabledProxmoxBackupOption(option: MenuOption): Boolean {
        val label = option.label?.trim().orEmpty()
        if (label.startsWith("⚪")) return true

        val normalizedLabel = normalizeRussianText(label)
        return normalizedLabel.contains("отключ") || normalizedLabel.contains("выключ")
    }

    private fun buildProxmoxBackupTileSummary(response: ControlActionResult?): BackupTileSummary? {
        if (response == null) return null

        val options = resolveControlActionMenuOptions(response)
        if (options.isEmpty()) return buildBackupTileSummary(response)

        val enabledOptions = options.filterNot { option -> isDisabledProxmoxBackupOption(option) }
        if (enabledOptions.isEmpty()) {
            return BackupTileSummary(
                ratioText = "0/0",
                hasProblem = false
            )
        }

        val problemHosts = enabledOptions.count { option -> isProblemBackupOption(option) }
        val okHosts = (enabledOptions.size - problemHosts).coerceAtLeast(0)

        return BackupTileSummary(
            ratioText = "$okHosts/${enabledOptions.size}",
            hasProblem = problemHosts > 0
        )
    }

    private fun isDisabledDatabaseBackupOption(option: MenuOption): Boolean {
        val label = option.label?.trim().orEmpty()
        if (label.startsWith("⚪")) return true

        val normalizedLabel = normalizeRussianText(label)
        return normalizedLabel.contains("мониторинг отключ")
    }

    private fun buildDatabaseBackupTileSummary(response: ControlActionResult?): BackupTileSummary? {
        if (response == null) return null

        val options = resolveControlActionMenuOptions(response)
            .filter { option ->
                val action = option.action?.trim().orEmpty()
                val callbackAction = option.callbackData?.trim().orEmpty()
                val callbackActionCamel = option.callbackDataCamel?.trim().orEmpty()
                listOf(action, callbackAction, callbackActionCamel).any { it.startsWith("db_detail_") }
            }
        if (options.isEmpty()) return buildBackupTileSummary(response)

        val enabledOptions = options.filterNot { option -> isDisabledDatabaseBackupOption(option) }
        if (enabledOptions.isEmpty()) {
            return BackupTileSummary(
                ratioText = "0/0",
                hasProblem = false
            )
        }

        val problemDatabases = enabledOptions.count { option -> isProblemBackupOption(option) }
        val okDatabases = (enabledOptions.size - problemDatabases).coerceAtLeast(0)

        return BackupTileSummary(
            ratioText = "$okDatabases/${enabledOptions.size}",
            hasProblem = problemDatabases > 0
        )
    }

    private val backupSummaryNumberRegex = Regex("""(\d+)""")
    private val backupSummaryStatusLineRegex = Regex("""^\s*([✅✔❌⚠️🚨🟢🟡⚪]).*$""")
    private val backupSuccessRatioRegex = Regex("""(\d+)\s*/\s*(\d+)\s+успеш""", RegexOption.IGNORE_CASE)
    private val zfsSummaryRegex = Regex(
        """(?i)(серверов|пулов)\s*:\s*(\d+)\s*\(\s*(?:🟢|✅|✔️?)?\s*(\d+)\s*(?:/|,)\s*(?:🔴|❌|⚠️)?\s*(\d+)\s*\)"""
    )
    private val zfsStatusLineRegex = Regex("""^[•\-]\s*(.+?):\s*([A-Z_]+)\s*(?:\((.+)\))?$""")
    private val zfsStatusEmojiLineRegex = Regex("""^[🟢🟡🔴❌⚠️✅✔️]\s+`?([^`]+?)`?\s*:\s*`?([A-Z_]+)`?\s*\((.+)\)$""")
    private val zfsPoolsTotalLineRegex = Regex("""(?i)(?:пулов|pools)\s*[:=]\s*(\d+)""")
    private val zfsProblemStates = setOf(
        "DEGRADED",
        "FAULTED",
        "OFFLINE",
        "REMOVED",
        "UNAVAIL",
        "SUSPENDED"
    )

    private fun normalizeRussianText(value: String): String {
        return value.lowercase().replace('ё', 'е')
    }

    private fun extractSummaryValue(message: String, marker: String): Int? {
        val normalizedMarker = normalizeRussianText(marker)
        val line = message
            .lineSequence()
            .firstOrNull { normalizeRussianText(it).contains(normalizedMarker) }
            .orEmpty()
        return backupSummaryNumberRegex.find(line)?.value?.toIntOrNull()
    }

    private fun buildSnapshotTransferTileSummary(response: ControlActionResult?): BackupTileSummary? {
        if (response == null) return null

        val message = resolveControlActionMessage(response)
        val summaryMatch = Regex("""(?:Всего хостов|Хостов):\s*(\d+).*?🟢\s*(\d+).*?🔴\s*(\d+)""")
            .find(message.replace("\n", " "))
        if (summaryMatch != null) {
            val total = summaryMatch.groupValues.getOrNull(1)?.toIntOrNull()
            val ok = summaryMatch.groupValues.getOrNull(2)?.toIntOrNull()
            val problems = summaryMatch.groupValues.getOrNull(3)?.toIntOrNull()
            if (total != null && total > 0 && ok != null && problems != null) {
                return BackupTileSummary(
                    ratioText = "$ok/$total",
                    hasProblem = problems > 0
                )
            }
        }

        val options = resolveControlActionMenuOptions(response)
            .filter { option ->
                val action = resolveMenuOptionAction(option)
                action.startsWith("snapshot_transfer_host_")
            }
        if (options.isNotEmpty()) {
            val problems = options.count { option ->
                val label = option.label?.trim().orEmpty()
                label.startsWith("🔴") || label.startsWith("⚪")
            }
            val total = options.size
            val ok = (total - problems).coerceAtLeast(0)
            return BackupTileSummary(
                ratioText = "$ok/$total",
                hasProblem = problems > 0
            )
        }
        return null
    }

    private fun buildTlsCertTileSummary(response: ControlActionResult?): BackupTileSummary? {
        if (response == null) return null

        // build_status_lines() из extensions/tls_cert_monitor.py выдаёт строку
        // "• Сертификатов: N · 🚨 M" — берём всего/проблемных оттуда
        // (раньше было «Доменов», поддерживаем оба варианта).
        val message = resolveControlActionMessage(response)
        val match = Regex("""(?:Сертификатов|Доменов):\s*(\d+).*?🚨\s*(\d+)""")
            .find(message.replace("\n", " "))
        if (match != null) {
            val total = match.groupValues.getOrNull(1)?.toIntOrNull()
            val alerts = match.groupValues.getOrNull(2)?.toIntOrNull()
            if (total != null && alerts != null) {
                val ok = (total - alerts).coerceAtLeast(0)
                return BackupTileSummary(
                    ratioText = "$ok/$total",
                    hasProblem = alerts > 0
                )
            }
        }
        return null
    }

    private fun buildIdsCertTileSummary(response: ControlActionResult?): BackupTileSummary? {
        if (response == null) return null

        // build_status_lines() из extensions/ids_cert_monitor.py выдаёт строку
        // "Контейнеров в норме: X/Y · 🔴 N · 🟡 M". Журнал и справка этой
        // строки не содержат — тогда плашку не трогаем (null).
        val message = resolveControlActionMessage(response)
        val match = Regex("""Контейнеров в норме:\s*(\d+)/(\d+)""").find(message) ?: return null
        val ok = match.groupValues.getOrNull(1)?.toIntOrNull() ?: return null
        val total = match.groupValues.getOrNull(2)?.toIntOrNull() ?: return null
        val crit = Regex("""🔴\s*(\d+)""").find(message.substring(match.range.first))
            ?.groupValues?.getOrNull(1)?.toIntOrNull() ?: 0
        val warn = Regex("""🟡\s*(\d+)""").find(message.substring(match.range.first))
            ?.groupValues?.getOrNull(1)?.toIntOrNull() ?: 0
        return BackupTileSummary(
            ratioText = "$ok/$total",
            hasProblem = ok < total || crit > 0 || warn > 0
        )
    }

    private fun buildBackupTileSummary(response: ControlActionResult?): BackupTileSummary? {
        if (response == null) return null

        val message = resolveControlActionMessage(response)
        backupSuccessRatioRegex.find(message)?.let { match ->
            val ok = match.groupValues.getOrNull(1)?.toIntOrNull() ?: return@let
            val total = match.groupValues.getOrNull(2)?.toIntOrNull() ?: return@let
            if (total > 0) {
                return BackupTileSummary(
                    ratioText = "$ok/$total",
                    hasProblem = ok < total
                )
            }
        }

        val zfsMatches = zfsSummaryRegex.findAll(message).toList()
        if (zfsMatches.isNotEmpty()) {
            val serverMatch = zfsMatches.firstOrNull { match ->
                normalizeRussianText(match.groupValues.getOrNull(1).orEmpty()) == "серверов"
            }
            val selectedMatch = serverMatch ?: zfsMatches.first()
            val ok = selectedMatch.groupValues.getOrNull(3)?.toIntOrNull() ?: 0
            val problems = selectedMatch.groupValues.getOrNull(4)?.toIntOrNull() ?: 0
            val total = selectedMatch.groupValues.getOrNull(2)?.toIntOrNull() ?: (ok + problems)
            if (total > 0) {
                return BackupTileSummary(
                    ratioText = "$ok/$total",
                    hasProblem = problems > 0 || ok < total
                )
            }
        }

        val poolsTotalFromMessage = message.lineSequence()
            .map { line -> line.trim() }
            .mapNotNull { line -> zfsPoolsTotalLineRegex.find(line)?.groupValues?.getOrNull(1)?.toIntOrNull() }
            .firstOrNull()
        if (poolsTotalFromMessage != null && poolsTotalFromMessage > 0) {
            val problemPoolsFromMessage = message.lineSequence()
                .map { line -> line.trim() }
                .firstNotNullOfOrNull { line ->
                    Regex("""[🚨🔴❌⚠️]\s*(\d+)""").find(line)?.groupValues?.getOrNull(1)?.toIntOrNull()
                } ?: 0
            val okPools = (poolsTotalFromMessage - problemPoolsFromMessage).coerceAtLeast(0)
            return BackupTileSummary(
                ratioText = "$okPools/$poolsTotalFromMessage",
                hasProblem = problemPoolsFromMessage > 0
            )
        }

        // Парсим только секцию со статусами пулов ZFS, исключая блок
        // «💽 Свободное место ZFS», где у строк-пулов в скобках указано
        // занятое место, а не STATE из zpool status.
        val zfsStatusSection = run {
            val freeSpaceIndex = message.indexOf("💽 Свободное место")
            if (freeSpaceIndex >= 0) message.substring(0, freeSpaceIndex) else message
        }
        val zfsStatusLines = zfsStatusSection.lineSequence()
            .map { line ->
                line.trim()
                    .removePrefix("*")
                    .removeSuffix("*")
                    .trim()
            }
            .mapNotNull { line -> zfsStatusLineRegex.matchEntire(line) }
            .toList()
        val zfsStatusEmojiLines = zfsStatusSection.lineSequence()
            .map { line -> line.trim() }
            .mapNotNull { line -> zfsStatusEmojiLineRegex.matchEntire(line) }
            .toList()
        val resolvedZfsStatusLines = if (zfsStatusLines.isNotEmpty()) zfsStatusLines else zfsStatusEmojiLines
        if (resolvedZfsStatusLines.isNotEmpty()) {
            val total = resolvedZfsStatusLines.size
            val problems = resolvedZfsStatusLines.count { match ->
                val state = match.groupValues.getOrNull(2)?.trim().orEmpty().uppercase()
                zfsProblemStates.contains(state) || state !in setOf("ONLINE", "HEALTHY", "OK")
            }
            val ok = (total - problems).coerceAtLeast(0)
            return BackupTileSummary(
                ratioText = "$ok/$total",
                hasProblem = problems > 0
            )
        }

        val hasZfsStatusHeader = zfsStatusSection.contains("ZFS статусы", ignoreCase = true)
        if (hasZfsStatusHeader) {
            return BackupTileSummary(
                ratioText = "0/0",
                hasProblem = false
            )
        }

        val okFromMessage = extractSummaryValue(message, "Без проблем")
        val problemsFromMessage = extractSummaryValue(message, "Проблемных")
        val totalFromMessage = extractSummaryValue(message, "Всего хостов")
            ?: extractSummaryValue(message, "Баз в отчёте")
            ?: extractSummaryValue(message, "Всего баз")
            ?: extractSummaryValue(message, "Всего БД")
            ?: extractSummaryValue(message, "Всего")
            ?: extractSummaryValue(message, "В мониторинге")
        val statusLines = message.lineSequence()
            .map { line -> line.trim() }
            .filter { line -> backupSummaryStatusLineRegex.matches(line) }
            .toList()
        val okFromStatusLines = statusLines.count { line ->
            line.startsWith("✅") || line.startsWith("✔") || line.startsWith("🟢")
        }
        val problemsFromStatusLines = statusLines.size - okFromStatusLines

        val total = totalFromMessage
            ?: resolveControlActionMenuOptions(response).size
            ?: statusLines.size
            ?: 0
        val problems = problemsFromMessage
            ?: resolveControlActionMenuOptions(response).count { option -> isProblemBackupOption(option) }
                .takeIf { it > 0 }
            ?: problemsFromStatusLines
        val ok = okFromMessage ?: (total - problems).coerceAtLeast(0)

        if (total <= 0) {
            if (message.contains("данные по базам пока отсутствуют", ignoreCase = true)) {
                return BackupTileSummary(
                    ratioText = "0/0",
                    hasProblem = false
                )
            }
            return null
        }

        return BackupTileSummary(
            ratioText = "$ok/$total",
            hasProblem = problems > 0 || ok < total
        )
    }

    // Дашборд «📦 Остатки поставщиков» имеет собственный формат сводки —
    // строку-счётчик `✅ N   🟡 N   🔴 N   всего N`. Универсальный
    // buildBackupTileSummary парсил её неверно (брал первое число из строки
    // «всего …» как итог), из-за чего на плашке появлялось, например, «5/17»
    // вместо корректного «успешных/всего». Здесь разбираем строку явно:
    // числитель — поставщики без проблем (✅), знаменатель — всего поставщиков.
    private val supplierStockCountsRegex = Regex(
        """✅\s*(\d+).*?🟡\s*(\d+).*?🔴\s*(\d+).*?всего\s*(\d+)""",
        RegexOption.IGNORE_CASE
    )

    private fun buildSupplierStockTileSummary(response: ControlActionResult?): BackupTileSummary? {
        if (response == null) return null
        val message = resolveControlActionMessage(response)
        val match = supplierStockCountsRegex.find(message.replace("\n", " "))
            ?: return buildBackupTileSummary(response)
        val success = match.groupValues.getOrNull(1)?.toIntOrNull()
            ?: return buildBackupTileSummary(response)
        val warning = match.groupValues.getOrNull(2)?.toIntOrNull() ?: 0
        val error = match.groupValues.getOrNull(3)?.toIntOrNull() ?: 0
        val total = match.groupValues.getOrNull(4)?.toIntOrNull()
            ?: return buildBackupTileSummary(response)
        if (total <= 0) {
            return BackupTileSummary(ratioText = "0/0", hasProblem = false)
        }
        return BackupTileSummary(
            ratioText = "$success/$total",
            hasProblem = (warning + error) > 0 || success < total
        )
    }

    fun loadInitialState() {
        val token = normalizeToken(preferences.apiToken)
        if (token != preferences.apiToken) preferences.apiToken = token

        state = state.copy(
            token = token,
            baseUrlInput = preferences.apiBaseUrl,
            webInterfaceUrlInput = preferences.webInterfaceUrl,
            themeMode = preferences.themeMode,
            morningReportNotificationsEnabled = preferences.morningReportNotificationsEnabled,
            morningReportText = preferences.morningReportText,
            morningReportPayload = ApiFactory.morningReportFromJson(preferences.morningReportSectionsJson),
            morningReportReceivedAt = preferences.morningReportReceivedAt,
            morningReportUnread = preferences.morningReportUnread,
            projectVersion = projectVersion,
            updateBranch = preferences.updateBranch
        )

        if (token.isNotBlank()) {
            loadStartupEssentials()
            checkMobileVersion()
        }
        rescheduleBackgroundWorkers()
    }

    // Лёгкий старт: при запуске тянем только то, что нужно чтобы отрисовать
    // дашборд — список включённых расширений (какие плитки показывать) и
    // текущий режим работы (плитка «Режим»). Тяжёлые данные каждой плитки
    // (бэкапы, zfs, доступность серверов) грузятся лениво по тапу — см.
    // loadTileData(). Это резко ускоряет ввод приложения в рабочее состояние.
    fun loadStartupEssentials() {
        val effectiveToken = normalizeToken(state.token.ifBlank { preferences.apiToken })
        if (effectiveToken.isBlank()) return
        settingsAutoLoaded = false
        state = state.copy(
            loadedTileIds = emptySet(),
            loadingTileIds = emptySet(),
            allDataLoaded = false
        )
        viewModelScope.launch {
            state = state.copy(isLoading = true)
            val (extensions, control) = withContext(Dispatchers.IO) {
                val extensions = runCatching { currentApi().getExtensionsSettings() }.getOrNull()
                val control = runCatching { currentApi().getControlStatus() }.getOrNull()
                extensions to control
            }
            state = state.copy(
                isLoading = false,
                extensions = extensions?.items ?: state.extensions,
                tunnelActions = control?.tunnelActions.orEmpty(),
                channelReport = control?.channelReport,
                monitoringStatusText = when {
                    control?.monitoringActive == true -> "🟢 Активен"
                    control?.monitoringActive == false -> "🔴 Приостановлен"
                    else -> state.monitoringStatusText
                },
                silentStatusText = when (control?.silentMode) {
                    "force_quiet" -> "🔇 Принудительно тихий"
                    "force_loud" -> "🔊 Принудительно громкий"
                    "auto" -> if (control.silentActive == true) "🔇 Авто (сейчас тихий)" else "🔊 Авто (сейчас громкий)"
                    else -> state.silentStatusText
                }
            )
        }
    }

    // Ленивая загрузка данных одной плитки по тапу, пока она в состоянии «?».
    // Каждой плитке соответствует свой минимальный набор запросов.
    fun loadTileData(tileId: String) {
        if (tileId == "modes") return
        if (tileId in state.loadingTileIds || tileId in state.loadedTileIds) return
        val effectiveToken = normalizeToken(state.token.ifBlank { preferences.apiToken })
        if (effectiveToken.isBlank()) {
            state = state.copy(
                message = "Не задан токен доступа. Укажите токен в Настройках и сохраните его.",
                messageSource = "global"
            )
            return
        }
        state = state.copy(loadingTileIds = state.loadingTileIds + tileId)
        viewModelScope.launch {
            when (tileId) {
                "servers" -> {
                    val servers = withContext(Dispatchers.IO) {
                        runCatching { currentApi().getServersSettings() }.getOrNull()
                    }
                    if (servers != null) {
                        state = state.copy(managedServers = servers.items)
                    }
                    refreshAvailability()
                }
                "extension_resource_monitor",
                "extension_web",
                "extension_mail" -> {
                    val extensions = withContext(Dispatchers.IO) {
                        runCatching { currentApi().getExtensionsSettings() }.getOrNull()
                    }
                    if (extensions != null) {
                        state = state.copy(extensions = extensions.items)
                    }
                }
                "extension_backup_monitor" -> {
                    val response = withContext(Dispatchers.IO) {
                        runCatching { currentApi().runControlAction(ControlActionRequest("backup_proxmox")) }.getOrNull()
                    }
                    val summary = buildProxmoxBackupTileSummary(response)
                    state = state.copy(
                        backupProxmoxSummary = summary?.ratioText ?: state.backupProxmoxSummary,
                        backupProxmoxHasProblemItems = summary?.hasProblem ?: state.backupProxmoxHasProblemItems
                    )
                }
                "extension_database_backup_monitor" -> {
                    val response = withContext(Dispatchers.IO) {
                        runCatching { currentApi().runControlAction(ControlActionRequest("backup_databases")) }.getOrNull()
                    }
                    val summary = buildDatabaseBackupTileSummary(response)
                    state = state.copy(
                        backupDatabasesSummary = summary?.ratioText ?: state.backupDatabasesSummary,
                        backupDatabasesHasProblemItems = summary?.hasProblem ?: state.backupDatabasesHasProblemItems
                    )
                }
                "extension_mail_backup_monitor" -> {
                    val response = withContext(Dispatchers.IO) {
                        runCatching { currentApi().runControlAction(ControlActionRequest("backup_mail")) }.getOrNull()
                    }
                    val summary = buildBackupTileSummary(response)
                    val mailVolume = parseMailBackupHistory(response?.message.orEmpty())
                        ?.items
                        ?.firstOrNull()
                        ?.size
                        ?: extractMailBackupVolume(response?.message.orEmpty())
                    state = state.copy(
                        backupMailSummary = summary?.ratioText ?: state.backupMailSummary,
                        backupMailHasProblemItems = summary?.hasProblem ?: state.backupMailHasProblemItems,
                        mailBackupLastVolume = mailVolume ?: state.mailBackupLastVolume
                    )
                }
                "extension_zfs_monitor" -> {
                    val bundle = withContext(Dispatchers.IO) {
                        runCatching {
                            val zfsRoot = currentApi().runControlAction(ControlActionRequest("zfs_menu"))
                            fetchZfsLatestStatusesResponse(zfsRoot)
                        }.getOrNull()
                    }
                    val summary = buildBackupTileSummary(bundle?.second)
                        ?: buildBackupTileSummary(bundle?.first)
                    state = state.copy(
                        zfsSummary = summary?.ratioText ?: state.zfsSummary,
                        zfsHasProblemItems = summary?.hasProblem ?: state.zfsHasProblemItems
                    )
                }
                "extension_zfs_pool_free_space_monitor" -> {
                    val response = withContext(Dispatchers.IO) {
                        runCatching { currentApi().runControlAction(ControlActionRequest("zfs_pool_free_space_menu")) }.getOrNull()
                    }
                    val summary = buildBackupTileSummary(response)
                    state = state.copy(
                        zfsPoolFreeSpaceSummary = summary?.ratioText ?: state.zfsPoolFreeSpaceSummary,
                        zfsPoolFreeSpaceHasProblemItems = summary?.hasProblem ?: state.zfsPoolFreeSpaceHasProblemItems
                    )
                }
                "extension_ids_cert_monitor" -> {
                    val response = withContext(Dispatchers.IO) {
                        runCatching { currentApi().runControlAction(ControlActionRequest("ids_cert_monitor_status")) }.getOrNull()
                    }
                    val summary = buildIdsCertTileSummary(response)
                    state = state.copy(
                        idsCertSummary = summary?.ratioText ?: state.idsCertSummary,
                        idsCertHasProblemItems = summary?.hasProblem ?: state.idsCertHasProblemItems
                    )
                }
                "extension_snapshot_transfer_monitor" -> {
                    val response = withContext(Dispatchers.IO) {
                        runCatching { currentApi().runControlAction(ControlActionRequest("snapshot_transfer_menu")) }.getOrNull()
                    }
                    val summary = buildSnapshotTransferTileSummary(response)
                    state = state.copy(
                        snapshotTransferSummary = summary?.ratioText ?: state.snapshotTransferSummary,
                        snapshotTransferHasProblemItems = summary?.hasProblem ?: state.snapshotTransferHasProblemItems
                    )
                }
                "extension_stock_load_monitor" -> {
                    val response = withContext(Dispatchers.IO) {
                        runCatching { currentApi().runControlAction(ControlActionRequest("backup_stock_loads")) }.getOrNull()
                    }
                    val summary = buildBackupTileSummary(response)
                    state = state.copy(
                        backupStockLoadsSummary = summary?.ratioText ?: state.backupStockLoadsSummary,
                        backupStockLoadsHasProblemItems = summary?.hasProblem ?: state.backupStockLoadsHasProblemItems
                    )
                }
                "extension_nas_transfer_monitor" -> {
                    val response = withContext(Dispatchers.IO) {
                        runCatching { currentApi().runControlAction(ControlActionRequest("backup_nas_transfer")) }.getOrNull()
                    }
                    val summary = buildBackupTileSummary(response)
                    state = state.copy(
                        backupNasTransferSummary = summary?.ratioText ?: state.backupNasTransferSummary,
                        backupNasTransferHasProblemItems = summary?.hasProblem ?: state.backupNasTransferHasProblemItems
                    )
                }
                "extension_config_console_backup_monitor" -> {
                    val response = withContext(Dispatchers.IO) {
                        runCatching { currentApi().runControlAction(ControlActionRequest("backup_config_console")) }.getOrNull()
                    }
                    val summary = buildBackupTileSummary(response)
                    state = state.copy(
                        backupConfigConsoleSummary = summary?.ratioText ?: state.backupConfigConsoleSummary,
                        backupConfigConsoleHasProblemItems = summary?.hasProblem ?: state.backupConfigConsoleHasProblemItems
                    )
                }
                "extension_supplier_stock_files" -> {
                    val response = withContext(Dispatchers.IO) {
                        runCatching { currentApi().runControlAction(ControlActionRequest("supplier_stock_reports")) }.getOrNull()
                    }
                    val summary = buildSupplierStockTileSummary(response)
                    state = state.copy(
                        supplierStockSummary = summary?.ratioText ?: state.supplierStockSummary,
                        supplierStockHasProblemItems = summary?.hasProblem ?: state.supplierStockHasProblemItems
                    )
                }
            }
            state = state.copy(
                loadedTileIds = state.loadedTileIds + tileId,
                loadingTileIds = state.loadingTileIds - tileId
            )
        }
    }

    private var settingsAutoLoaded = false

    // Настройки (интервалы/бот/время/доступы) при лёгком старте не грузятся —
    // подтягиваем их один раз лениво, когда пользователь открывает «Настройки».
    fun ensureSettingsLoaded() {
        if (settingsAutoLoaded) return
        settingsAutoLoaded = true
        refreshSettingsFromServer(showErrors = false)
    }

    fun checkMobileVersion() {
        val token = normalizeToken(state.token.ifBlank { preferences.apiToken })
        if (token.isBlank()) return

        viewModelScope.launch {
            runCatching {
                // Канал обновления — тот, что выбран в приложении: иначе бета-
                // пользователю показывалась бы версия стабильного канала.
                currentApi().getMobileVersionInfo(
                    projectVersion,
                    preferences.updateBranch.ifBlank { null }
                )
            }.onSuccess { response ->
                val minVersion = response.minSupportedVersion.orEmpty()
                val latestVersion = response.latestVersion.orEmpty()
                val installedVersion = response.currentVersion?.takeIf { it.isNotBlank() } ?: projectVersion
                val updateUrl = resolveUpdateUrl(response.apkDownloadUrl.orEmpty())
                val updateRequiredByApi = response.updateRequired == true
                val updateRequiredBySemver = isVersionOlder(projectVersion, minVersion)
                val needUpdate = updateRequiredByApi || updateRequiredBySemver

                state = state.copy(
                    installedVersion = installedVersion,
                    minSupportedVersion = minVersion,
                    latestVersion = latestVersion,
                    apkDownloadUrl = updateUrl,
                    isUpdateRequired = needUpdate,
                    serverVersion = response.serverVersion?.trim().orEmpty(),
                    serverCapabilities = response.capabilities.orEmpty().toSet(),
                    updateMessage = if (needUpdate) {
                        "Требуется обновление приложения до версии ${latestVersion.ifBlank { minVersion }}"
                    } else {
                        ""
                    }
                )
            }
        }
    }

    // Подтягивает список веток обновления (develop/main/...), из которых можно
    // получать APK. Вызывается лениво при открытии раздела «Обновление».
    fun loadUpdateBranches() {
        val token = normalizeToken(state.token.ifBlank { preferences.apiToken })
        if (token.isBlank()) return

        viewModelScope.launch {
            runCatching {
                currentApi().getMobileBranches()
            }.onSuccess { response ->
                val options = response.branches.orEmpty().mapNotNull { branch ->
                    val name = branch.name?.trim().orEmpty()
                    if (name.isBlank()) return@mapNotNull null
                    UpdateBranchOption(
                        name = name,
                        title = branch.title?.trim().takeIf { !it.isNullOrBlank() } ?: name,
                        latestVersion = branch.latestVersion?.trim().orEmpty(),
                        apkDownloadUrl = branch.apkDownloadUrl?.trim().orEmpty()
                    )
                }
                if (options.isEmpty()) return@onSuccess
                val serverDefault = response.defaultBranch?.trim().orEmpty()
                val savedBranch = state.updateBranch.ifBlank { preferences.updateBranch }
                val selected = when {
                    options.any { it.name == savedBranch } -> savedBranch
                    options.any { it.name == serverDefault } -> serverDefault
                    else -> options.first().name
                }
                if (preferences.updateBranch != selected) preferences.updateBranch = selected
                state = state.copy(
                    availableUpdateBranches = options,
                    updateBranch = selected
                )
            }
        }
    }

    fun setUpdateBranch(branch: String) {
        val normalized = branch.trim()
        if (normalized.isBlank() || normalized == state.updateBranch) return
        preferences.updateBranch = normalized
        // Смена ветки сбрасывает результат предыдущей проверки — он мог быть для
        // другой ветки и вводить в заблуждение.
        state = state.copy(
            updateBranch = normalized,
            updateAvailable = false,
            updateCheckMessage = "",
            apkDownloadUrl = ""
        )
    }

    // Явная проверка обновлений по выбранной ветке (кнопка «Проверить
    // обновления»). В отличие от checkMobileVersion (который только определяет
    // обязательность апдейта), здесь сравниваем установленную версию с
    // актуальной версией ветки и готовим прямую ссылку на APK.
    fun checkForUpdates() {
        val token = normalizeToken(state.token.ifBlank { preferences.apiToken })
        if (token.isBlank()) {
            state = state.copy(updateCheckMessage = "Сначала сохрани Base URL и токен в Настройках")
            return
        }

        val branch = state.updateBranch.ifBlank { preferences.updateBranch }
        viewModelScope.launch {
            state = state.copy(isCheckingForUpdate = true, updateCheckMessage = "")
            runCatching {
                currentApi().getMobileVersionInfo(projectVersion, branch.ifBlank { null })
            }.onSuccess { response ->
                val latestVersion = response.latestVersion?.trim().orEmpty()
                val updateUrl = resolveUpdateUrl(response.apkDownloadUrl.orEmpty())
                val newer = isVersionOlder(projectVersion, latestVersion)
                val branchLabel = state.availableUpdateBranches
                    .firstOrNull { it.name == branch }?.title ?: branch
                val message = when {
                    latestVersion.isBlank() -> "Не удалось определить актуальную версию"
                    newer -> "Доступно обновление до $latestVersion" +
                        (if (branchLabel.isNotBlank()) " (ветка $branchLabel)" else "")
                    else -> "Установлена актуальная версия ($projectVersion)"
                }
                state = state.copy(
                    isCheckingForUpdate = false,
                    latestVersion = latestVersion.ifBlank { state.latestVersion },
                    apkDownloadUrl = updateUrl,
                    updateAvailable = newer,
                    updateCheckMessage = message
                )
            }.onFailure { error ->
                val userMessage = when ((error as? HttpException)?.code()) {
                    401 -> "HTTP 401: нет доступа. Проверь Base URL и токен в Настройках"
                    403 -> "HTTP 403: нет прав на проверку обновлений"
                    else -> formatNetworkError(error)
                }
                state = state.copy(
                    isCheckingForUpdate = false,
                    updateCheckMessage = userMessage
                )
            }
        }
    }

    private fun resolveControlActionMessage(response: ControlActionResult): String {
        val payloads = listOf(response.message, response.text, response.result)
            .mapNotNull { value -> value?.trim()?.takeIf { it.isNotBlank() } }
            .distinct()
        if (payloads.isEmpty()) return ""

        val semanticPayload = payloads.firstOrNull { value ->
            value.contains("\n") ||
                backupSuccessRatioRegex.containsMatchIn(value) ||
                value.contains("без проблем", ignoreCase = true) ||
                value.contains("проблем", ignoreCase = true) ||
                value.contains("в мониторинге", ignoreCase = true) ||
                value.contains("баз", ignoreCase = true)
        }

        return semanticPayload ?: payloads.maxByOrNull { it.length }.orEmpty()
    }

    private fun resolveControlActionMenuOptions(response: ControlActionResult): List<MenuOption> {
        return response.menuOptions
            ?.takeIf { it.isNotEmpty() }
            ?: response.menuOptionsCamel
            ?: emptyList()
    }

    private fun resolveControlActionMenuOptions(response: ExtensionsActionResponse): List<MenuOption> {
        return response.menuOptions ?: emptyList()
    }

    private fun resolveMenuOptionAction(option: MenuOption): String {
        return option.action?.trim().orEmpty()
            .ifBlank { option.callbackData?.trim().orEmpty() }
            .ifBlank { option.callbackDataCamel?.trim().orEmpty() }
    }

    private fun findZfsLatestStatusesAction(response: ControlActionResult): String? {
        return resolveControlActionMenuOptions(response)
            .firstOrNull { option ->
                val normalizedLabel = normalizeRussianText(option.label?.trim().orEmpty())
                normalizedLabel.contains("zfs") &&
                    normalizedLabel.contains("статус") &&
                    normalizedLabel.contains("послед")
            }
            ?.let { option -> resolveMenuOptionAction(option) }
            ?.takeIf { action -> action.isNotBlank() }
    }

    private suspend fun fetchZfsLatestStatusesResponse(rootResponse: ControlActionResult): Pair<ControlActionResult, ControlActionResult?> {
        fun isZfsStatusAction(action: String): Boolean {
            if (action.isBlank()) return false
            if (action == "zfs_menu" || action == "zfs") return true

            if (action.startsWith("settings_zfs")) return false
            if (action.startsWith("zfsp_")) return false
            if (action == "zfs_pool_free_space_menu") return false

            return action.startsWith("zfs")
        }

        val prioritizedActions = buildList {
            findZfsLatestStatusesAction(rootResponse)?.let { add(it) }
            addAll(
                resolveControlActionMenuOptions(rootResponse)
                    .map { option -> resolveMenuOptionAction(option) }
                    .filter { action -> action.isNotBlank() }
                    .filter { action -> isZfsStatusAction(action) }
            )
            add("zfs_menu")
        }.distinct()

        val latestResponse = prioritizedActions.firstNotNullOfOrNull { action ->
            runCatching {
                currentApi().runControlAction(ControlActionRequest(action))
            }.getOrNull()
        }
        return Pair(rootResponse, latestResponse)
    }

    private suspend fun fetchZfsHostSettingsMenuOptions(): List<MenuOption> {
        val response = currentApi().runExtensionsAction(ExtensionsActionRequest("settings_zfs_list"))
        return extractZfsHostMenuOptions(resolveControlActionMenuOptions(response))
    }

    private fun resolveUpdateUrl(rawUrl: String): String {
        val candidate = rawUrl.trim()
        if (candidate.isBlank()) return fallbackUpdateUrl

        return runCatching {
            val uri = URI(candidate)
            val scheme = uri.scheme?.lowercase().orEmpty()
            val host = uri.host?.lowercase().orEmpty()
            val path = uri.path.orEmpty()
            val hasValidScheme = scheme == "http" || scheme == "https"
            val pointsToLegacyMissingAsset = host.contains("github.com") &&
                path.endsWith("/releases/latest/download/monitoring-android.apk")
            val pointsToGithubPage = host.contains("github.com") &&
                (path.contains("/tree/") || path.contains("/blob/") || path.contains("/issues/"))

            if (!hasValidScheme || pointsToGithubPage || pointsToLegacyMissingAsset) fallbackUpdateUrl else candidate
        }.getOrElse { fallbackUpdateUrl }
    }

    private fun isVersionOlder(current: String, required: String): Boolean {
        fun parse(value: String): List<Int>? {
            val parts = value.trim().split('.')
            if (parts.size != 3) return null
            return parts.map { it.toIntOrNull() ?: return null }
        }

        val c = parse(current) ?: return false
        val r = parse(required) ?: return false
        return c[0] < r[0] || (c[0] == r[0] && (c[1] < r[1] || (c[1] == r[1] && c[2] < r[2])))
    }

    fun saveToken(token: String) {
        state = state.copy(routeHistory = null, routeHistoryCursor = null, channelReport = null, tunnelActions = emptyMap())
        val normalizedToken = normalizeToken(token)
        if (normalizedToken.isBlank()) {
            preferences.apiToken = ""
            preferences.bootstrapToken = ""
            state = state.copy(token = "", message = "Токен очищен")
            return
        }

        // Сохраняем исходный (bootstrap) токен ДО обмена: на нём держится
        // авто-восстановление session-токена при 401 reason=invalid/expired.
        preferences.bootstrapToken = normalizedToken

        viewModelScope.launch {
            state = state.copy(isLoading = true)

            val exchangedToken = runCatching {
                val subject = "android-${preferences.deviceId.take(8)}"
                apiForToken(normalizedToken).exchangeAuthToken(
                    AuthTokenExchangeRequest(
                        deviceId = preferences.deviceId,
                        subject = subject,
                        reissue = true
                    )
                ).accessToken
            }.getOrNull().orEmpty()

            val finalToken = normalizeToken(if (exchangedToken.isNotBlank()) exchangedToken else normalizedToken)
            preferences.apiToken = finalToken

            state = state.copy(
                isLoading = false,
                token = finalToken,
                message = if (exchangedToken.isNotBlank()) {
                    "Токен выдан сервером и сохранен"
                } else {
                    "Токен сохранён. Обмен на серверный токен не прошёл — будет повторён автоматически при синхронизации"
                }
            )

            if (finalToken.isNotBlank()) {
                refreshSettingsFromServer(showErrors = false)
                checkMobileVersion()
            }
            rescheduleBackgroundWorkers()
        }
    }

    fun saveBaseUrl() {
        val normalized = normalizeBaseUrlInput(state.baseUrlInput)
        preferences.apiBaseUrl = normalized
        state = state.copy(baseUrlInput = normalized, message = "URL API сохранён")

        if (state.token.isNotBlank()) {
            refreshSettingsFromServer(showErrors = false)
        }
        rescheduleBackgroundWorkers()
    }

    fun saveWebInterfaceUrl() {
        val normalized = state.webInterfaceUrlInput.trim()
        preferences.webInterfaceUrl = normalized
        state = state.copy(
            webInterfaceUrlInput = normalized,
            message = "Адрес веб-интерфейса сохранён"
        )
    }

    fun setTokenInput(value: String) { state = state.copy(token = value) }
    fun setBaseUrlInput(value: String) { state = state.copy(baseUrlInput = value) }
    fun setWebInterfaceUrlInput(value: String) { state = state.copy(webInterfaceUrlInput = value) }
    fun setWebAuthLoginInput(value: String) { state = state.copy(webAuthLoginInput = value) }
    fun setWebAuthPasswordInput(value: String) { state = state.copy(webAuthPasswordInput = value) }
    fun toggleWebAuthPasswordVisibility() {
        state = state.copy(isWebAuthPasswordVisible = !state.isWebAuthPasswordVisible)
    }
    fun setCheckIntervalInput(value: String) { state = state.copy(checkIntervalInput = value) }
    fun setTimeoutInput(value: String) { state = state.copy(timeoutInput = value) }
    fun setMaxDowntimeInput(value: String) { state = state.copy(maxDowntimeInput = value) }
    fun setWindows2025TimeoutInput(value: String) { state = state.copy(windows2025TimeoutInput = value) }
    fun setDomainServersTimeoutInput(value: String) { state = state.copy(domainServersTimeoutInput = value) }
    fun setAdminServersTimeoutInput(value: String) { state = state.copy(adminServersTimeoutInput = value) }
    fun setStandardWindowsTimeoutInput(value: String) { state = state.copy(standardWindowsTimeoutInput = value) }
    fun setLinuxTimeoutInput(value: String) { state = state.copy(linuxTimeoutInput = value) }
    fun setPingTimeoutInput(value: String) { state = state.copy(pingTimeoutInput = value) }
    fun setTelegramTokenInput(value: String) { state = state.copy(telegramTokenInput = value) }
    fun setTelegramChatIdInput(value: String) { state = state.copy(telegramChatIdInput = value) }
    fun setNewTelegramChatIdInput(value: String) { state = state.copy(newTelegramChatIdInput = value) }
    fun setMatrixHomeserverInput(value: String) { state = state.copy(matrixHomeserverInput = value) }
    fun setMatrixAccessTokenInput(value: String) { state = state.copy(matrixAccessTokenInput = value) }
    fun setMatrixRoomIdInput(value: String) { state = state.copy(matrixRoomIdInput = value) }
    fun toggleMatrixAccessTokenVisibility() { state = state.copy(isMatrixAccessTokenVisible = !state.isMatrixAccessTokenVisible) }
    fun setQuietStartInput(value: String) { state = state.copy(quietStartInput = value) }
    fun setQuietEndInput(value: String) { state = state.copy(quietEndInput = value) }
    fun setMetricsTimeInput(value: String) { state = state.copy(metricsTimeInput = value) }
    fun setAuthModeInput(value: String) { state = state.copy(authModeInput = value) }
    fun setSshUsernameInput(value: String) { state = state.copy(sshUsernameInput = value) }
    fun setSshKeyPathInput(value: String) { state = state.copy(sshKeyPathInput = value) }
    fun setSshPortInput(value: String) { state = state.copy(sshPortInput = value) }
    fun setWindowsUsernameInput(value: String) { state = state.copy(windowsUsernameInput = value) }
    fun setSshPasswordInput(value: String) { state = state.copy(sshPasswordInput = value) }
    fun setWindowsPasswordInput(value: String) { state = state.copy(windowsPasswordInput = value) }
    fun setWindowsCredUsernameInput(value: String) { state = state.copy(windowsCredUsernameInput = value) }
    fun setWindowsCredPasswordInput(value: String) { state = state.copy(windowsCredPasswordInput = value) }
    fun setWindowsCredServerTypeInput(value: String) { state = state.copy(windowsCredServerTypeInput = value) }
    fun setWindowsCredPriorityInput(value: String) { state = state.copy(windowsCredPriorityInput = value) }
    fun setCreateWindowsTypeInput(value: String) { state = state.copy(createWindowsTypeInput = value) }
    fun setRenameOldTypeInput(value: String) { state = state.copy(renameOldTypeInput = value) }
    fun setRenameNewTypeInput(value: String) { state = state.copy(renameNewTypeInput = value) }
    fun setMergeSourceTypeInput(value: String) { state = state.copy(mergeSourceTypeInput = value) }
    fun setMergeTargetTypeInput(value: String) { state = state.copy(mergeTargetTypeInput = value) }
    fun setDeleteTypeInput(value: String) { state = state.copy(deleteTypeInput = value) }
    fun setDeleteTargetTypeInput(value: String) { state = state.copy(deleteTargetTypeInput = value) }
    fun setServerIpInput(value: String) { state = state.copy(serverIpInput = value) }
    fun setServerNameInput(value: String) { state = state.copy(serverNameInput = value) }
    fun setServerTypeInput(value: String) { state = state.copy(serverTypeInput = value) }
    fun setServerTimeoutInput(value: String) { state = state.copy(serverTimeoutInput = value) }
    suspend fun objectSettings(action: String) = currentApi().objectSettings(ControlActionRequest(action))

    fun setThemeMode(value: String) {
        val normalized = value.lowercase()
        if (normalized !in setOf("dark", "light", "system") || normalized == state.themeMode) return
        preferences.themeMode = normalized
        state = state.copy(themeMode = normalized)
    }
    fun setMorningReportNotificationsEnabled(value: Boolean) {
        preferences.morningReportNotificationsEnabled = value
        state = state.copy(morningReportNotificationsEnabled = value)
        rescheduleBackgroundWorkers()
    }

    fun markMorningReportRead() {
        if (state.morningReportText.isBlank()) return
        preferences.morningReportUnread = false
        state = state.copy(morningReportUnread = false)
    }

    fun clearMorningReport() {
        preferences.morningReportText = ""
        preferences.morningReportSectionsJson = ""
        preferences.morningReportReceivedAt = ""
        preferences.morningReportUnread = false
        state = state.copy(
            morningReportText = "",
            morningReportPayload = null,
            morningReportReceivedAt = "",
            morningReportUnread = false
        )
    }

    fun toggleApiTokenVisibility() { state = state.copy(isApiTokenVisible = !state.isApiTokenVisible) }
    fun toggleTelegramTokenVisibility() { state = state.copy(isTelegramTokenVisible = !state.isTelegramTokenVisible) }
    fun toggleSshPasswordVisibility() { state = state.copy(isSshPasswordVisible = !state.isSshPasswordVisible) }
    fun toggleWindowsPasswordVisibility() { state = state.copy(isWindowsPasswordVisible = !state.isWindowsPasswordVisible) }

    private fun formatNetworkError(error: Throwable): String = when (error) {
        is SocketTimeoutException -> "Таймаут запроса. Проверь интернет на устройстве и доступность сервера"
        is UnknownHostException -> "DNS не резолвит хост. Проверь Base URL и сеть"
        is ConnectException -> "Нет соединения с API. Проверь Base URL, порт и фаервол"
        is SSLException -> {
            val details = error.message?.lowercase().orEmpty()
            when {
                "expired" in details || "not yet valid" in details || "validity" in details ->
                    "Ошибка TLS: сертификат просрочен/ещё не действителен. Проверь дату/время устройства и срок сертификата сервера"
                "hostname" in details || "host" in details ->
                    "Ошибка TLS: имя хоста не совпадает с сертификатом. Проверь Base URL и SAN/CN сертификата"
                else -> "Ошибка TLS/сертификата. Проверь сертификат и дату/время устройства"
            }
        }
        is HttpException -> when (error.code()) {
            401 -> "HTTP 401: токен недействителен или нет доступа"
            403 -> "HTTP 403: у токена нет прав"
            // Чаще всего — функция новее, чем сервер (бета-клиент на стабильном
            // сервере). См. api/ServerCapabilities.kt.
            404 -> "Функция недоступна на этом сервере" +
                (state.serverVersion.takeIf { it.isNotBlank() }?.let { " (версия сервера $it)" } ?: "") +
                ". Обновите сервер ComDone"
            else -> "HTTP ${error.code()}: ${error.message()}"
        }
        else -> error.message ?: "Ошибка сети"
    }

    private fun mapItemsToServers(items: List<AvailabilityItem>): List<ServerAvailability> {
        val managedByIp = state.managedServers.associateBy { it.ip.trim().lowercase() }
        val managedByName = state.managedServers.associateBy { it.name.trim().lowercase() }

        return items.mapIndexed { index, item ->
            val normalizedId = item.serverId?.trim().orEmpty()
            val normalizedIp = item.ip?.trim().orEmpty()
            val normalizedServerName = item.serverName?.trim().orEmpty()
            val normalizedName = item.name?.trim().orEmpty()

            val resolvedManaged = listOf(normalizedIp, normalizedId, normalizedServerName, normalizedName)
                .firstNotNullOfOrNull { token ->
                    val lookup = token.lowercase()
                    managedByIp[lookup] ?: managedByName[lookup]
                }

            val fallbackId = listOf(normalizedId, normalizedIp, normalizedServerName, normalizedName)
                .firstOrNull { it.isNotBlank() }
                ?: "server-${index + 1}"
            val fallbackName = listOf(
                resolvedManaged?.name.orEmpty(),
                normalizedServerName,
                normalizedName,
                normalizedId,
                normalizedIp
            ).firstOrNull { it.isNotBlank() } ?: fallbackId

            ServerAvailability(
                id = fallbackId,
                name = fallbackName,
                status = item.status ?: "UNKNOWN",
                lastCheckedAt = item.checkedAt
            )
        }
    }

    private fun isDownStatus(statusRaw: String): Boolean {
        val normalized = statusRaw.trim().lowercase()
        return normalized in setOf("down", "unreachable", "offline", "error", "critical")
    }

    private fun buildSummaryText(servers: List<ServerAvailability>): String {
        val up = servers.count { it.status.equals("UP", ignoreCase = true) }
        val down = servers.count { isDownStatus(it.status) }
        val unknown = (servers.size - up - down).coerceAtLeast(0)
        return "UP: $up, DOWN: $down, UNKNOWN: $unknown"
    }

    private fun saveMorningReport(reportText: String, payload: MorningReportPayload? = null) {
        val normalized = reportText.trim()
        if (normalized.isBlank()) return
        val receivedAt = LocalDateTime.now().format(DateTimeFormatter.ISO_LOCAL_DATE_TIME)
        val sectionsJson = payload?.let { ApiFactory.morningReportToJson(it) } ?: ""
        preferences.morningReportText = normalized
        preferences.morningReportSectionsJson = sectionsJson
        preferences.morningReportReceivedAt = receivedAt
        preferences.morningReportUnread = true
        state = state.copy(
            morningReportText = normalized,
            morningReportPayload = payload,
            morningReportReceivedAt = receivedAt,
            morningReportUnread = true
        )
    }

    private fun filterServersByQuery(servers: List<ServerAvailability>, query: String): List<ServerAvailability> {
        val normalizedQuery = query.trim().lowercase()
        if (normalizedQuery.isBlank()) return servers
        return servers.filter { server ->
            server.id.lowercase().contains(normalizedQuery) || server.name.lowercase().contains(normalizedQuery)
        }
    }

    private fun hasAnyValue(vararg values: String): Boolean = values.any { it.isNotBlank() }

    private fun parseOptionalInt(value: String, fieldName: String): Int? {
        if (value.isBlank()) return null
        return value.toIntOrNull() ?: throw IllegalArgumentException("Поле $fieldName должно быть числом")
    }

    // Совместимость со старыми ссылками после частичных merge/cherry-pick.
    private fun hasUnsavedConnectionSettings(): Boolean = false

    private fun startSyncProgressSession(): Int {
        syncProgressSessionId += 1
        syncProgressCompletedParts = 0
        state = state.copy(isSyncInProgress = true, syncProgress = 0f)
        return syncProgressSessionId
    }

    private fun completeSyncProgressPart(sessionId: Int?) {
        if (sessionId == null || sessionId != syncProgressSessionId) return
        syncProgressCompletedParts = (syncProgressCompletedParts + 1).coerceAtMost(syncProgressPartsTotal)
        val progress = syncProgressCompletedParts.toFloat() / syncProgressPartsTotal.toFloat()
        state = state.copy(
            syncProgress = progress,
            isSyncInProgress = syncProgressCompletedParts < syncProgressPartsTotal
        )
    }

    fun refreshSettingsFromServer(showErrors: Boolean = false, syncSessionId: Int? = null) {
        val effectiveToken = normalizeToken(state.token.ifBlank { preferences.apiToken })
        if (effectiveToken.isBlank()) {
            Log.w(TAG_SYNC, "refreshSettingsFromServer skipped: effective token is blank, sessionId=$syncSessionId")
            completeSyncProgressPart(syncSessionId)
            return
        }

        viewModelScope.launch {
            Log.i(TAG_SYNC, "refreshSettingsFromServer started: showErrors=$showErrors, sessionId=$syncSessionId")
            Log.i(TAG_SYNC, "sync step settings started, sessionId=$syncSessionId")
            state = state.copy(isLoading = true)
            // Логин/пароль веб-интерфейса грузим отдельной задачей, чтобы не
            // трогать индексированный список результатов основного запроса.
            loadWebAuthSettings()
            // Личные настройки доставки грузим отдельной задачей по той же
            // причине, что и web-auth: индексированный список результатов
            // основного запроса трогать нельзя.
            loadMeSettings()

            val result = withContext(Dispatchers.IO) {
                suspend fun <T> fetchOrLog(name: String, block: suspend () -> T): T? = try {
                    block()
                } catch (error: Exception) {
                    Log.e(TAG_SYNC, "refreshSettingsFromServer failed: $name, sessionId=$syncSessionId, error=${error.message}", error)
                    null
                }

                val monitoring = fetchOrLog("getMonitoringSettings") { currentApi().getMonitoringSettings() }
                val bot = fetchOrLog("getBotSettings") { currentApi().getBotSettings() }
                val matrixBot = fetchOrLog("getMatrixBotSettings") { currentApi().getMatrixBotSettings() }
                val time = fetchOrLog("getTimeSettings") { currentApi().getTimeSettings() }
                val auth = fetchOrLog("getAuthSettings") { currentApi().getAuthSettings() }
                val control = fetchOrLog("getControlStatus") { currentApi().getControlStatus() }
                val winTypes = fetchOrLog("getWindowsTypes") { currentApi().getWindowsTypes() }
                val winCreds = fetchOrLog("getWindowsCredentials") { currentApi().getWindowsCredentials() }
                val servers = fetchOrLog("getServersSettings") { currentApi().getServersSettings() }
                val extensions = fetchOrLog("getExtensionsSettings") { currentApi().getExtensionsSettings() }
                val reportSettings = fetchOrLog("getReportSettings") { currentApi().getReportSettings() }
                val proxmoxBackupSummary = fetchOrLog("runControlAction(backup_proxmox)") { currentApi().runControlAction(ControlActionRequest("backup_proxmox")) }
                val dbBackupSummary = fetchOrLog("runControlAction(backup_databases)") { currentApi().runControlAction(ControlActionRequest("backup_databases")) }
                val stockLoadSummary = fetchOrLog("runControlAction(backup_stock_loads)") { currentApi().runControlAction(ControlActionRequest("backup_stock_loads")) }
                val supplierStockSummary = fetchOrLog("runControlAction(supplier_stock_reports)") { currentApi().runControlAction(ControlActionRequest("supplier_stock_reports")) }
                val mailBackupSummary = fetchOrLog("runControlAction(backup_mail)") { currentApi().runControlAction(ControlActionRequest("backup_mail")) }
                val zfsSummaryBundle = fetchOrLog("zfs_menu + fetchZfsLatestStatusesResponse") {
                    val zfsRoot = currentApi().runControlAction(ControlActionRequest("zfs_menu"))
                    fetchZfsLatestStatusesResponse(zfsRoot)
                }
                val zfsPoolFreeSpaceSummary = fetchOrLog("runControlAction(zfs_pool_free_space_menu)") { currentApi().runControlAction(ControlActionRequest("zfs_pool_free_space_menu")) }
                val snapshotTransferSummary = fetchOrLog("runControlAction(snapshot_transfer_menu)") { currentApi().runControlAction(ControlActionRequest("snapshot_transfer_menu")) }
                val nasTransferSummary = fetchOrLog("runControlAction(backup_nas_transfer)") { currentApi().runControlAction(ControlActionRequest("backup_nas_transfer")) }
                val tlsCertSummary = fetchOrLog("runControlAction(tls_cert_monitor_status)") { currentApi().runControlAction(ControlActionRequest("tls_cert_monitor_status")) }
                val configConsoleSummary = fetchOrLog("runControlAction(backup_config_console)") { currentApi().runControlAction(ControlActionRequest("backup_config_console")) }
                val idsCertSummary = fetchOrLog("runControlAction(ids_cert_monitor_status)") { currentApi().runControlAction(ControlActionRequest("ids_cert_monitor_status")) }
                listOf(
                    monitoring,
                    bot,
                    time,
                    auth,
                    control,
                    winTypes,
                    winCreds,
                    servers,
                    extensions,
                    proxmoxBackupSummary,
                    dbBackupSummary,
                    stockLoadSummary,
                    supplierStockSummary,
                    mailBackupSummary,
                    zfsSummaryBundle,
                    zfsPoolFreeSpaceSummary,
                    matrixBot,
                    snapshotTransferSummary,
                    nasTransferSummary,
                    tlsCertSummary,
                    configConsoleSummary,
                    reportSettings,
                    idsCertSummary
                )
            }

            val monitoring = result[0] as? ru.monitoring.mobile.api.SettingsMonitoringResponse
            val bot = result[1] as? ru.monitoring.mobile.api.SettingsBotResponse
            val time = result[2] as? ru.monitoring.mobile.api.SettingsTimeResponse
            val auth = result[3] as? ru.monitoring.mobile.api.SettingsAuthResponse
            val control = result[4] as? ru.monitoring.mobile.api.ControlStatusResponse
            val winTypes = result[5] as? ru.monitoring.mobile.api.WindowsTypesResponse
            val winCreds = result[6] as? ru.monitoring.mobile.api.WindowsCredentialsResponse
            val servers = result[7] as? ru.monitoring.mobile.api.ServersSettingsResponse
            val extensions = result[8] as? ru.monitoring.mobile.api.ExtensionsSettingsResponse
            val proxmoxBackupSummary = buildProxmoxBackupTileSummary(result[9] as? ControlActionResult)
            val dbBackupSummary = buildDatabaseBackupTileSummary(result[10] as? ControlActionResult)
            val stockLoadSummary = buildBackupTileSummary(result[11] as? ControlActionResult)
            val supplierStockSummary = buildSupplierStockTileSummary(result[12] as? ControlActionResult)
            val mailBackupResponse = result[13] as? ControlActionResult
            val mailBackupSummary = buildBackupTileSummary(mailBackupResponse)
            val mailBackupVolume = parseMailBackupHistory(mailBackupResponse?.message.orEmpty())
                ?.items
                ?.firstOrNull()
                ?.size
                ?: extractMailBackupVolume(mailBackupResponse?.message.orEmpty())
            val zfsSummaryBundle = result[14] as? Pair<*, *>
            val zfsSummaryRootResponse = zfsSummaryBundle?.first as? ControlActionResult
            val zfsSummaryLatestResponse = zfsSummaryBundle?.second as? ControlActionResult
            val zfsSummary = buildBackupTileSummary(zfsSummaryLatestResponse)
                ?: buildBackupTileSummary(zfsSummaryRootResponse)
            val zfsPoolFreeSpaceSummary = buildBackupTileSummary(result[15] as? ControlActionResult)
            val matrixBot = result[16] as? ru.monitoring.mobile.api.SettingsMatrixBotResponse
            val snapshotTransferSummary = buildSnapshotTransferTileSummary(result[17] as? ControlActionResult)
            val nasTransferSummary = buildBackupTileSummary(result[18] as? ControlActionResult)
            val tlsCertSummary = buildTlsCertTileSummary(result[19] as? ControlActionResult)
            val configConsoleSummary = buildBackupTileSummary(result[20] as? ControlActionResult)
            val reportSettings = result[21] as? SettingsReportResponse
            val idsCertSummary = buildIdsCertTileSummary(result[22] as? ControlActionResult)
            // Данные состава отчёта отдельной локальной переменной: null
            // означает «запрос не прошёл», а settings.user == null —
            // «состав снова общесистемный». Эти случаи надо различать.
            val reportSettingsData = reportSettings?.settings

            val monitoringData = monitoring?.settings
            val botData = bot?.settings
            val timeData = time?.settings
            val authData = auth?.settings
            val botChatIds = when {
                botData?.telegramChatIds != null -> botData.telegramChatIds
                !botData?.telegramChatId.isNullOrBlank() -> listOf(botData?.telegramChatId.orEmpty())
                else -> state.telegramChatIds
            }

            val hasAny = monitoring != null || bot != null || matrixBot != null || time != null || auth != null || control != null || winTypes != null || winCreds != null || servers != null || extensions != null
            if (!hasAny) {
                Log.w(TAG_SYNC, "refreshSettingsFromServer: all critical settings responses are null, sessionId=$syncSessionId")
                state = if (showErrors) {
                    state.copy(isLoading = false, message = "Не удалось подтянуть настройки")
                } else {
                    state.copy(isLoading = false)
                }
                completeSyncProgressPart(syncSessionId)
                return@launch
            }

            val certificateStatus = runBffCertificateCheck(reportToServer = false)

            state = state.copy(
                isLoading = false,
                checkIntervalInput = (monitoringData?.checkIntervalSec ?: monitoring?.checkIntervalSec)?.toString() ?: state.checkIntervalInput,
                timeoutInput = (monitoringData?.timeoutSec ?: monitoring?.timeoutSec)?.toString() ?: state.timeoutInput,
                maxDowntimeInput = (monitoringData?.maxDowntimeSec ?: monitoring?.maxDowntimeSec)?.toString() ?: state.maxDowntimeInput,
                windows2025TimeoutInput = (monitoringData?.windows2025TimeoutSec ?: monitoring?.windows2025TimeoutSec)?.toString() ?: state.windows2025TimeoutInput,
                domainServersTimeoutInput = (monitoringData?.domainServersTimeoutSec ?: monitoring?.domainServersTimeoutSec)?.toString() ?: state.domainServersTimeoutInput,
                adminServersTimeoutInput = (monitoringData?.adminServersTimeoutSec ?: monitoring?.adminServersTimeoutSec)?.toString() ?: state.adminServersTimeoutInput,
                standardWindowsTimeoutInput = (monitoringData?.standardWindowsTimeoutSec ?: monitoring?.standardWindowsTimeoutSec)?.toString() ?: state.standardWindowsTimeoutInput,
                linuxTimeoutInput = (monitoringData?.linuxTimeoutSec ?: monitoring?.linuxTimeoutSec)?.toString() ?: state.linuxTimeoutInput,
                pingTimeoutInput = (monitoringData?.pingTimeoutSec ?: monitoring?.pingTimeoutSec)?.toString() ?: state.pingTimeoutInput,
                telegramTokenInput = botData?.maskedToken ?: botData?.telegramBotToken ?: state.telegramTokenInput,
                telegramChatIdInput = botData?.telegramChatId ?: state.telegramChatIdInput,
                telegramChatIds = botChatIds,
                matrixHomeserverInput = matrixBot?.settings?.matrixHomeserver ?: state.matrixHomeserverInput,
                matrixAccessTokenInput = matrixBot?.settings?.maskedAccessToken ?: state.matrixAccessTokenInput,
                matrixRoomIdInput = matrixBot?.settings?.matrixRoomId ?: state.matrixRoomIdInput,
                quietStartInput = timeData?.quietStart ?: time?.quietStart ?: state.quietStartInput,
                quietEndInput = timeData?.quietEnd ?: time?.quietEnd ?: state.quietEndInput,
                metricsTimeInput = timeData?.metricsCollectionTime ?: time?.metricsCollectionTime ?: state.metricsTimeInput,
                authModeInput = authData?.authMode ?: auth?.authMode ?: state.authModeInput,
                sshUsernameInput = authData?.sshUsername ?: auth?.sshUsername ?: state.sshUsernameInput,
                sshKeyPathInput = authData?.sshKeyPath ?: auth?.sshKeyPath ?: state.sshKeyPathInput,
                sshPortInput = (authData?.sshPort ?: auth?.sshPort)?.toString() ?: state.sshPortInput,
                windowsUsernameInput = authData?.windowsUsername ?: auth?.windowsUsername ?: state.windowsUsernameInput,
                sshPasswordInput = authData?.maskedSshPassword ?: auth?.sshPassword ?: state.sshPasswordInput,
                windowsPasswordInput = authData?.maskedWindowsPassword ?: auth?.windowsPassword ?: state.windowsPasswordInput,
                windowsCredentials = when {
                    winCreds != null -> winCreds.items
                    authData != null -> authData.windowsCredentials
                    else -> state.windowsCredentials
                },
                windowsServerTypes = when {
                    winCreds != null -> winCreds.serverTypes
                    winTypes != null -> winTypes.types.map { it.name }
                    authData != null -> authData.windowsServerTypes
                    else -> state.windowsServerTypes
                },
                windowsTypes = winTypes?.types ?: state.windowsTypes,
                managedServers = servers?.items ?: state.managedServers,
                extensions = extensions?.items ?: state.extensions,
                reportExtensionOptions = reportSettingsData?.available ?: state.reportExtensionOptions,
                reportSettingsScope = reportSettingsData?.scope ?: state.reportSettingsScope,
                // Владельца берём как есть, включая null: если админ отвязал
                // устройство, состав снова общесистемный, и прежнее имя в
                // подписи было бы враньём. Прежнее значение сохраняем только
                // когда запрос не прошёл вовсе (settings == null).
                reportSettingsOwner = if (reportSettingsData != null) {
                    reportSettingsData.user
                } else {
                    state.reportSettingsOwner
                },
                backupProxmoxSummary = proxmoxBackupSummary?.ratioText ?: state.backupProxmoxSummary,
                backupDatabasesSummary = dbBackupSummary?.ratioText ?: state.backupDatabasesSummary,
                backupStockLoadsSummary = stockLoadSummary?.ratioText ?: state.backupStockLoadsSummary,
                supplierStockSummary = supplierStockSummary?.ratioText ?: state.supplierStockSummary,
                backupMailSummary = mailBackupSummary?.ratioText ?: state.backupMailSummary,
                mailBackupLastVolume = mailBackupVolume ?: state.mailBackupLastVolume,
                zfsSummary = zfsSummary?.ratioText ?: state.zfsSummary,
                zfsPoolFreeSpaceSummary = zfsPoolFreeSpaceSummary?.ratioText ?: state.zfsPoolFreeSpaceSummary,
                snapshotTransferSummary = snapshotTransferSummary?.ratioText ?: state.snapshotTransferSummary,
                backupNasTransferSummary = nasTransferSummary?.ratioText ?: state.backupNasTransferSummary,
                backupConfigConsoleSummary = configConsoleSummary?.ratioText ?: state.backupConfigConsoleSummary,
                tlsCertSummary = tlsCertSummary?.ratioText ?: state.tlsCertSummary,
                idsCertSummary = idsCertSummary?.ratioText ?: state.idsCertSummary,
                backupProxmoxHasProblemItems = proxmoxBackupSummary?.hasProblem ?: state.backupProxmoxHasProblemItems,
                backupDatabasesHasProblemItems = dbBackupSummary?.hasProblem ?: state.backupDatabasesHasProblemItems,
                backupStockLoadsHasProblemItems = stockLoadSummary?.hasProblem ?: state.backupStockLoadsHasProblemItems,
                supplierStockHasProblemItems = supplierStockSummary?.hasProblem ?: state.supplierStockHasProblemItems,
                backupMailHasProblemItems = mailBackupSummary?.hasProblem ?: state.backupMailHasProblemItems,
                zfsHasProblemItems = zfsSummary?.hasProblem ?: state.zfsHasProblemItems,
                zfsPoolFreeSpaceHasProblemItems = zfsPoolFreeSpaceSummary?.hasProblem ?: state.zfsPoolFreeSpaceHasProblemItems,
                snapshotTransferHasProblemItems = snapshotTransferSummary?.hasProblem ?: state.snapshotTransferHasProblemItems,
                backupNasTransferHasProblemItems = nasTransferSummary?.hasProblem ?: state.backupNasTransferHasProblemItems,
                backupConfigConsoleHasProblemItems = configConsoleSummary?.hasProblem ?: state.backupConfigConsoleHasProblemItems,
                tlsCertHasProblemItems = tlsCertSummary?.hasProblem ?: state.tlsCertHasProblemItems,
                idsCertHasProblemItems = idsCertSummary?.hasProblem ?: state.idsCertHasProblemItems,
                tunnelActions = control?.tunnelActions.orEmpty(),
                channelReport = control?.channelReport,
                monitoringStatusText = when {
                    control?.monitoringActive == true -> "🟢 Активен"
                    control?.monitoringActive == false -> "🔴 Приостановлен"
                    else -> state.monitoringStatusText
                },
                silentStatusText = when (control?.silentMode) {
                    "force_quiet" -> "🔇 Принудительно тихий"
                    "force_loud" -> "🔊 Принудительно громкий"
                    "auto" -> if (control.silentActive == true) "🔇 Авто (сейчас тихий)" else "🔊 Авто (сейчас громкий)"
                    else -> state.silentStatusText
                },
                bffCertificateStatusText = certificateStatus.statusText,
                bffCertificateWarningText = certificateStatus.warningText,
                allDataLoaded = true,
                loadingTileIds = emptySet()
            )
            rescheduleBackgroundWorkers()
            Log.i(TAG_SYNC, "refreshSettingsFromServer finished successfully, sessionId=$syncSessionId")
            Log.i(TAG_SYNC, "sync step settings finished, sessionId=$syncSessionId")
            completeSyncProgressPart(syncSessionId)
        }
    }

    private data class BffCertificateStatus(
        val statusText: String,
        val warningText: String
    )

    private data class CertHandshake(
        val protocol: String?,
        val cipherSuite: String?,
        val x509: java.security.cert.X509Certificate?
    )

    private fun describeErrorChain(error: Throwable): String {
        val parts = mutableListOf<String>()
        var current: Throwable? = error
        var guard = 0
        while (current != null && guard < 8) {
            parts.add("${current.javaClass.name}: ${current.message ?: "<no message>"}")
            val next = current.cause
            if (next === current) break
            current = next
            guard++
        }
        return parts.joinToString(" <- ")
    }

    private fun stacktraceHead(error: Throwable): String {
        val writer = StringWriter()
        error.printStackTrace(PrintWriter(writer))
        val full = writer.toString()
        return if (full.length <= 2000) full else full.take(2000) + "…"
    }

    private fun deviceLabel(): String =
        "${Build.MANUFACTURER} ${Build.MODEL} (Android ${Build.VERSION.RELEASE}, SDK ${Build.VERSION.SDK_INT})"

    private fun buildCertCheckResult(
        handshake: CertHandshake,
        baseUrl: String,
        host: String,
        port: Int,
        device: String
    ): Pair<BffCertificateStatus, TlsDiagnosticsRequest> {
        val x509 = handshake.x509
        if (x509 == null) {
            val status = BffCertificateStatus("⚪ TLS: сертификат не получен", "")
            return status to TlsDiagnosticsRequest(
                outcome = "no_certificate",
                baseUrl = baseUrl, host = host, port = port,
                protocol = handshake.protocol, cipherSuite = handshake.cipherSuite,
                statusText = status.statusText,
                appVersion = BuildConfig.VERSION_NAME, device = device
            )
        }

        val now = LocalDateTime.now()
        val fmt = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm")
        val notBefore = LocalDateTime.ofInstant(Date(x509.notBefore.time).toInstant(), ZoneId.systemDefault())
        val expiresAt = LocalDateTime.ofInstant(Date(x509.notAfter.time).toInstant(), ZoneId.systemDefault())
        val daysLeft = ChronoUnit.DAYS.between(now, expiresAt)
        val expiresText = expiresAt.format(fmt)
        val status = when {
            daysLeft < 0 -> BffCertificateStatus(
                statusText = "🔴 TLS: истёк ($expiresText)",
                warningText = "Сертификат BFF просрочен"
            )
            daysLeft <= certificateExpiryWarningDays -> BffCertificateStatus(
                statusText = "🟠 TLS: истекает через $daysLeft дн. ($expiresText)",
                warningText = "⚠️ BFF TLS скоро истечёт ($daysLeft дн.)"
            )
            else -> BffCertificateStatus(
                statusText = "🟢 TLS: OK, $daysLeft дн. до истечения",
                warningText = ""
            )
        }
        val sans = runCatching {
            x509.subjectAlternativeNames
                ?.mapNotNull { entry -> entry?.getOrNull(1)?.toString() }
                ?.joinToString(", ")
        }.getOrNull()
        return status to TlsDiagnosticsRequest(
            outcome = "success",
            baseUrl = baseUrl, host = host, port = port,
            protocol = handshake.protocol, cipherSuite = handshake.cipherSuite,
            statusText = status.statusText,
            certSubject = x509.subjectDN?.name,
            certIssuer = x509.issuerDN?.name,
            certNotBefore = notBefore.format(fmt),
            certNotAfter = expiresText,
            certSans = sans,
            appVersion = BuildConfig.VERSION_NAME, device = device
        )
    }

    private suspend fun runBffCertificateCheck(reportToServer: Boolean): BffCertificateStatus =
        withContext(Dispatchers.IO) {
            val baseUrl = normalizeBaseUrlInput(state.baseUrlInput.ifBlank { preferences.apiBaseUrl })
            val device = deviceLabel()
            val uri = runCatching { URI(baseUrl) }.getOrNull()
            val host = uri?.host
            val port = if ((uri?.port ?: -1) > 0) uri!!.port else 443

            val (status, diagnostics) = if (host.isNullOrBlank()) {
                val cfgStatus = BffCertificateStatus("⚪ TLS: хост не определён", "")
                cfgStatus to TlsDiagnosticsRequest(
                    outcome = "config_error",
                    baseUrl = baseUrl, host = host, port = port,
                    statusText = cfgStatus.statusText,
                    appVersion = BuildConfig.VERSION_NAME, device = device,
                    errorChain = "host is null/blank in Base URL"
                )
            } else {
                runCatching {
                    val sslContext = SSLContext.getInstance("TLS")
                    sslContext.init(null, null, null)
                    val socket = sslContext.socketFactory.createSocket() as SSLSocket
                    socket.soTimeout = 5000
                    socket.connect(InetSocketAddress(host, port), 5000)
                    // Без SNI обратный прокси (api.202020.ru:8443) не понимает,
                    // какой виртуальный хост запрашивается, и рвёт handshake —
                    // проверка ложно падала с "ошибка проверки (Ошибка сети)".
                    socket.sslParameters = socket.sslParameters.apply {
                        serverNames = listOf(SNIHostName(host))
                    }
                    socket.startHandshake()
                    val session = socket.session
                    val x509 = session.peerCertificates
                        .firstOrNull() as? java.security.cert.X509Certificate
                    socket.close()
                    CertHandshake(session.protocol, session.cipherSuite, x509)
                }.fold(
                    onSuccess = { hs -> buildCertCheckResult(hs, baseUrl, host, port, device) },
                    onFailure = { error ->
                        val chain = describeErrorChain(error)
                        ConnectionLogger.error(
                            "bff_tls_check_failed",
                            mapOf("host" to host, "port" to port, "error_chain" to chain)
                        )
                        Log.e(TAG_SYNC, "BFF TLS check failed: $chain", error)
                        val failStatus = BffCertificateStatus(
                            statusText = "⚪ TLS: ошибка проверки (${formatNetworkError(error)})",
                            warningText = ""
                        )
                        failStatus to TlsDiagnosticsRequest(
                            outcome = "error",
                            baseUrl = baseUrl, host = host, port = port,
                            statusText = failStatus.statusText,
                            appVersion = BuildConfig.VERSION_NAME, device = device,
                            errorChain = chain,
                            stacktrace = stacktraceHead(error)
                        )
                    }
                )
            }

            if (reportToServer) {
                runCatching { currentApi().postTlsDiagnostics(diagnostics) }
                    .onFailure { Log.w(TAG_SYNC, "postTlsDiagnostics failed: ${it.message}") }
            }
            status
        }

    // ВРЕМЕННО (8.62.36): отдельная кнопка «Проверить только сертификат».
    // Гоняет только TLS-проверку Base URL (без полной синхронизации) и шлёт
    // подробный отчёт в консоль сервера (POST /v1/mobile/diagnostics/tls),
    // чтобы диагностировать «⚪ TLS: ошибка проверки (Ошибка сети)» удалённо.
    fun checkBffCertificateOnly() {
        viewModelScope.launch {
            Log.i(TAG_SYNC, "checkBffCertificateOnly started")
            state = state.copy(
                isLoading = true,
                message = "Проверяю только TLS-сертификат…",
                messageSource = "global"
            )
            val status = runBffCertificateCheck(reportToServer = true)
            state = state.copy(
                isLoading = false,
                bffCertificateStatusText = status.statusText,
                bffCertificateWarningText = status.warningText,
                message = "Проверка сертификата: ${status.statusText} " +
                    "(детали отправлены в консоль сервера)",
                messageSource = "global"
            )
            Log.i(TAG_SYNC, "checkBffCertificateOnly finished: ${status.statusText}")
        }
    }


    fun refreshData() {
        if (state.isSyncInProgress) {
            Log.w(TAG_SYNC, "refreshData skipped: sync already in progress")
            state = state.copy(message = "Синхронизация уже выполняется", messageSource = "global")
            return
        }
        val effectiveBaseUrl = normalizeBaseUrlInput(state.baseUrlInput.ifBlank { preferences.apiBaseUrl })
        val hasToken = normalizeToken(state.token.ifBlank { preferences.apiToken }).isNotBlank()
        if (!hasToken) {
            // Без токена refreshSettingsFromServer молча пропускался, а refreshAvailability
            // всё равно бил по /v1/monitoring/availability без заголовка Authorization —
            // сервер логировал `unauthorized ... reason=missing` и отдавал 401.
            // Не шлём неаутентифицированные запросы, а просим настроить токен.
            Log.w(TAG_SYNC, "refreshData skipped: token is blank, baseUrl=$effectiveBaseUrl")
            state = state.copy(
                message = "Не задан токен доступа. Укажите токен в Настройках и сохраните его.",
                messageSource = "global"
            )
            return
        }
        val syncSessionId = startSyncProgressSession()
        Log.i(TAG_SYNC, "refreshData started, sessionId=$syncSessionId, baseUrl=$effectiveBaseUrl, hasToken=$hasToken")
        Log.i(TAG_SYNC, "sync flow start: refreshSettingsFromServer + refreshAvailability, sessionId=$syncSessionId")
        refreshSettingsFromServer(showErrors = true, syncSessionId = syncSessionId)
        refreshAvailability(syncSessionId = syncSessionId)
    }

    fun applyServerDownNotification(downServers: List<String>) {
        val normalized = downServers.map { it.trim() }.filter { it.isNotBlank() }.distinct()
        if (normalized.isEmpty()) return

        val text = normalized.joinToString(", ")
        state = state.copy(
            summaryText = "Недоступен: $text",
            message = "Из уведомления: $text",
            messageSource = "global"
        )
    }

    fun refreshAvailability(syncSessionId: Int? = null) {
        val effectiveToken = normalizeToken(state.token.ifBlank { preferences.apiToken })
        if (effectiveToken.isBlank()) {
            // Не шлём GET /v1/monitoring/availability без Authorization (сервер логирует
            // `unauthorized ... reason=missing` и отдаёт 401). Поведение как у
            // refreshSettingsFromServer, который при пустом токене тоже пропускается.
            Log.w(TAG_SYNC, "refreshAvailability skipped: effective token is blank, sessionId=$syncSessionId")
            state = state.copy(
                message = "Не задан токен доступа. Укажите токен в Настройках и сохраните его.",
                messageSource = "all_servers"
            )
            completeSyncProgressPart(syncSessionId)
            return
        }
        viewModelScope.launch {
            Log.i(TAG_SYNC, "refreshAvailability started, sessionId=$syncSessionId")
            Log.i(TAG_SYNC, "sync step availability started, sessionId=$syncSessionId")
            val serversForBatchCheck = state.managedServers.filter { managed ->
                managed.ip.isNotBlank() || managed.name.isNotBlank()
            }

            if (serversForBatchCheck.isEmpty()) {
                state = state.copy(isLoading = true)
                runCatching { fetchAvailabilityWithRetry() }
                    .onSuccess { response ->
                        val servers = if (response.servers.isNotEmpty()) response.servers else mapItemsToServers(response.items)
                        if (servers.isEmpty()) {
                            state = state.copy(
                                isLoading = false,
                                message = "API ответил, но список серверов пуст",
                                messageSource = "all_servers"
                            )
                            completeSyncProgressPart(syncSessionId)
                            return@onSuccess
                        }
                        state = state.copy(
                            isLoading = false,
                            servers = servers,
                            summaryText = buildSummaryText(servers),
                            message = "Данные обновлены",
                            messageSource = "all_servers",
                            isDataSynchronized = true,
                            lastSyncTime = LocalDateTime.now().format(syncTimeFormatter)
                        )
                        completeSyncProgressPart(syncSessionId)
                    }
                    .onFailure { error ->
                        Log.e(TAG_SYNC, "refreshAvailability failed (all servers API), sessionId=$syncSessionId, error=${error.message}", error)
                        val userMessage = when ((error as? HttpException)?.code()) {
                            401 -> "HTTP 401: нет доступа к статусу серверов. Проверь Base URL и токен в Настройках"
                            403 -> "HTTP 403: нет прав на получение статуса серверов"
                            else -> formatNetworkError(error)
                        }
                        state = state.copy(isLoading = false, message = userMessage, messageSource = "all_servers", isDataSynchronized = false)
                        completeSyncProgressPart(syncSessionId)
                    }
                return@launch
            }

            val totalServers = serversForBatchCheck.size
            val results = mutableListOf<ServerAvailability>()
            var failedChecks = 0
            state = state.copy(
                isLoading = true,
                isServerBatchCheckInProgress = true,
                serverBatchCheckProgress = 0f,
                serverBatchCheckCurrentServer = "подготовка"
            )

            serversForBatchCheck.forEachIndexed { index, managedServer ->
                val serverTarget = managedServer.ip.ifBlank { managedServer.name }.trim()
                val displayServerName = managedServer.name.ifBlank { managedServer.ip }
                val displayServerLabel = listOf(displayServerName, managedServer.ip.takeIf { it.isNotBlank() })
                    .distinct()
                    .joinToString(" • ")
                    .ifBlank { serverTarget }

                state = state.copy(
                    serverBatchCheckCurrentServer = displayServerLabel,
                    serverBatchCheckProgress = index.toFloat() / totalServers.toFloat()
                )

                val availability = runCatching {
                    currentApi().getAvailabilitySingle(serverTarget)
                }.getOrElse {
                    Log.e(TAG_SYNC, "refreshAvailability failed for server=$serverTarget, sessionId=$syncSessionId, error=${it.message}", it)
                    failedChecks += 1
                    null
                }

                val checkedServer = availability
                    ?.let { response ->
                        if (response.servers.isNotEmpty()) response.servers else mapItemsToServers(response.items)
                    }
                    ?.firstOrNull()
                    ?: ServerAvailability(
                        id = managedServer.ip.ifBlank { managedServer.name },
                        name = managedServer.name.ifBlank { managedServer.ip },
                        status = if (availability == null) "UNKNOWN" else "DOWN",
                        lastCheckedAt = null
                    )

                results += checkedServer

                state = state.copy(
                    serverBatchCheckProgress = (index + 1).toFloat() / totalServers.toFloat()
                )
            }

            val checksMessage = if (failedChecks > 0) {
                "Проверка завершена: ошибок $failedChecks из $totalServers"
            } else {
                "Проверка завершена: $totalServers из $totalServers"
            }

            state = state.copy(
                isLoading = false,
                isServerBatchCheckInProgress = false,
                serverBatchCheckProgress = 0f,
                serverBatchCheckCurrentServer = "",
                servers = results,
                summaryText = buildSummaryText(results),
                message = checksMessage,
                messageSource = "all_servers",
                isDataSynchronized = true,
                lastSyncTime = LocalDateTime.now().format(syncTimeFormatter)
            )
            Log.i(TAG_SYNC, "refreshAvailability finished: total=$totalServers, failed=$failedChecks, sessionId=$syncSessionId")
            Log.i(TAG_SYNC, "sync step availability finished, sessionId=$syncSessionId")
            completeSyncProgressPart(syncSessionId)
        }
    }

    private suspend fun fetchAvailabilityWithRetry(): ru.monitoring.mobile.api.AvailabilityResponse {
        return try {
            currentApi().getAvailability()
        } catch (error: Throwable) {
            val shouldRetry = error is SocketTimeoutException || error is ConnectException || error is UnknownHostException
            if (!shouldRetry) throw error
            currentApi().getAvailability()
        }
    }

    private fun buildLookupTokens(server: ManagedServer): Set<String> {
        fun normalize(value: String): String = value.trim().lowercase()

        val tokens = mutableSetOf<String>()
        listOf(server.ip, server.name).forEach { raw ->
            val value = normalize(raw)
            if (value.isNotBlank()) tokens += value

            val ipFromBrackets = Regex("\\(([^)]+)\\)").find(value)?.groupValues?.getOrNull(1)?.trim()
            if (!ipFromBrackets.isNullOrBlank()) tokens += ipFromBrackets

            val cleaned = value
                .replace("\"", "")
                .replace("'", "")
                .replace("`", "")
                .replace("(", " ")
                .replace(")", " ")
                .trim()
            if (cleaned.isNotBlank()) {
                tokens += cleaned
                cleaned.split(" ")
                    .map { it.trim() }
                    .filter { it.isNotBlank() }
                    .forEach { tokens += it }
            }
        }
        return tokens
    }

    fun refreshServerAvailability(server: ManagedServer) {
        val query = listOf(server.ip, server.name)
            .map { it.trim() }
            .firstOrNull { it.isNotBlank() }
            .orEmpty()
        if (query.isBlank()) return

        val serverTarget = server.ip.ifBlank { server.name }

        val effectiveToken = normalizeToken(state.token.ifBlank { preferences.apiToken })
        if (effectiveToken.isBlank()) {
            // Точечная проверка тоже бьёт по /v1/monitoring/availability/<server> —
            // без токена сервер логирует `reason=missing` и отдаёт 401.
            Log.w(TAG_SYNC, "refreshServerAvailability skipped: effective token is blank, server=$serverTarget")
            state = state.copy(
                message = "Не задан токен доступа. Укажите токен в Настройках и сохраните его.",
                messageSource = "server_availability",
                availabilityServerMessageTarget = serverTarget
            )
            return
        }

        viewModelScope.launch {
            state = state.copy(isLoading = true, availabilityServerMessageTarget = serverTarget)
            runCatching { currentApi().getAvailabilitySingle(serverTarget) }
                .onSuccess { response ->
                    val allServers = if (response.servers.isNotEmpty()) response.servers else mapItemsToServers(response.items)
                    val selected = allServers.firstOrNull()

                    if (selected == null) {
                        state = state.copy(
                            isLoading = false,
                            servers = emptyList(),
                            summaryText = "UP: 0, DOWN: 0, UNKNOWN: 0",
                            message = "Сервер \"$query\" не найден в ответе API",
                            messageSource = "server_availability",
                            availabilityServerMessageTarget = serverTarget
                        )
                        return@onSuccess
                    }

                    val statusLabel = selected.status.ifBlank { "UNKNOWN" }
                    val statusEmoji = when (statusLabel.lowercase()) {
                        "up" -> "✅"
                        "down" -> "❌"
                        else -> "❔"
                    }
                    state = state.copy(
                        isLoading = false,
                        servers = listOf(selected),
                        summaryText = "${server.name} (${server.ip}): $statusLabel",
                        message = "$statusEmoji ${server.name} (${server.ip}): $statusLabel",
                        messageSource = "server_availability",
                        availabilityServerMessageTarget = serverTarget,
                        isDataSynchronized = true,
                        lastSyncTime = LocalDateTime.now().format(syncTimeFormatter)
                    )
                }
                .onFailure { error ->
                    val userMessage = when ((error as? HttpException)?.code()) {
                        401 -> "HTTP 401: нет доступа к статусу серверов. Проверь Base URL и токен в Настройках"
                        403 -> "HTTP 403: нет прав на получение статуса серверов"
                        404 -> "Сервер \"$query\" не найден"
                        else -> formatNetworkError(error)
                    }
                    state = state.copy(
                        isLoading = false,
                        message = userMessage,
                        messageSource = "server_availability",
                        availabilityServerMessageTarget = serverTarget,
                        isDataSynchronized = false
                    )
                }
        }
    }

    fun refreshServerResources(server: ManagedServer) {
        val serverTarget = server.ip.ifBlank { server.name }.trim()
        if (serverTarget.isBlank()) return

        viewModelScope.launch {
            state = state.copy(isLoading = true, availabilityServerMessageTarget = serverTarget)
            runCatching { currentApi().getServerResources(serverTarget) }
                .onSuccess { response ->
                    val resources = response.resources
                    val cpuText = resources?.cpu?.let { "$it%" } ?: "N/A"
                    val ramText = resources?.ram?.let { "$it%" } ?: "N/A"
                    val diskText = resources?.disk?.let { "$it%" } ?: "N/A"
                    val methodText = resources?.accessMethod ?: "неизвестно"
                    val checkedAtText = resources?.timestamp ?: "N/A"
                    val targetName = response.serverName ?: server.name
                    val targetIp = response.serverIp ?: server.ip

                    val messageText = buildString {
                        append("📊 Ресурсы ")
                        append(targetName)
                        if (targetIp.isNotBlank()) append(" (").append(targetIp).append(")")
                        append("\n")
                        append("CPU: ").append(cpuText).append("\n")
                        append("RAM: ").append(ramText).append("\n")
                        append("Disk: ").append(diskText).append("\n")
                        append("Метод: ").append(methodText).append("\n")
                        append("Проверка: ").append(checkedAtText)
                    }

                    state = state.copy(
                        isLoading = false,
                        message = response.message?.takeIf { it.isNotBlank() } ?: messageText,
                        messageSource = "server_resources",
                        availabilityServerMessageTarget = serverTarget
                    )
                }
                .onFailure { error ->
                    val userMessage = when ((error as? HttpException)?.code()) {
                        401 -> "HTTP 401: нет доступа к ресурсам серверов. Проверь Base URL и токен в Настройках"
                        403 -> "HTTP 403: нет прав на просмотр ресурсов серверов"
                        404 -> "Сервер \"$serverTarget\" не найден"
                        409 -> "Мониторинг ресурсов отключён на сервере"
                        else -> formatNetworkError(error)
                    }
                    state = state.copy(
                        isLoading = false,
                        message = userMessage,
                        messageSource = "server_resources",
                        availabilityServerMessageTarget = serverTarget
                    )
                }
        }
    }


    fun toggleProxmoxBackupMenu() {
        if (state.extensionMenuAction == "backup_proxmox" && state.extensionMenuOptions.isNotEmpty()) {
            state = state.copy(
                extensionMenuOptions = emptyList(),
                extensionMenuAction = "",
                message = "Список серверов Proxmox скрыт",
                messageSource = "global"
            )
            return
        }
        sendAction("backup_proxmox")
    }

    fun toggleDatabaseBackupMenu() {
        if (state.extensionMenuAction == "backup_databases" && state.extensionMenuOptions.isNotEmpty()) {
            state = state.copy(
                extensionMenuOptions = emptyList(),
                extensionMenuAction = "",
                message = "Список бэкапов БД скрыт",
                messageSource = "global"
            )
            return
        }
        sendAction("backup_databases")
    }

    fun toggleMailBackupMenu() {
        if (state.extensionMenuAction == "backup_mail" && state.extensionMenuOptions.isNotEmpty()) {
            state = state.copy(
                extensionMenuOptions = emptyList(),
                extensionMenuAction = "",
                mailBackupHistoryTitle = "",
                mailBackupHistoryItems = emptyList(),
                message = "Меню бэкапов почты скрыто",
                messageSource = "global"
            )
            return
        }
        sendAction("backup_mail")
    }

    fun openExtensionsSettingsMenu() {
        viewModelScope.launch {
            state = state.copy(
                isLoading = true,
                extensionSettingsMenuOptions = emptyList(),
                extensionSettingsMenuAction = ""
            )

            val extensionsResponse = runCatching { currentApi().getExtensionsSettings() }.getOrNull()
            val menuResponse = runCatching {
                currentApi().runControlAction(ControlActionRequest("open_extensions_settings"))
            }.getOrNull()

            if (extensionsResponse == null && menuResponse == null) {
                state = state.copy(
                    isLoading = false,
                    message = "Не удалось загрузить настройки расширений",
                    messageSource = "extensions_settings"
                )
                return@launch
            }

            val extensions = extensionsResponse?.items ?: state.extensions
            val fallbackOptions = buildExtensionsSettingsFallbackOptions(extensions)
            state = state.copy(
                isLoading = false,
                extensions = extensions,
                message = menuResponse?.message ?: "Список расширений обновлён",
                messageSource = "extensions_settings",
                extensionSettingsMenuOptions = fallbackOptions,
                extensionSettingsMenuAction = "open_extensions_settings"
            )
        }
    }

    fun runExtensionsSettingsAction(action: String) {
        val normalizedAction = normalizeExtensionsSettingsAction(action.trim())
        if (normalizedAction.isBlank()) return

        viewModelScope.launch {
            val localMenuOptions = buildLocalExtensionsSettingsMenuOptions(normalizedAction)
            if (localMenuOptions != null) {
                val message = localExtensionsSettingsMessage(normalizedAction)
                state = state.copy(
                    isLoading = false,
                    message = message,
                    messageSource = "extensions_settings",
                    extensionSettingsMenuOptions = localMenuOptions,
                    extensionSettingsMenuAction = normalizedAction
                )
                return@launch
            }

            state = state.copy(isLoading = true)
            val actionCall = if (shouldRunExtensionsSettingsViaControlApi(normalizedAction)) {
                runCatching {
                    currentApi().runControlAction(ControlActionRequest(normalizedAction))
                }.map { response ->
                    val filteredOptions = filterMenuOptionsByEnabledExtensions(
                        response.menuOptions.orEmpty(),
                        state.extensions
                    )
                    val shouldUseFreshOptions = shouldReplaceExtensionSettingsOptions(normalizedAction)
                    val nextOptions = if (filteredOptions.isNotEmpty() || shouldUseFreshOptions) {
                        filteredOptions
                    } else {
                        state.extensionSettingsMenuOptions
                    }
                    Triple(
                        response.message ?: response.result ?: "Команда отправлена",
                        nextOptions,
                        normalizedAction
                    )
                }
            } else {
                runCatching {
                    currentApi().runExtensionsAction(ExtensionsActionRequest(normalizedAction))
                }.map { response ->
                    val filteredOptions = filterMenuOptionsByEnabledExtensions(
                        response.menuOptions.orEmpty(),
                        state.extensions
                    )
                    val shouldUseFreshOptions = shouldReplaceExtensionSettingsOptions(normalizedAction)
                    val nextOptions = if (filteredOptions.isNotEmpty() || shouldUseFreshOptions) {
                        filteredOptions
                    } else {
                        state.extensionSettingsMenuOptions
                    }
                    Triple(
                        response.message ?: "Команда отправлена",
                        nextOptions,
                        if (filteredOptions.isNotEmpty()) normalizedAction else state.extensionSettingsMenuAction
                    )
                }
            }
            actionCall
                .onSuccess { response ->
                    val refreshedResponse = if (shouldReloadProxmoxPatterns(normalizedAction)) {
                        runCatching {
                            currentApi().runExtensionsAction(ExtensionsActionRequest("settings_patterns_proxmox"))
                        }.map { refreshResult ->
                            val filteredOptions = filterMenuOptionsByEnabledExtensions(
                                refreshResult.menuOptions.orEmpty(),
                                state.extensions
                            )
                            Triple(
                                refreshResult.message ?: "Команда отправлена",
                                filteredOptions,
                                "settings_patterns_proxmox"
                            )
                        }.getOrNull() ?: response
                    } else {
                        response
                    }
                    val zfsHostMenuOptions = resolveZfsHostMenuOptions(
                        action = normalizedAction,
                        nextOptions = refreshedResponse.second
                    )
                    state = state.copy(
                        isLoading = false,
                        message = refreshedResponse.first,
                        messageSource = "extensions_settings",
                        extensionSettingsMenuOptions = refreshedResponse.second,
                        extensionSettingsMenuAction = refreshedResponse.third,
                        zfsHostMenuOptions = zfsHostMenuOptions
                    )
                }
                .onFailure { error ->
                    val userMessage = when ((error as? HttpException)?.code()) {
                        401 -> "HTTP 401: нет доступа к настройкам расширений. Проверь Base URL и токен"
                        403 -> "HTTP 403: нет прав на настройки расширений"
                        else -> formatNetworkError(error)
                    }
                    state = state.copy(
                        isLoading = false,
                        message = userMessage,
                        messageSource = "extensions_settings"
                    )
                }
        }
    }

    private fun shouldReloadProxmoxPatterns(action: String): Boolean =
        action.startsWith("settings_proxmox_pattern_add|") ||
            action.startsWith("settings_proxmox_pattern_edit_") ||
            action.startsWith("settings_proxmox_pattern_delete_") ||
            action.startsWith("settings_proxmox_pattern_toggle_")

    private fun shouldRunExtensionsSettingsViaControlApi(action: String): Boolean =
        action in extensionSettingsControlActions ||
            action.startsWith("set_cpu_") ||
            action.startsWith("set_ram_") ||
            action.startsWith("set_disk_") ||
            action.startsWith("backup_host_") ||
            action.startsWith("db_detail_") ||
            action.startsWith("settings_db_toggle_monitor_") ||
            action.startsWith("backup_mail") ||
            action.startsWith("supplier_stock_reports_") ||
            action.startsWith("supplier_stock_report_source_day|")

    private fun shouldReplaceExtensionSettingsOptions(action: String): Boolean =
        action.startsWith("settings_zfs")

    private fun resolveZfsHostMenuOptions(action: String, nextOptions: List<MenuOption>): List<MenuOption> {
        val zfsOptions = extractZfsHostMenuOptions(nextOptions)
        return if (action == "settings_zfs_list") {
            zfsOptions
        } else if (zfsOptions.isNotEmpty()) {
            zfsOptions
        } else {
            state.zfsHostMenuOptions
        }
    }

    private fun extractZfsHostMenuOptions(options: List<MenuOption>): List<MenuOption> {
        return options.filter { option ->
            val action = option.action?.trim().orEmpty()
            val callbackAction = option.callbackData?.trim().orEmpty()
            val callbackActionCamel = option.callbackDataCamel?.trim().orEmpty()
            listOf(action, callbackAction, callbackActionCamel).any { candidate ->
                candidate.startsWith("settings_zfs_toggle_") ||
                    candidate.startsWith("settings_zfs_edit_name_") ||
                    candidate.startsWith("settings_zfs_delete_")
            }
        }
    }

    private fun normalizeExtensionsSettingsAction(action: String): String = when (action) {
        "zfs" -> "zfs_menu"
        "settings_backup_hosts" -> "settings_backup_proxmox"
        "settings_backup_patterns" -> "settings_patterns_proxmox"
        "settings_backup_databases" -> "settings_db_main"
        "settings_backup_db_patterns" -> "settings_patterns_db"
        "settings_backup_mail" -> "settings_ext_backup_mail"
        "settings_stock_load" -> "settings_ext_stock_load"
        "settings_supplier_stock" -> "settings_ext_supplier_stock"
        else -> action
    }

    private fun localExtensionsSettingsMessage(action: String): String = when (action) {
        "settings_ext_backup_proxmox" -> "🖥️ Настройки Proxmox открыты."
        "settings_ext_backup_db" -> "🗃️ Настройки бэкапов БД открыты."
        "settings_ext_backup_mail" -> "📬 Настройки бэкапов почты открыты."
        "settings_ext_stock_load" -> "📦 Настройки загрузки остатков 1С открыты."
        "settings_ext_supplier_stock" -> "📦 Настройки остатков поставщиков открыты."
        "settings_resources" -> "💻 Настройки ресурсов открыты."
        "settings_zfs" -> "🧊 Настройки ZFS открыты."
        "settings_backup_hosts" -> "🖥️ Раздел «Хосты» открыт."
        "settings_backup_patterns" -> "🔍 Раздел «Паттерны» открыт."
        "settings_backup_databases" -> "🗃️ Раздел «Базы данных» открыт."
        "settings_backup_db_patterns" -> "🔍 Раздел «Паттерны БД» открыт."
        "settings_backup_mail" -> "📬 Раздел «Почтовые бэкапы» открыт."
        "settings_stock_load" -> "📦 Раздел «Загрузка остатков 1С» открыт."
        "settings_supplier_stock" -> "📦 Раздел «Остатки поставщиков» открыт."
        "settings_patterns_zfs" -> "🔍 Раздел «Паттерны ZFS» открыт."
        in localResourceThresholdActions -> "Введите новый порог ресурса в процентах."
        localExtensionsSettingsBackAction -> "Список настроек расширений обновлён."
        else -> "Настройки расширений открыты."
    }

    private fun buildLocalExtensionsSettingsMenuOptions(action: String): List<MenuOption>? {
        return when (action) {
            "settings_resources" -> localResourcesSettingsActions
            in localResourceThresholdActions -> localResourcesSettingsActions
            localExtensionsSettingsBackAction -> buildExtensionsSettingsFallbackOptions(state.extensions) +
                MenuOption(label = "✖️ Закрыть", action = localExtensionsSettingsCloseAction)
            localExtensionsSettingsCloseAction -> emptyList()
            else -> null
        }
    }

    private fun resolveMenuOptionAction(option: MenuOption, preferCallbackData: Boolean = false): String {
        val optionAction = option.action?.trim().orEmpty()
        val callbackAction = option.callbackData?.trim().orEmpty()
        val callbackActionCamel = option.callbackDataCamel?.trim().orEmpty()

        return if (preferCallbackData) {
            when {
                callbackAction.isNotBlank() -> callbackAction
                callbackActionCamel.isNotBlank() -> callbackActionCamel
                optionAction.isNotBlank() -> optionAction
                else -> ""
            }
        } else {
            when {
                optionAction.isNotBlank() -> optionAction
                callbackAction.isNotBlank() -> callbackAction
                callbackActionCamel.isNotBlank() -> callbackActionCamel
                else -> ""
            }
        }
    }

    private fun filterMenuOptionsByEnabledExtensions(
        options: List<MenuOption>,
        extensions: List<ExtensionItem>
    ): List<MenuOption> {
        val enabledExtensionIds = extensions.asSequence()
            .filter { it.enabled }
            .map { normalizeExtensionId(it.id) }
            .filter { it.isNotBlank() }
            .toSet()
        if (enabledExtensionIds.isEmpty()) return emptyList()

        return options.filter { option ->
            val optionExtensionId = normalizeExtensionId(option.extensionId.orEmpty())
            val targetAction = resolveMenuOptionAction(option)
            if (optionExtensionId.isNotBlank()) {
                return@filter optionExtensionId in enabledExtensionIds
            }
            if (targetAction.isBlank()) return@filter false
            val mappedExtensionId = mapActionToExtensionId(targetAction)?.let(::normalizeExtensionId)
            mappedExtensionId == null || mappedExtensionId in enabledExtensionIds
        }
    }

    private fun normalizeExtensionId(id: String): String = id
        .trim()
        .lowercase()
        .replace('-', '_')

    private fun mapActionToExtensionId(action: String): String? =
        extensionActionToIdMatchers.firstOrNull { (matcher, _) -> matcher(action) }?.second

    private fun buildExtensionsSettingsFallbackOptions(extensions: List<ExtensionItem>): List<MenuOption> {
        val enabledExtensionIds = extensions.asSequence()
            .filter { it.enabled }
            .map { normalizeExtensionId(it.id) }
            .filter { it.isNotBlank() }
            .toSet()
        if (enabledExtensionIds.isEmpty()) return emptyList()

        return extensionSettingsFallbackActions.asSequence()
            .filter { (extensionId, _, _) -> normalizeExtensionId(extensionId) in enabledExtensionIds }
            .map { (extensionId, label, action) ->
                MenuOption(
                    label = label,
                    action = action,
                    extensionId = extensionId
                )
            }
            .toList()
    }

    fun toggleExtension(id: String, enabled: Boolean) {
        val extensionId = id.trim()
        if (extensionId.isBlank()) return

        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().updateExtensionSettings(extensionId, ExtensionUpdateRequest(enabled)) }
                .onSuccess { response ->
                    refreshExtensionsSettings(response.message ?: if (enabled) "Расширение включено" else "Расширение отключено")
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun enableAllExtensions() {
        runExtensionsAction("enable_all", "Все расширения включены")
    }

    fun disableAllExtensions() {
        runExtensionsAction("disable_all", "Все расширения отключены")
    }

    fun toggleReportExtension(id: String, included: Boolean) {
        val extensionId = id.trim()
        if (extensionId.isBlank()) return

        val current = state.reportExtensionOptions
            .filter { it.included }
            .map { it.id }
            .toMutableSet()
        if (included) current.add(extensionId) else current.remove(extensionId)

        // Сохраняем канонический порядок из списка доступных опций.
        val ordered = state.reportExtensionOptions
            .map { it.id }
            .filter { it in current }

        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().updateReportSettings(SettingsReportRequest(ordered)) }
                .onSuccess { response ->
                    // См. refreshSettingsFromServer: null владельца очищает
                    // подпись, а не оставляет прежнего.
                    val updatedSettings = response.settings
                    state = state.copy(
                        isLoading = false,
                        reportExtensionOptions = updatedSettings?.available ?: state.reportExtensionOptions,
                        reportSettingsScope = updatedSettings?.scope ?: state.reportSettingsScope,
                        reportSettingsOwner = if (updatedSettings != null) {
                            updatedSettings.user
                        } else {
                            state.reportSettingsOwner
                        },
                        message = "Состав отчёта обновлён",
                        messageSource = "report_settings"
                    )
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    private fun runExtensionsAction(action: String, fallbackMessage: String) {
        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching {
                    if (
                    action in extensionControlActions ||
                    action == "backup_databases" ||
                    action.startsWith("backup_host_") ||
                    action.startsWith("db_detail_") ||
                    action.startsWith("settings_db_toggle_monitor_") ||
                    action.startsWith("backup_mail") ||
                    action.startsWith("supplier_stock_reports_") ||
                    action.startsWith("supplier_stock_report_source_day|")
                ) {
                        currentApi().runControlAction(ControlActionRequest(action)).message
                    } else {
                        currentApi().runExtensionsAction(ExtensionsActionRequest(action)).message
                    }
                }
                .onSuccess { message ->
                    refreshExtensionsSettings(message ?: fallbackMessage)
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    private fun refreshExtensionsSettings(successMessage: String? = null, messageSource: String = "global") {
        viewModelScope.launch {
            runCatching { currentApi().getExtensionsSettings() }
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        extensions = response.items,
                        message = successMessage ?: "Список расширений обновлён",
                        messageSource = messageSource
                    )
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun sendAction(action: String) {
        if (action == "dismiss_tunnel_history") {
            state = state.copy(routeHistory = null, routeHistoryCursor = null)
            return
        }
        if (hasUnsavedConnectionSettings()) {
            state = state.copy(message = "Сначала сохрани Base URL и токен в Настройках")
            return
        }

        val normalizedAction = normalizeExtensionsSettingsAction(action.trim())
        if (normalizedAction.isBlank()) return

        if (
            normalizedAction in extensionMainMenuActions ||
            normalizedAction.startsWith("zfsp_") ||
            normalizedAction == "backup_proxmox" ||
            normalizedAction == "backup_databases" ||
            normalizedAction.startsWith("backup_host_") ||
            normalizedAction.startsWith("backup_cc_host|") ||
            normalizedAction == "backup_cc_final" ||
            normalizedAction.startsWith("db_detail_") ||
            normalizedAction.startsWith("settings_db_toggle_monitor_") ||
            normalizedAction.startsWith("backup_mail") ||
            normalizedAction.startsWith("supplier_stock_reports_") ||
            normalizedAction.startsWith("supplier_stock_report_source_day|") ||
            normalizedAction.startsWith("snapshot_transfer_host_") ||
            normalizedAction.startsWith("ids_")
        ) {
            viewModelScope.launch {
                state = state.copy(isLoading = true)
                if (
                    normalizedAction in extensionControlActions ||
                    normalizedAction.startsWith("zfsp_") ||
                    normalizedAction == "backup_databases" ||
                    normalizedAction.startsWith("backup_host_") ||
                    normalizedAction.startsWith("backup_cc_host|") ||
                    normalizedAction == "backup_cc_final" ||
                    normalizedAction.startsWith("db_detail_") ||
                    normalizedAction.startsWith("settings_db_toggle_monitor_") ||
                    normalizedAction.startsWith("backup_mail") ||
                    normalizedAction.startsWith("supplier_stock_reports_") ||
                    normalizedAction.startsWith("supplier_stock_report_source_day|") ||
                    normalizedAction.startsWith("snapshot_transfer_host_") ||
                    normalizedAction.startsWith("ids_")
                ) {
                    runCatching { currentApi().runControlAction(ControlActionRequest(normalizedAction)) }
                        .onSuccess { response ->
                            val zfsHostMenuOptions = state.zfsHostMenuOptions
                            val refreshedZfsHostMenuOptions = if (normalizedAction == "zfs" || normalizedAction == "zfs_menu") {
                                runCatching { fetchZfsHostSettingsMenuOptions() }.getOrElse { zfsHostMenuOptions }
                            } else {
                                zfsHostMenuOptions
                            }
                            val mailHistory = if (normalizedAction.startsWith("backup_mail")) {
                                parseMailBackupHistory(resolveControlActionMessage(response))
                            } else {
                                null
                            }
                            val zfsResponseBundle = if (normalizedAction == "zfs" || normalizedAction == "zfs_menu") {
                                runCatching { fetchZfsLatestStatusesResponse(response) }
                                    .getOrElse { Pair(response, null) }
                            } else {
                                Pair(response, response)
                            }
                            val zfsRootResponse = zfsResponseBundle.first
                            val zfsLatestResponse = zfsResponseBundle.second
                            val zfsPrimaryResponse = zfsLatestResponse ?: zfsRootResponse
                            val resolvedMenuOptions = resolveControlActionMenuOptions(zfsPrimaryResponse)
                            val monitoredMenuOptions = when {
                                normalizedAction == "backup_proxmox" -> resolvedMenuOptions.filterNot { option ->
                                    isDisabledProxmoxBackupOption(option)
                                }
                                normalizedAction == "backup_databases" -> resolvedMenuOptions.filter { option ->
                                    val optionAction = option.action?.trim().orEmpty()
                                    val callbackAction = option.callbackData?.trim().orEmpty()
                                    val callbackActionCamel = option.callbackDataCamel?.trim().orEmpty()
                                    listOf(optionAction, callbackAction, callbackActionCamel)
                                        .any { it.startsWith("db_detail_") }
                                }.filterNot { option ->
                                    isDisabledDatabaseBackupOption(option)
                                }
                                else -> resolvedMenuOptions
                            }
                            val hasProblemBackups = monitoredMenuOptions
                                .any { option -> isProblemBackupOption(option) }
                            val zfsSummary = if (normalizedAction == "zfs" || normalizedAction == "zfs_menu") {
                                buildBackupTileSummary(zfsLatestResponse)
                                    ?: buildBackupTileSummary(zfsRootResponse)
                            } else {
                                null
                            }
                            val zfsPoolFreeSpaceSummary = if (normalizedAction == "zfs_pool_free_space_menu") {
                                buildBackupTileSummary(response)
                            } else {
                                null
                            }
                            val snapshotTransferSummary = if (normalizedAction == "snapshot_transfer_menu") {
                                buildSnapshotTransferTileSummary(response)
                            } else {
                                null
                            }
                            val tlsCertSummary = if (normalizedAction == "tls_cert_monitor_status") {
                                buildTlsCertTileSummary(response)
                            } else {
                                null
                            }
                            val idsCertSummary = if (normalizedAction.startsWith("ids_")) {
                                buildIdsCertTileSummary(response)
                            } else {
                                null
                            }
                            val supplierStockSummary = if (normalizedAction == "supplier_stock_reports") {
                                buildSupplierStockTileSummary(response)
                            } else {
                                null
                            }
                            state = state.copy(
                                isLoading = false,
                                message = resolveControlActionMessage(zfsPrimaryResponse).ifBlank { "Команда отправлена" },
                                messageSource = "global",
                                zfsStatusMessage = if (normalizedAction == "zfs" || normalizedAction == "zfs_menu") {
                                    resolveControlActionMessage(zfsPrimaryResponse)
                                } else {
                                    state.zfsStatusMessage
                                },
                                extensionMenuOptions = resolvedMenuOptions,
                                extensionMenuAction = if (
                                    normalizedAction == "zfs_menu" ||
                                    normalizedAction == "zfs"
                                ) {
                                    "zfs_menu"
                                } else if (resolvedMenuOptions.isEmpty()) {
                                    ""
                                } else {
                                    normalizedAction
                                },
                                backupProxmoxHasProblemItems = if (normalizedAction == "backup_proxmox") hasProblemBackups else state.backupProxmoxHasProblemItems,
                                backupDatabasesHasProblemItems = if (normalizedAction == "backup_databases") hasProblemBackups else state.backupDatabasesHasProblemItems,
                                mailBackupHistoryTitle = mailHistory?.title.orEmpty(),
                                mailBackupHistoryItems = mailHistory?.items.orEmpty(),
                                zfsHostMenuOptions = refreshedZfsHostMenuOptions,
                                zfsSummary = zfsSummary?.ratioText ?: state.zfsSummary,
                                zfsHasProblemItems = zfsSummary?.hasProblem ?: state.zfsHasProblemItems,
                                zfsPoolFreeSpaceSummary = zfsPoolFreeSpaceSummary?.ratioText ?: state.zfsPoolFreeSpaceSummary,
                                zfsPoolFreeSpaceHasProblemItems = zfsPoolFreeSpaceSummary?.hasProblem
                                    ?: state.zfsPoolFreeSpaceHasProblemItems,
                                snapshotTransferSummary = snapshotTransferSummary?.ratioText ?: state.snapshotTransferSummary,
                                snapshotTransferHasProblemItems = snapshotTransferSummary?.hasProblem
                                    ?: state.snapshotTransferHasProblemItems,
                                tlsCertSummary = tlsCertSummary?.ratioText ?: state.tlsCertSummary,
                                tlsCertHasProblemItems = tlsCertSummary?.hasProblem
                                    ?: state.tlsCertHasProblemItems,
                                idsCertSummary = idsCertSummary?.ratioText ?: state.idsCertSummary,
                                idsCertHasProblemItems = idsCertSummary?.hasProblem
                                    ?: state.idsCertHasProblemItems,
                                supplierStockSummary = supplierStockSummary?.ratioText ?: state.supplierStockSummary,
                                supplierStockHasProblemItems = supplierStockSummary?.hasProblem
                                    ?: state.supplierStockHasProblemItems,
                                mailBackupLastVolume = mailHistory?.items?.firstOrNull()?.size
                                    ?: extractMailBackupVolume(resolveControlActionMessage(zfsPrimaryResponse))
                                    ?: state.mailBackupLastVolume
                            )
                        }
                        .onFailure { error ->
                            val userMessage = when ((error as? HttpException)?.code()) {
                                401 -> "HTTP 401: нет доступа к расширениям. Проверь Base URL и токен в Настройках"
                                403 -> "HTTP 403: нет прав на команды расширений"
                                else -> formatNetworkError(error)
                            }
                            state = state.copy(
                                isLoading = false,
                                message = userMessage,
                                messageSource = "global",
                                extensionMenuOptions = emptyList(),
                                extensionMenuAction = "",
                                mailBackupHistoryTitle = "",
                                mailBackupHistoryItems = emptyList()
                            )
                        }
                } else {
                    runCatching { currentApi().runExtensionsAction(ExtensionsActionRequest(normalizedAction)) }
                        .onSuccess { response ->
                            state = state.copy(
                                isLoading = false,
                                message = response.message ?: "Команда отправлена",
                                messageSource = "global",
                                extensionMenuOptions = emptyList(),
                                extensionMenuAction = "",
                                mailBackupHistoryTitle = "",
                                mailBackupHistoryItems = emptyList()
                            )
                            refreshSettingsFromServer(showErrors = false)
                        }
                        .onFailure { error ->
                            val userMessage = when ((error as? HttpException)?.code()) {
                                401 -> "HTTP 401: нет доступа к расширениям. Проверь Base URL и токен в Настройках"
                                403 -> "HTTP 403: нет прав на команды расширений"
                                else -> formatNetworkError(error)
                            }
                            state = state.copy(
                                isLoading = false,
                                message = userMessage,
                                messageSource = "global",
                                extensionMenuOptions = emptyList(),
                                extensionMenuAction = "",
                                mailBackupHistoryTitle = "",
                                mailBackupHistoryItems = emptyList()
                            )
                        }
                }
            }
            return
        }

        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching {
                if (normalizedAction == "send_morning_report") {
                    runMorningReportControlAction()
                } else {
                    currentApi().runControlAction(ControlActionRequest(normalizedAction))
                }
            }
                .onSuccess { response ->
                    val actionMessage = response.message ?: response.result ?: "Команда отправлена"
                    if (normalizedAction.startsWith("tunnel_history_")) {
                        state = state.copy(
                            isLoading = false,
                            routeHistory = actionMessage,
                            routeHistoryCursor = response.nextCursor
                        )
                        return@onSuccess
                    }
                    if (normalizedAction == "send_morning_report") {
                        saveMorningReport(actionMessage, response.morningReport)
                    }
                    state = state.copy(
                        isLoading = false,
                        message = actionMessage,
                        messageSource = if (normalizedAction == "send_morning_report") "morning_report" else "global",
                        extensionMenuOptions = emptyList(),
                        extensionMenuAction = "",
                        mailBackupHistoryTitle = "",
                        mailBackupHistoryItems = emptyList()
                    )
                    if (normalizedAction.startsWith("tunnel_")) {
                        runCatching { currentApi().getControlStatus() }.onSuccess { control ->
                            state = state.copy(
                                tunnelActions = control.tunnelActions.orEmpty(),
                                channelReport = control.channelReport
                            )
                        }
                    } else {
                        refreshSettingsFromServer(showErrors = false)
                    }
                }
                .onFailure { error ->
                    val userMessage = if (normalizedAction.startsWith("tunnel_") && error is HttpException) {
                        runCatching {
                            org.json.JSONObject(error.response()?.errorBody()?.string().orEmpty()).getString("message")
                        }.getOrElse { formatNetworkError(error) }
                    } else when ((error as? HttpException)?.code()) {
                        401 -> "HTTP 401: нет доступа к командам управления. Проверь Base URL и токен в Настройках"
                        403 -> "HTTP 403: нет прав на команды управления"
                        else -> formatNetworkError(error)
                    }
                    state = state.copy(
                        isLoading = false,
                        message = userMessage,
                        messageSource = if (normalizedAction == "send_morning_report") "morning_report" else "global",
                        extensionMenuOptions = emptyList(),
                        extensionMenuAction = "",
                        mailBackupHistoryTitle = "",
                        mailBackupHistoryItems = emptyList()
                    )
                }
        }
    }

    fun fetchProxmoxHostBackups(host: String) {
        val normalizedHost = host.trim()
        if (normalizedHost.isBlank()) return
        if (hasUnsavedConnectionSettings()) {
            state = state.copy(
                proxmoxHostBackupsHost = normalizedHost,
                proxmoxHostBackupsText = "Сначала сохрани Base URL и токен в Настройках",
                isProxmoxHostBackupsLoading = false
            )
            return
        }
        viewModelScope.launch {
            state = state.copy(
                proxmoxHostBackupsHost = normalizedHost,
                proxmoxHostBackupsText = "",
                isProxmoxHostBackupsLoading = true
            )
            runCatching {
                currentApi().runControlAction(ControlActionRequest("backup_host_$normalizedHost"))
            }
                .onSuccess { response ->
                    val text = resolveControlActionMessage(response)
                    state = state.copy(
                        isProxmoxHostBackupsLoading = false,
                        proxmoxHostBackupsText = text.ifBlank { "Нет данных по этому хосту" }
                    )
                }
                .onFailure { error ->
                    val userMessage = when ((error as? HttpException)?.code()) {
                        401 -> "HTTP 401: нет доступа. Проверь Base URL и токен в Настройках"
                        403 -> "HTTP 403: нет прав на чтение бэкапов хоста"
                        else -> formatNetworkError(error)
                    }
                    state = state.copy(
                        isProxmoxHostBackupsLoading = false,
                        proxmoxHostBackupsText = userMessage
                    )
                }
        }
    }

    fun closeProxmoxHostBackups() {
        state = state.copy(
            proxmoxHostBackupsHost = "",
            proxmoxHostBackupsText = "",
            isProxmoxHostBackupsLoading = false
        )
    }

    private fun parseMailBackupHistory(message: String): MailBackupHistory? {
        if (message.isBlank()) return null
        val lines = message.lines().map { it.trim() }.filter { it.isNotBlank() }
        if (lines.isEmpty()) return null

        val normalizedLines = lines.map { line ->
            line
                .replace("*", "")
                .replace("\\_", "_")
                .replace("\\-", "-")
                .replace("\\(", "(")
                .replace("\\)", ")")
        }
        val title = normalizedLines.firstOrNull {
            it.contains("бэкап", ignoreCase = true) && it.contains("почт", ignoreCase = true)
        } ?: normalizedLines.first()
        val items = normalizedLines.drop(1).mapNotNull { line ->
            val match = mailBackupHistoryRegexes.firstNotNullOfOrNull { regex ->
                regex.matchEntire(line)
            } ?: return@mapNotNull null
            MailBackupHistoryItem(
                statusIcon = match.groupValues[1].trim(),
                size = match.groupValues[2].trim(),
                path = match.groupValues[3].trim(),
                relativeTime = match.groupValues[4].trim()
            )
        }

        return if (items.isNotEmpty()) MailBackupHistory(title = title, items = items) else null
    }

    private fun extractMailBackupVolume(message: String): String? {
        if (message.isBlank()) return null
        val normalized = message
            .replace("*", "")
            .replace("\\_", "_")
            .replace("\\-", "-")
            .replace("\\(", "(")
            .replace("\\)", ")")
        return mailBackupVolumeRegexes.firstNotNullOfOrNull { regex ->
            regex.find(normalized)?.groupValues?.getOrNull(1)?.trim()?.trimEnd('.', ',', ';')
        }
    }

    private suspend fun runMorningReportControlAction() =
        runCatching {
            currentApi().runControlAction(ControlActionRequest(morningReportActions.first()))
        }.recoverCatching {
            currentApi().runControlAction(ControlActionRequest(morningReportActions.last()))
        }.getOrThrow()

    fun addTelegramChatId() {
        val chatId = state.newTelegramChatIdInput.trim()
        if (chatId.isBlank()) {
            state = state.copy(message = "Введи chat_id для добавления")
            return
        }

        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().addBotChat(BotChatRequest(chatId)) }
                .onSuccess { response ->
                    val ids = response.settings?.telegramChatIds ?: state.telegramChatIds
                    state = state.copy(
                        isLoading = false,
                        telegramChatIds = ids,
                        telegramChatIdInput = response.settings?.telegramChatId ?: state.telegramChatIdInput,
                        newTelegramChatIdInput = "",
                        message = "Chat ID добавлен"
                    )
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun removeTelegramChatId(chatId: String) {
        val normalized = chatId.trim()
        if (normalized.isBlank()) return

        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().removeBotChat(normalized) }
                .onSuccess { response ->
                    val ids = response.settings?.telegramChatIds ?: state.telegramChatIds.filterNot { it == normalized }
                    state = state.copy(
                        isLoading = false,
                        telegramChatIds = ids,
                        telegramChatIdInput = response.settings?.telegramChatId ?: state.telegramChatIdInput,
                        message = "Chat ID удален"
                    )
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun addWindowsCredential() {
        val username = state.windowsCredUsernameInput.trim()
        val password = state.windowsCredPasswordInput.trim()
        val serverType = state.windowsCredServerTypeInput.trim().ifBlank { "default" }
        val priority = state.windowsCredPriorityInput.toIntOrNull() ?: 0

        if (username.isBlank() || password.isBlank()) {
            state = state.copy(message = "Для Windows-учетки нужны username и password")
            return
        }

        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching {
                currentApi().addWindowsCredential(
                    AddWindowsCredentialRequest(
                        username = username,
                        password = password,
                        serverType = serverType,
                        priority = priority
                    )
                )
            }
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        windowsCredentials = response.items,
                        windowsServerTypes = response.serverTypes,
                        windowsCredUsernameInput = "",
                        windowsCredPasswordInput = "",
                        windowsCredServerTypeInput = "",
                        windowsCredPriorityInput = "0",
                        message = "Windows-учетка добавлена"
                    )
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun removeWindowsCredential(credId: Int?) {
        if (credId == null) return
        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().deleteWindowsCredential(credId) }
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        windowsCredentials = response.items,
                        windowsServerTypes = response.serverTypes,
                        message = "Windows-учетка удалена"
                    )
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun createWindowsType() {
        val typeName = state.createWindowsTypeInput.trim()
        if (typeName.isBlank()) {
            state = state.copy(message = "Введите имя нового типа")
            return
        }
        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().createWindowsType(CreateWindowsTypeRequest(typeName)) }
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        windowsTypes = response.types,
                        windowsServerTypes = response.types.map { it.name },
                        createWindowsTypeInput = "",
                        message = "Тип создан"
                    )
                    refreshSettingsFromServer(showErrors = false)
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun renameWindowsType() {
        val oldType = state.renameOldTypeInput.trim()
        val newType = state.renameNewTypeInput.trim()
        if (oldType.isBlank() || newType.isBlank()) {
            state = state.copy(message = "Заполни старое и новое имя типа")
            return
        }
        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().renameWindowsType(oldType, RenameWindowsTypeRequest(newType)) }
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        windowsTypes = response.types,
                        windowsServerTypes = response.types.map { it.name },
                        renameOldTypeInput = "",
                        renameNewTypeInput = "",
                        message = "Тип переименован"
                    )
                    refreshSettingsFromServer(showErrors = false)
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun mergeWindowsTypes() {
        val source = state.mergeSourceTypeInput.trim()
        val target = state.mergeTargetTypeInput.trim()
        if (source.isBlank() || target.isBlank() || source == target) {
            state = state.copy(message = "Укажи source/target типы (и они должны отличаться)")
            return
        }
        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().mergeWindowsTypes(MergeWindowsTypesRequest(source, target)) }
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        windowsTypes = response.types,
                        windowsServerTypes = response.types.map { it.name },
                        mergeSourceTypeInput = "",
                        mergeTargetTypeInput = "",
                        message = "Типы объединены"
                    )
                    refreshSettingsFromServer(showErrors = false)
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun deleteWindowsType() {
        val typeName = state.deleteTypeInput.trim()
        val target = state.deleteTargetTypeInput.trim().ifBlank { "default" }
        if (typeName.isBlank()) {
            state = state.copy(message = "Укажи тип для удаления")
            return
        }
        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().deleteWindowsType(typeName, target) }
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        windowsTypes = response.types,
                        windowsServerTypes = response.types.map { it.name },
                        deleteTypeInput = "",
                        message = "Тип удален"
                    )
                    refreshSettingsFromServer(showErrors = false)
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun startServerEdit(server: ManagedServer) {
        state = state.copy(
            serverEditIp = server.ip,
            serverIpInput = server.ip,
            serverNameInput = server.name,
            serverTypeInput = server.type,
            serverTimeoutInput = (server.timeout ?: 30).toString(),
            message = "Режим редактирования: ${server.ip}"
        )
    }

    fun cancelServerEdit() {
        state = state.copy(
            serverEditIp = "",
            serverIpInput = "",
            serverNameInput = "",
            serverTypeInput = "",
            serverTimeoutInput = "30",
            message = "Редактирование сервера отменено"
        )
    }

    private fun normalizeServerType(raw: String): String? = when (raw.trim().lowercase()) {
        "rdp", "windows" -> "rdp"
        "ssh", "linux" -> "ssh"
        "ping" -> "ping"
        else -> null
    }

    fun saveServer() {
        val ip = state.serverIpInput.trim()
        val name = state.serverNameInput.trim()
        val type = normalizeServerType(state.serverTypeInput)
        val timeout = state.serverTimeoutInput.trim().toIntOrNull() ?: 30
        val isEdit = state.serverEditIp.isNotBlank()

        if (!isEdit && ip.isBlank()) {
            state = state.copy(message = "Введите IP сервера")
            return
        }
        if (name.isBlank()) {
            state = state.copy(message = "Введите имя сервера")
            return
        }
        if (type == null) {
            state = state.copy(message = "Тип сервера: rdp / ssh / ping")
            return
        }
        if (timeout < 1) {
            state = state.copy(message = "timeout должен быть >= 1")
            return
        }

        viewModelScope.launch {
            state = state.copy(isLoading = true)
            val result = if (isEdit) {
                runCatching {
                    currentApi().updateServer(
                        state.serverEditIp,
                        UpdateServerRequest(
                            name = name,
                            type = type,
                            timeout = timeout
                        )
                    )
                }
            } else {
                runCatching {
                    currentApi().addServer(
                        AddServerRequest(
                            ip = ip,
                            name = name,
                            type = type,
                            timeout = timeout,
                            enabled = true
                        )
                    )
                }
            }

            result
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        managedServers = response.items,
                        serverEditIp = "",
                        serverIpInput = "",
                        serverNameInput = "",
                        serverTypeInput = "",
                        serverTimeoutInput = "30",
                        message = if (isEdit) "Сервер обновлен" else "Сервер добавлен"
                    )
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun deleteServer(ip: String) {
        val normalizedIp = ip.trim()
        if (normalizedIp.isBlank()) return
        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().deleteServer(normalizedIp) }
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        managedServers = response.items,
                        message = "Сервер удален"
                    )
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun toggleServerMonitoring(ip: String, enabled: Boolean) {
        val normalizedIp = ip.trim()
        if (normalizedIp.isBlank()) return
        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().setServerEnabled(normalizedIp, ToggleServerEnabledRequest(enabled)) }
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        managedServers = response.items,
                        message = if (enabled) "Мониторинг включен" else "Мониторинг приостановлен"
                    )
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun updateMonitoringSettings() {
        val checkInterval = state.checkIntervalInput
        val timeout = state.timeoutInput
        val maxDowntime = state.maxDowntimeInput
        val windows2025Timeout = state.windows2025TimeoutInput
        val domainServersTimeout = state.domainServersTimeoutInput
        val adminServersTimeout = state.adminServersTimeoutInput
        val standardWindowsTimeout = state.standardWindowsTimeoutInput
        val linuxTimeout = state.linuxTimeoutInput
        val pingTimeout = state.pingTimeoutInput
        if (!hasAnyValue(
                checkInterval,
                timeout,
                maxDowntime,
                windows2025Timeout,
                domainServersTimeout,
                adminServersTimeout,
                standardWindowsTimeout,
                linuxTimeout,
                pingTimeout
            )) {
            state = state.copy(message = "Заполни хотя бы одно поле monitoring")
            return
        }

        val request = runCatching {
            SettingsMonitoringRequest(
                checkIntervalSec = parseOptionalInt(checkInterval, "check_interval_sec"),
                timeoutSec = parseOptionalInt(timeout, "timeout_sec"),
                maxDowntimeSec = parseOptionalInt(maxDowntime, "max_downtime_sec"),
                windows2025TimeoutSec = parseOptionalInt(windows2025Timeout, "windows_2025_timeout_sec"),
                domainServersTimeoutSec = parseOptionalInt(domainServersTimeout, "domain_servers_timeout_sec"),
                adminServersTimeoutSec = parseOptionalInt(adminServersTimeout, "admin_servers_timeout_sec"),
                standardWindowsTimeoutSec = parseOptionalInt(standardWindowsTimeout, "standard_windows_timeout_sec"),
                linuxTimeoutSec = parseOptionalInt(linuxTimeout, "linux_timeout_sec"),
                pingTimeoutSec = parseOptionalInt(pingTimeout, "ping_timeout_sec")
            )
        }.getOrElse {
            state = state.copy(message = it.message ?: "Ошибка в полях monitoring")
            return
        }

        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().updateMonitoringSettings(request) }
                .onSuccess {
                    state = state.copy(isLoading = false, message = "Настройки мониторинга обновлены")
                    refreshSettingsFromServer(showErrors = false)
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun updateBotSettings() {
        val telegramToken = state.telegramTokenInput
        val telegramChatId = state.telegramChatIdInput
        if (!hasAnyValue(telegramToken, telegramChatId) && state.telegramChatIds.isEmpty()) {
            state = state.copy(message = "Заполни хотя бы одно поле bot", messageSource = "bot_settings")
            return
        }

        val request = SettingsBotRequest(
            telegramBotToken = telegramToken.ifBlank { null },
            telegramChatId = telegramChatId.ifBlank { null },
            telegramChatIds = state.telegramChatIds
        )

        viewModelScope.launch {
            state = state.copy(isLoading = true, messageSource = "bot_settings")
            runCatching { currentApi().updateBotSettings(request) }
                .onSuccess {
                    state = state.copy(isLoading = false, message = "Настройки бота обновлены", messageSource = "bot_settings")
                    refreshSettingsFromServer(showErrors = false)
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error), messageSource = "bot_settings") }
        }
    }

    fun testBffConnection() {
        viewModelScope.launch {
            Log.i(TAG_SYNC, "testBffConnection started")
            state = state.copy(
                isLoading = true,
                isTestingBff = true,
                bffConnectionTestOk = null,
                message = "Проверяю связь с BFF…",
                messageSource = "bff_settings"
            )
            runCatching { currentApi().getControlStatus() }
                .onSuccess { result ->
                    val statusText = result.monitoringStatus
                        ?: if (result.monitoringActive == true) "active" else "unknown"
                    Log.i(
                        TAG_SYNC,
                        "testBffConnection success: status=$statusText, request_id=${result.requestId}"
                    )
                    state = state.copy(
                        isLoading = false,
                        isTestingBff = false,
                        bffConnectionTestOk = true,
                        message = "Связь с BFF установлена (monitoring=$statusText)",
                        messageSource = "bff_settings"
                    )
                }
                .onFailure { error ->
                    Log.e(TAG_SYNC, "testBffConnection failed: ${error.message}", error)
                    state = state.copy(
                        isLoading = false,
                        isTestingBff = false,
                        bffConnectionTestOk = false,
                        message = "Нет связи с BFF: ${formatNetworkError(error)}",
                        messageSource = "bff_settings"
                    )
                }
        }
    }

    fun testBotServerConnection() {
        viewModelScope.launch {
            Log.i(TAG_SYNC, "testBotServerConnection started")
            state = state.copy(
                isLoading = true,
                isTestingTelegramBot = true,
                botConnectionTestOk = null,
                message = "Проверяю связь с сервером бота…",
                messageSource = "bot_settings"
            )
            runCatching { currentApi().testTelegramBotConnection() }
                .onSuccess { result ->
                    Log.i(TAG_SYNC, "testBotServerConnection success: ok=${result.ok}, message=${result.message}")
                    state = state.copy(
                        isLoading = false,
                        isTestingTelegramBot = false,
                        botConnectionTestOk = result.ok,
                        message = result.message ?: if (result.ok) "Связь с сервером бота есть" else "Нет связи с сервером бота",
                        messageSource = "bot_settings"
                    )
                }
                .onFailure { error ->
                    Log.e(TAG_SYNC, "testBotServerConnection failed: ${error.message}", error)
                    state = state.copy(
                        isLoading = false,
                        isTestingTelegramBot = false,
                        botConnectionTestOk = false,
                        message = "Нет связи с сервером бота: ${formatNetworkError(error)}",
                        messageSource = "bot_settings"
                    )
                }
        }
    }

    fun updateMatrixBotSettings() {
        val homeserver = state.matrixHomeserverInput
        val accessToken = state.matrixAccessTokenInput
        val roomId = state.matrixRoomIdInput
        if (!hasAnyValue(homeserver, accessToken, roomId)) {
            state = state.copy(message = "Заполни хотя бы одно поле matrix-бота", messageSource = "matrix_bot_settings")
            return
        }

        // Маскированный токен начинается с "matrix:***" или "********" — не отправлять обратно.
        val rawAccessToken = accessToken.takeIf { it.isNotBlank() && !it.endsWith("***") && it != "********" }

        val request = SettingsMatrixBotRequest(
            matrixHomeserver = homeserver.ifBlank { null },
            matrixAccessToken = rawAccessToken,
            matrixRoomId = roomId.ifBlank { null }
        )

        viewModelScope.launch {
            state = state.copy(isLoading = true, messageSource = "matrix_bot_settings")
            runCatching { currentApi().updateMatrixBotSettings(request) }
                .onSuccess { response ->
                    val data = response.settings
                    state = state.copy(
                        isLoading = false,
                        message = "Настройки matrix-бота обновлены",
                        messageSource = "matrix_bot_settings",
                        matrixHomeserverInput = data?.matrixHomeserver ?: state.matrixHomeserverInput,
                        matrixRoomIdInput = data?.matrixRoomId ?: state.matrixRoomIdInput,
                        matrixAccessTokenInput = data?.maskedAccessToken ?: state.matrixAccessTokenInput
                    )
                }
                .onFailure { error ->
                    state = state.copy(
                        isLoading = false,
                        message = formatNetworkError(error),
                        messageSource = "matrix_bot_settings"
                    )
                }
        }
    }

    fun testMatrixBotServerConnection() {
        viewModelScope.launch {
            Log.i(TAG_SYNC, "testMatrixBotServerConnection started")
            state = state.copy(
                isLoading = true,
                isTestingMatrixBot = true,
                matrixBotConnectionTestOk = null,
                message = "Проверяю связь с сервером бота…",
                messageSource = "matrix_bot_settings"
            )
            runCatching { currentApi().testMatrixBotConnection() }
                .onSuccess { result ->
                    Log.i(TAG_SYNC, "testMatrixBotServerConnection success: ok=${result.ok}, message=${result.message}")
                    state = state.copy(
                        isLoading = false,
                        isTestingMatrixBot = false,
                        matrixBotConnectionTestOk = result.ok,
                        message = result.message ?: if (result.ok) "Связь с сервером бота есть" else "Нет связи с сервером бота",
                        messageSource = "matrix_bot_settings"
                    )
                }
                .onFailure { error ->
                    Log.e(TAG_SYNC, "testMatrixBotServerConnection failed: ${error.message}", error)
                    state = state.copy(
                        isLoading = false,
                        isTestingMatrixBot = false,
                        matrixBotConnectionTestOk = false,
                        message = "Нет связи с сервером бота: ${formatNetworkError(error)}",
                        messageSource = "matrix_bot_settings"
                    )
                }
        }
    }

    fun updateTimeSettings() {
        val quietStart = state.quietStartInput
        val quietEnd = state.quietEndInput
        val metricsCollectionTime = state.metricsTimeInput
        if (!hasAnyValue(quietStart, quietEnd, metricsCollectionTime)) {
            state = state.copy(message = "Заполни хотя бы одно поле time")
            return
        }

        val request = SettingsTimeRequest(
            quietStart = quietStart.ifBlank { null },
            quietEnd = quietEnd.ifBlank { null },
            metricsCollectionTime = metricsCollectionTime.ifBlank { null }
        )

        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().updateTimeSettings(request) }
                .onSuccess {
                    state = state.copy(isLoading = false, message = "Временные настройки обновлены")
                    refreshSettingsFromServer(showErrors = false)
                    rescheduleBackgroundWorkers()
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    fun updateAuthSettings() {
        val authMode = state.authModeInput
        val sshUsername = state.sshUsernameInput
        val sshKeyPath = state.sshKeyPathInput
        val sshPort = state.sshPortInput
        val windowsUsername = state.windowsUsernameInput
        val sshPassword = state.sshPasswordInput
        val windowsPassword = state.windowsPasswordInput

        if (!hasAnyValue(authMode, sshUsername, sshKeyPath, sshPort, windowsUsername, sshPassword, windowsPassword)) {
            state = state.copy(message = "Заполни хотя бы одно поле auth")
            return
        }

        val request = runCatching {
            SettingsAuthRequest(
                authMode = authMode.ifBlank { null },
                sshUsername = sshUsername.ifBlank { null },
                sshPort = parseOptionalInt(sshPort, "ssh_port"),
                sshKeyPath = state.sshKeyPathInput.ifBlank { null },
                windowsUsername = windowsUsername.ifBlank { null },
                sshPassword = sshPassword.ifBlank { null },
                windowsPassword = windowsPassword.ifBlank { null }
            )
        }.getOrElse {
            state = state.copy(message = it.message ?: "Ошибка в полях auth")
            return
        }

        viewModelScope.launch {
            state = state.copy(isLoading = true)
            runCatching { currentApi().updateAuthSettings(request) }
                .onSuccess {
                    state = state.copy(isLoading = false, message = "Auth-настройки обновлены")
                    refreshSettingsFromServer(showErrors = false)
                }
                .onFailure { error -> state = state.copy(isLoading = false, message = formatNetworkError(error)) }
        }
    }

    /** Подтягивает текущий логин веб-интерфейса и признак заданного пароля. */
    // --- Многопользовательский режим ---------------------------------------
    // Устройство опознаётся сервером по device_id токена: пока телефон не
    // привязан к пользователю, действуют общесистемные настройки, и /v1/me
    // возвращает user = null.

    fun loadMeSettings() {
        // device_id показываем всегда — он нужен администратору, чтобы
        // привязать устройство, даже если запрос /v1/me не прошёл.
        if (state.deviceId.isBlank()) {
            state = state.copy(deviceId = preferences.deviceId)
        }
        val effectiveToken = normalizeToken(state.token.ifBlank { preferences.apiToken })
        if (effectiveToken.isBlank()) return
        viewModelScope.launch {
            val response = withContext(Dispatchers.IO) {
                runCatching { currentApi().getMe() }.getOrNull()
            } ?: return@launch
            state = state.copy(
                currentUser = response.user,
                deviceId = preferences.deviceId,
                alertLevelOptions = response.catalog?.alertLevels ?: state.alertLevelOptions,
                alertCategoryOptions = response.catalog?.alertCategories
                    ?: state.alertCategoryOptions
            )
        }
    }

    private fun applyMyNotifications(request: MeNotificationsRequest, successMessage: String) {
        if (state.currentUser == null) {
            state = state.copy(
                message = "Это устройство не привязано к пользователю — привяжите его ниже",
                messageSource = "my_notifications"
            )
            return
        }
        viewModelScope.launch {
            state = state.copy(isLoading = true, messageSource = "my_notifications")
            runCatching { currentApi().updateMyNotifications(request) }
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        currentUser = response.user ?: state.currentUser,
                        message = successMessage,
                        messageSource = "my_notifications"
                    )
                }
                .onFailure { error ->
                    state = state.copy(
                        isLoading = false,
                        message = formatNetworkError(error),
                        messageSource = "my_notifications"
                    )
                }
        }
    }

    fun setMyReportsEnabled(enabled: Boolean) {
        applyMyNotifications(
            MeNotificationsRequest(reportsEnabled = enabled),
            if (enabled) "Отчёт будет приходить" else "Отчёт отключён"
        )
    }

    fun setMyAlertsEnabled(enabled: Boolean) {
        applyMyNotifications(
            MeNotificationsRequest(alertsEnabled = enabled),
            if (enabled) "Оповещения включены" else "Оповещения отключены"
        )
    }

    fun setMyQuietHoursEnabled(enabled: Boolean) {
        applyMyNotifications(
            MeNotificationsRequest(quietHoursEnabled = enabled),
            if (enabled) "Тихие часы включены" else "Тихие часы выключены"
        )
    }

    fun setMyQuietHours(start: Int, end: Int) {
        val normalizedStart = ((start % 24) + 24) % 24
        val normalizedEnd = ((end % 24) + 24) % 24
        applyMyNotifications(
            MeNotificationsRequest(quietStart = normalizedStart, quietEnd = normalizedEnd),
            "Тихие часы: %02d:00-%02d:00".format(normalizedStart, normalizedEnd)
        )
    }

    fun toggleMyAlertLevel(level: String) {
        val userPrefs = state.currentUser?.preferences ?: return
        val selected = userPrefs.alertLevels.toMutableSet()
        if (level in selected) selected.remove(level) else selected.add(level)
        // Сохраняем порядок справочника сервера, а не порядок нажатий.
        val ordered = state.alertLevelOptions.filter { it in selected }
        applyMyNotifications(
            MeNotificationsRequest(alertLevels = ordered),
            "Уровни оповещений обновлены"
        )
    }

    fun toggleMyAlertCategory(category: String) {
        val userPrefs = state.currentUser?.preferences ?: return
        val selected = userPrefs.alertCategories.toMutableSet()
        if (category in selected) selected.remove(category) else selected.add(category)
        val ordered = state.alertCategoryOptions.map { it.id }.filter { it in selected }
        applyMyNotifications(
            MeNotificationsRequest(alertCategories = ordered),
            "Категории оповещений обновлены"
        )
    }

    fun setAllMyAlertCategories(selectAll: Boolean) {
        val ordered = if (selectAll) state.alertCategoryOptions.map { it.id } else emptyList()
        applyMyNotifications(
            MeNotificationsRequest(alertCategories = ordered),
            if (selectAll) "Выбраны все категории" else "Категории очищены"
        )
    }

    fun loadRegistryUsers() {
        viewModelScope.launch {
            state = state.copy(isLoading = true, messageSource = "my_notifications")
            runCatching { currentApi().getUsers() }
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        registryUsers = response.users,
                        message = "Пользователей в реестре: ${response.users.size}",
                        messageSource = "my_notifications"
                    )
                }
                .onFailure { error ->
                    state = state.copy(
                        isLoading = false,
                        registryUsers = emptyList(),
                        message = formatNetworkError(error),
                        messageSource = "my_notifications"
                    )
                }
        }
    }

    // Привязка ЭТОГО устройства: ref — device_id, тот же, что уходит при
    // обмене токена, поэтому сервер сразу начинает отдавать персональные
    // настройки владельца.
    fun linkThisDeviceTo(userId: Int) {
        val deviceId = preferences.deviceId
        viewModelScope.launch {
            state = state.copy(isLoading = true, messageSource = "my_notifications")
            runCatching {
                currentApi().linkUserChannel(
                    userId,
                    LinkChannelRequest(
                        type = "mobile",
                        ref = deviceId,
                        title = "Android ${android.os.Build.MODEL.orEmpty()}".trim()
                    )
                )
            }
                .onSuccess { response ->
                    state = state.copy(
                        isLoading = false,
                        currentUser = response.user ?: state.currentUser,
                        message = "Устройство привязано к «${response.user?.displayName.orEmpty()}»",
                        messageSource = "my_notifications"
                    )
                    loadMeSettings()
                    refreshSettingsFromServer()
                }
                .onFailure { error ->
                    state = state.copy(
                        isLoading = false,
                        message = formatNetworkError(error),
                        messageSource = "my_notifications"
                    )
                }
        }
    }

    // Заводит нового пользователя прямо с устройства и сразу привязывает его
    // — симметрично кнопке «Привязать этот чат» в Telegram-боте.
    fun createUserForThisDevice(displayName: String) {
        val name = displayName.trim()
        if (name.isBlank()) {
            state = state.copy(
                message = "Укажите имя пользователя",
                messageSource = "my_notifications"
            )
            return
        }
        val username = "android_" + preferences.deviceId.take(8)
        viewModelScope.launch {
            state = state.copy(isLoading = true, messageSource = "my_notifications")
            val created = runCatching {
                currentApi().createUser(CreateUserRequest(username = username, displayName = name))
            }
            created
                .onSuccess { response ->
                    val userId = response.user?.id ?: 0
                    state = state.copy(isLoading = false)
                    if (userId > 0) {
                        linkThisDeviceTo(userId)
                    } else {
                        state = state.copy(
                            message = "Сервер не вернул созданного пользователя",
                            messageSource = "my_notifications"
                        )
                    }
                }
                .onFailure { error ->
                    state = state.copy(
                        isLoading = false,
                        message = formatNetworkError(error),
                        messageSource = "my_notifications"
                    )
                }
        }
    }

    fun loadWebAuthSettings() {
        val effectiveToken = normalizeToken(state.token.ifBlank { preferences.apiToken })
        if (effectiveToken.isBlank()) return
        viewModelScope.launch {
            val response = withContext(Dispatchers.IO) {
                runCatching { currentApi().getWebAuthSettings() }.getOrNull()
            } ?: return@launch
            val login = response.settings?.login ?: response.login ?: ""
            val passwordSet = response.settings?.passwordSet ?: response.passwordSet ?: false
            state = state.copy(
                // Не затираем то, что админ уже печатает в поле.
                webAuthLoginInput = if (state.webAuthLoginInput.isBlank()) login else state.webAuthLoginInput,
                webAuthPasswordSet = passwordSet
            )
        }
    }

    fun updateWebAuthSettings() {
        val login = state.webAuthLoginInput.trim()
        val password = state.webAuthPasswordInput
        // Пустой пароль при уже заданном — оставляем прежний (null = не менять).
        // Пустой пароль при незаданном — отправляем "" (проверка отключена).
        val passwordPayload: String? = when {
            password.isNotBlank() -> password
            state.webAuthPasswordSet -> null
            else -> ""
        }
        val request = SettingsWebAuthRequest(login = login, password = passwordPayload)

        viewModelScope.launch {
            state = state.copy(isLoading = true, messageSource = "web_auth")
            runCatching { currentApi().updateWebAuthSettings(request) }
                .onSuccess { response ->
                    val passwordSet = response.settings?.passwordSet ?: response.passwordSet ?: false
                    state = state.copy(
                        isLoading = false,
                        webAuthPasswordInput = "",
                        webAuthPasswordSet = passwordSet,
                        message = "Логин и пароль веб-интерфейса сохранены",
                        messageSource = "web_auth"
                    )
                }
                .onFailure { error ->
                    state = state.copy(
                        isLoading = false,
                        message = formatNetworkError(error),
                        messageSource = "web_auth"
                    )
                }
        }
    }

    private fun rescheduleBackgroundWorkers() {
        val notificationsEnabled = state.morningReportNotificationsEnabled && state.token.isNotBlank()
        // При старте приложения metricsTimeInput ещё пуст (настройки с сервера
        // не загружены) — не затираем ранее синхронизированное время дефолтом,
        // а берём сохранённое в prefs (его дефолт и так "08:30").
        val scheduleTime = state.metricsTimeInput.ifBlank { preferences.morningReportScheduleTime }

        MorningReportWorker.schedule(
            context = appContext,
            timeRaw = scheduleTime,
            enabled = notificationsEnabled
        )
        ServerDownAlertWorker.schedule(
            context = appContext,
            enabled = notificationsEnabled
        )
    }

    @Suppress("UNCHECKED_CAST")
    class Factory(
        private val context: Context,
        private val preferences: AppPreferences
    ) : ViewModelProvider.Factory {
        override fun <T : ViewModel> create(modelClass: Class<T>): T {
            return MainViewModel(context.applicationContext, preferences) as T
        }
    }
}

private data class SyncResults(
    val monitoring: Result<ru.monitoring.mobile.api.SettingsMonitoringResponse>,
    val bot: Result<ru.monitoring.mobile.api.SettingsBotResponse>,
    val time: Result<ru.monitoring.mobile.api.SettingsTimeResponse>,
    val auth: Result<ru.monitoring.mobile.api.SettingsAuthResponse>
)

data class MainUiState(
    val token: String = "",
    val baseUrlInput: String = "https://api.202020.ru:8443/",
    val webInterfaceUrlInput: String = "http://192.168.20.2:5000",
    val webAuthLoginInput: String = "",
    val webAuthPasswordInput: String = "",
    val webAuthPasswordSet: Boolean = false,
    val isWebAuthPasswordVisible: Boolean = false,
    val isApiTokenVisible: Boolean = false,
    val isTelegramTokenVisible: Boolean = false,
    val isSshPasswordVisible: Boolean = false,
    val isWindowsPasswordVisible: Boolean = false,
    val isLoading: Boolean = false,
    val isTestingTelegramBot: Boolean = false,
    val isTestingMatrixBot: Boolean = false,
    val isTestingBff: Boolean = false,
    val botConnectionTestOk: Boolean? = null,
    val matrixBotConnectionTestOk: Boolean? = null,
    val bffConnectionTestOk: Boolean? = null,
    val isSyncInProgress: Boolean = false,
    val syncProgress: Float = 0f,
    val isServerBatchCheckInProgress: Boolean = false,
    val serverBatchCheckProgress: Float = 0f,
    val serverBatchCheckCurrentServer: String = "",
    val summaryText: String = "Статус не запрошен",
    val isDataSynchronized: Boolean = false,
    val lastSyncTime: String = "",
    val extensionMenuOptions: List<MenuOption> = emptyList(),
    val extensionMenuAction: String = "",
    val extensionSettingsMenuOptions: List<MenuOption> = emptyList(),
    val extensionSettingsMenuAction: String = "",
    val zfsHostMenuOptions: List<MenuOption> = emptyList(),
    val backupProxmoxSummary: String = "",
    val backupDatabasesSummary: String = "",
    val backupStockLoadsSummary: String = "",
    val supplierStockSummary: String = "",
    val backupMailSummary: String = "",
    val mailBackupLastVolume: String = "",
    val zfsSummary: String = "",
    val zfsPoolFreeSpaceSummary: String = "",
    val snapshotTransferSummary: String = "",
    val backupNasTransferSummary: String = "",
    val backupConfigConsoleSummary: String = "",
    val tlsCertSummary: String = "",
    val idsCertSummary: String = "",
    val backupProxmoxHasProblemItems: Boolean = false,
    val backupDatabasesHasProblemItems: Boolean = false,
    val backupStockLoadsHasProblemItems: Boolean = false,
    val supplierStockHasProblemItems: Boolean = false,
    val backupMailHasProblemItems: Boolean = false,
    val zfsHasProblemItems: Boolean = false,
    val zfsPoolFreeSpaceHasProblemItems: Boolean = false,
    val snapshotTransferHasProblemItems: Boolean = false,
    val backupNasTransferHasProblemItems: Boolean = false,
    val backupConfigConsoleHasProblemItems: Boolean = false,
    val tlsCertHasProblemItems: Boolean = false,
    val idsCertHasProblemItems: Boolean = false,
    val mailBackupHistoryTitle: String = "",
    val mailBackupHistoryItems: List<MailBackupHistoryItem> = emptyList(),
    val zfsStatusMessage: String = "",
    val servers: List<ServerAvailability> = emptyList(),
    val message: String = "",
    val messageSource: String = "global",
    val availabilityServerMessageTarget: String = "",
    val checkIntervalInput: String = "",
    val timeoutInput: String = "",
    val maxDowntimeInput: String = "",
    val windows2025TimeoutInput: String = "",
    val domainServersTimeoutInput: String = "",
    val adminServersTimeoutInput: String = "",
    val standardWindowsTimeoutInput: String = "",
    val linuxTimeoutInput: String = "",
    val pingTimeoutInput: String = "",
    val telegramTokenInput: String = "",
    val telegramChatIdInput: String = "",
    val telegramChatIds: List<String> = emptyList(),
    val newTelegramChatIdInput: String = "",
    val matrixHomeserverInput: String = "",
    val matrixAccessTokenInput: String = "",
    val matrixRoomIdInput: String = "",
    val isMatrixAccessTokenVisible: Boolean = false,
    val quietStartInput: String = "",
    val quietEndInput: String = "",
    val metricsTimeInput: String = "",
    val authModeInput: String = "",
    val sshUsernameInput: String = "",
    val sshKeyPathInput: String = "",
    val sshPortInput: String = "",
    val windowsUsernameInput: String = "",
    val sshPasswordInput: String = "",
    val windowsPasswordInput: String = "",
    val windowsCredentials: List<WindowsCredential> = emptyList(),
    val windowsServerTypes: List<String> = emptyList(),
    val windowsTypes: List<WindowsTypeItem> = emptyList(),
    val windowsCredUsernameInput: String = "",
    val windowsCredPasswordInput: String = "",
    val windowsCredServerTypeInput: String = "",
    val windowsCredPriorityInput: String = "0",
    val createWindowsTypeInput: String = "",
    val renameOldTypeInput: String = "",
    val renameNewTypeInput: String = "",
    val mergeSourceTypeInput: String = "",
    val mergeTargetTypeInput: String = "",
    val deleteTypeInput: String = "",
    val deleteTargetTypeInput: String = "default",
    val managedServers: List<ManagedServer> = emptyList(),
    val extensions: List<ExtensionItem> = emptyList(),
    val reportExtensionOptions: List<ReportExtensionOption> = emptyList(),
    // Многопользовательский режим: кто владеет этим устройством и его
    // персональные настройки доставки (null — устройство ни к кому не
    // привязано, работают общесистемные настройки).
    val currentUser: RegistryUser? = null,
    val alertLevelOptions: List<String> = emptyList(),
    val alertCategoryOptions: List<AlertCategoryOption> = emptyList(),
    val registryUsers: List<RegistryUser> = emptyList(),
    // device_id этого устройства — по нему сервер опознаёт владельца токена.
    val deviceId: String = "",
    val reportSettingsScope: String = "",
    val reportSettingsOwner: RegistryUser? = null,
    val serverEditIp: String = "",
    val serverIpInput: String = "",
    val serverNameInput: String = "",
    val serverTypeInput: String = "",
    val serverTimeoutInput: String = "30",
    val themeMode: String = "dark",
    val morningReportNotificationsEnabled: Boolean = true,
    val morningReportText: String = "",
    val morningReportPayload: MorningReportPayload? = null,
    val morningReportReceivedAt: String = "",
    val morningReportUnread: Boolean = false,
    val projectVersion: String = "",
    val installedVersion: String = "",
    val isUpdateRequired: Boolean = false,
    val serverVersion: String = "",
    val serverCapabilities: Set<String> = emptySet(),
    val minSupportedVersion: String = "",
    val latestVersion: String = "",
    val apkDownloadUrl: String = "",
    val updateMessage: String = "",
    val updateBranch: String = "",
    val availableUpdateBranches: List<UpdateBranchOption> = emptyList(),
    val isCheckingForUpdate: Boolean = false,
    val updateCheckMessage: String = "",
    val updateAvailable: Boolean = false,
    val monitoringStatusText: String = "Неизвестно",
    val routeHistory: String? = null,
    val routeHistoryCursor: String? = null,
    val tunnelActions: Map<String, String> = emptyMap(),
    val channelReport: String? = null,
    val silentStatusText: String = "Неизвестно",
    val bffCertificateStatusText: String = "⚪ TLS: не проверен",
    val bffCertificateWarningText: String = "",
    val loadedTileIds: Set<String> = emptySet(),
    val loadingTileIds: Set<String> = emptySet(),
    val allDataLoaded: Boolean = false,
    val proxmoxHostBackupsHost: String = "",
    val proxmoxHostBackupsText: String = "",
    val isProxmoxHostBackupsLoading: Boolean = false
)

data class UpdateBranchOption(
    val name: String,
    val title: String,
    val latestVersion: String,
    val apkDownloadUrl: String
)

data class MailBackupHistoryItem(
    val statusIcon: String,
    val size: String,
    val path: String,
    val relativeTime: String
)

private data class MailBackupHistory(
    val title: String,
    val items: List<MailBackupHistoryItem>
)
