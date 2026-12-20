package ru.monitoring.mobile

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.launch
import ru.monitoring.mobile.api.ObjectSettingsPage

@Composable
internal fun ObjectSettingsPanel(request: suspend (String) -> ObjectSettingsPage) {
    var open by remember { mutableStateOf(false) }
    OutlinedButton(onClick = { open = true }, modifier = Modifier.fillMaxWidth()) {
        Text("Серверы и поставщики")
    }
    if (!open) return
    val scope = rememberCoroutineScope()
    val scroll = rememberScrollState()
    var page by remember { mutableStateOf<ObjectSettingsPage?>(null) }
    var busy by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf(false) }
    var value by remember { mutableStateOf("") }
    fun send(action: String) {
        if (busy) return
        busy = true
        error = false
        scope.launch {
            try {
                page = request(action)
                value = ""
                scroll.scrollTo(0)
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                error = true
            } finally {
                busy = false
            }
        }
    }
    LaunchedEffect(Unit) { send("") }
    Dialog(onDismissRequest = { open = false }) {
        Surface(shape = MaterialTheme.shapes.large) {
            Column(Modifier.fillMaxWidth().padding(16.dp)) {
                TextButton(onClick = { open = false }) { Text("Закрыть и продолжить позже") }
                if (busy) LinearProgressIndicator(Modifier.fillMaxWidth())
                if (error) {
                    Text("Проверьте соединение и права администратора.")
                    Button(onClick = { send("") }) { Text("Загрузить текущий шаг") }
                }
                Column(Modifier.weight(1f, fill = false).verticalScroll(scroll)) {
                    page?.let { p ->
                        Text(p.text)
                        if (p.input.isNotBlank()) {
                            OutlinedTextField(value, { value = it }, singleLine = true,
                                label = { Text("Введите значение") }, enabled = !busy)
                            Button(onClick = { send(p.input + " " + value.trim()) },
                                enabled = !busy && value.isNotBlank()) { Text("Далее") }
                        }
                        p.buttons.forEach { option ->
                            OutlinedButton(onClick = { send(option.action.orEmpty()) },
                                enabled = !busy, modifier = Modifier.fillMaxWidth()) {
                                Text(option.label.orEmpty())
                            }
                        }
                    }
                }
            }
        }
    }
}
