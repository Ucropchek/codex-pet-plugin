"""Modular TTS engine: ChatGPT (OpenAI) voices, future custom voices, and WinRT/SAPI fallback."""
import base64
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import urllib.request
import ctypes

OPENAI_VOICES = ("alloy", "ash", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer")


_SQL_WORDS = {
    "select": "Выбрать", "from": "из таблицы", "where": "при условии",
    "order by": "Отсортировать по", "desc": "по убыванию", "asc": "по возрастанию",
    "group by": "Сгруппировать по", "insert into": "Добавить запись в таблицу",
    "values": "со значениями", "limit": "ограничить количество строк до",
    "and": "и", "or": "или", "as": "под именем",
}
_OPERATORS = {">=": "больше или равно", "<=": "меньше или равно", "==": "равно",
              "!=": "не равно", "<>": "не равно", ">": "больше", "<": "меньше",
              "+=": "увеличить на", "->": "стрелка", "=>": "стрелка"}
_TOKENS = re.compile(r"""('[^']*(?:''[^']*)*'|"[^"]*"|--.*|//.*|\border\s+by\b|\bgroup\s+by\b|\binsert\s+into\b|\w+|>=|<=|==|!=|<>|\+=|->|=>|[<>=])""", re.I)


_JAVA_WORDS = {
    "import": "импортировать", "package": "пакет", "public": "публичный",
    "private": "закрытый", "protected": "защищённый", "static": "статический",
    "final": "финальный", "void": "без возвращаемого значения", "class": "класс",
    "record": "запись", "enum": "перечисление", "interface": "интерфейс",
    "extends": "расширяет", "implements": "реализует", "super": "супер",
    "new": "создать", "return": "вернуть", "throw": "выбросить исключение",
    "throws": "может выбросить", "try": "попытаться", "catch": "перехватить",
    "finally": "в любом случае", "if": "если", "else": "иначе", "switch": "выбор по",
    "case": "вариант", "default": "по умолчанию", "while": "пока", "do": "выполнить",
    "for": "цикл", "break": "выйти из цикла или выбора", "continue": "к следующей итерации",
    "int": "целое", "String": "строка", "boolean": "логическое значение",
    "true": "истина", "false": "ложь", "null": "нулевая ссылка",
    "instanceof": "является экземпляром", "this": "текущий объект",
}
_JAVA_SIGNS = {**_OPERATORS, "=": "присвоить", "++": "увеличить на один",
    "--": "уменьшить на один", "::": "ссылка на метод", "->": "переходит в",
    "&&": "и", "||": "или", "!": "не", "+": "плюс", "-": "минус",
    "*": "умножить на", "/": "разделить на", "%": "остаток от деления",
    "-=": "уменьшить на", "?": "если истина", ":": "иначе", "[]": "массив",
    "{": "начало блока", "}": "конец блока", "(": "", ")": "", ";": "", ",": ",",
    ".": "точка", "[": "по индексу", "]": ""}
_JAVA_TOKENS = re.compile(r"""//[^\n]*|/\*[\s\S]*?(?:\*/|$)|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\w+|"""
                          + "|".join(map(re.escape, sorted(_JAVA_SIGNS, key=len, reverse=True)))
                          + r"|[^\s]")

def java_for_speech(source):
    # Mark type arguments separately from comparisons, including nested types.
    generic = re.compile(r"\b([A-Z]\w*)<([\w\s,.?\uE000\uE001]*?)>")
    def types(match):
        return match[1] + "\uE000" + match[2] + "\uE001"
    lines = []
    for line in source.splitlines():
        # Keep literals and comments intact while recognizing type arguments.
        parts = re.split(r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|//.*)""", line)
        for i in range(0, len(parts), 2):
            while generic.search(parts[i]):
                parts[i] = generic.sub(types, parts[i])
        lines.append("".join(parts))
    output = []
    for line in "\n".join(lines).splitlines():
        tokens = _JAVA_TOKENS.findall(line)
        words = []
        for token in tokens:
            if token.startswith("//"):
                words.append("Комментарий: " + token[2:].strip())
            elif token == "\uE000":
                words.append("с параметром типа")
            elif token == "\uE001":
                continue
            elif token == ":" and "for" in tokens and "?" not in tokens:
                words.append("из")
            elif token == "->":
                words.append("тогда" if "case" in tokens or "default" in tokens else "лямбда возвращает")
            else:
                words.append(_JAVA_WORDS.get(token, _JAVA_SIGNS.get(token, token)))
        output.append(" ".join(filter(None, words)).replace(" ,", ","))
    return "\n".join(output)


def code_for_speech(source, language):
    if language.casefold() == "java":
        return java_for_speech(source)
    sql = language.casefold() in {"sql", "postgresql", "mysql", "sqlite", "tsql"}
    def describe(match):
        token = match[0]
        if token.startswith(("//", "--")):
            return "Комментарий: " + token[2:].strip()
        if token.startswith(('"', "'")):
            return token
        if token == "=":
            return " равно " if sql else " присвоить "
        if token in _OPERATORS:
            return " " + _OPERATORS[token] + " "
        if sql:
            return _SQL_WORDS.get(" ".join(token.lower().split()), token)
        return token
    return "\n".join(" ".join(_TOKENS.sub(describe, line).split()).rstrip(";")
                     for line in source.splitlines())


def strip_markdown_for_speech(text: str) -> str:
    parts = re.split(r"(?ms)^ {0,3}```([^\n]*)\n(.*?)^ {0,3}```[ \t]*(?:\n|$)", text)
    spoken = []
    for index in range(0, len(parts), 3):
        prose = re.sub(r"`([^`]+)`|[#*_~>•]+", lambda match: match[1] or " ", parts[index])
        spoken.append(" ".join(prose.split()))
        if index + 1 == len(parts):
            break
        language, source = parts[index + 1:index + 3]
        if language.strip().casefold() == "mermaid":
            source = mermaid_for_speech(source)
        else:
            source = code_for_speech(source, language.strip())
        spoken.extend(line + ("" if line.endswith((".", "!", "?", "…")) else ".")
                      for raw in source.splitlines() if (line := raw.strip()))
    return "\n".join(filter(None, spoken))


def mermaid_for_speech(source: str) -> str:
    lines = [line.strip() for line in source.splitlines() if line.strip()]
    if not lines or not re.match(r"^(flowchart|graph)\b", lines[0], re.I):
        return source
    node = re.compile(r'\b([\w-]+)\s*[\[({]+"?([^"\]})]+)"?[\]})]+')
    names = {match[1]: re.sub(r"<br\s*/?>", " ", match[2], flags=re.I)
             for match in node.finditer(source)}
    spoken = ["Блок-схема"]
    previous_target = None
    for line in lines[1:]:
        if line.startswith(("%%", "classDef ", "class ", "style ", "linkStyle ")):
            continue
        plain = node.sub(lambda match: match[1], line)
        steps = re.split(r"\s*(?:-->|==>|-\.->)\s*", plain)
        if len(steps) > 1:
            for left, right in zip(steps, steps[1:]):
                edge = re.match(r"\|([^|]+)\|\s*(.*)", right)
                target = edge[2] if edge else right
                origin = re.sub(r"^\|[^|]+\|\s*", "", left)
                caption = ", " + edge[1].strip('"') if edge else ""
                if origin != previous_target:
                    spoken.append(names.get(origin, origin))
                transition = caption.lstrip(", ") + ". " if caption else ""
                spoken.append(transition + "Далее: " + names.get(target, target))
                previous_target = target
        elif line != plain:
            spoken.extend(names[match[1]] for match in node.finditer(line))
    return "\n".join(spoken) if len(spoken) > 1 else source


class Speaker:
    def __init__(self, base_dir: Path, settings: dict):
        self.base_dir = base_dir
        self.voices_dir = base_dir / "voices"
        self.voices_dir.mkdir(exist_ok=True)
        self.settings = settings
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self.speaking = False

    def available_custom_voices(self) -> list[str]:
        """Ищет подгруженные пользователем голоса (.onnx / .pt / .wav) в папке voices/."""
        found = []
        for ext in ("*.onnx", "*.pth", "*.wav"):
            found.extend(p.stem for p in self.voices_dir.glob(ext))
        return sorted(set(found))

    def stop(self) -> None:
        with self._lock:
            self._cancel.set()
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
            self._proc = None
            ctypes.windll.winmm.mciSendStringW(f"close tts_{id(self._cancel)}", None, 0, None)
            self.speaking = False

    def speak_async(self, raw_text: str, on_done=None, on_error=None) -> None:
        self.stop()
        clean = strip_markdown_for_speech(raw_text)
        if not clean:
            if on_done:
                on_done()
            return

        cancel = self._cancel = threading.Event()
        self.speaking = True

        def worker():
            try:
                if self.settings.get("speech_mode", "pet") == "pet":
                    self._speak_pet(clean, cancel)
                    return
                provider = self.settings.get("tts_provider", "auto")
                voice = self.settings.get("tts_voice", "onyx")
                api_key = self.settings.get("openai_api_key") or os.environ.get("OPENAI_API_KEY")

                if provider == "custom" or (provider == "auto" and voice in self.available_custom_voices()):
                    if self._speak_custom(clean, voice, cancel):
                        return
                if provider in ("openai", "auto") and api_key:
                    if self._speak_openai(clean, voice if voice in OPENAI_VOICES else "onyx", api_key, cancel):
                        return
                self._speak_windows_fallback(clean, cancel)
            except (OSError, ValueError, http.client.HTTPException) as exc:
                if on_error and not cancel.is_set():
                    on_error(str(exc))
            finally:
                if self._cancel is cancel and not cancel.is_set():
                    self.speaking = False
                    if on_done:
                        on_done()

        threading.Thread(target=worker, daemon=True).start()

    def _speak_pet(self, text, cancel):
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        tokens = json.loads((home / "auth.json").read_text("utf8")).get("tokens") or {}
        if not tokens.get("access_token"):
            raise ValueError("Для голоса питомца требуется вход в ChatGPT.")
        headers = {"Authorization": "Bearer " + tokens["access_token"],
                   "Content-Type": "application/json", "Accept": "audio/*"}
        if tokens.get("account_id"):
            headers["ChatGPT-Account-Id"] = tokens["account_id"]
        # Match desktop read-aloud: the signed-in service resolves its current voice.
        def fetch(chunk, index, folder):
            if cancel.is_set():
                return None
            conn = http.client.HTTPSConnection("chatgpt.com", timeout=25)
            try:
                conn.request("POST", "/backend-api/read-aloud/synthesize",
                             json.dumps({"text": chunk}).encode(), headers)
                response = conn.getresponse()
                if response.status != 200:
                    raise ValueError(f"Сервис чтения ChatGPT вернул HTTP {response.status}.")
                kind = response.getheader("Content-Type", "").split(";")[0]
                ext = {"audio/aac": ".aac", "audio/mp4": ".m4a", "audio/wav": ".wav",
                       "audio/mpeg": ".mp3", "application/octet-stream": ".mp3"}.get(kind)
                if not ext:
                    raise ValueError("Неизвестный формат ответа сервиса чтения.")
                path = Path(folder) / (str(index) + ext)
                with path.open("wb") as out:
                    while not cancel.is_set() and (data := response.read(65536)):
                        out.write(data)
            finally:
                conn.close()
            return path

        # Start the decoder and synthesis together. Keep at most one chunk ahead.
        script = """
Add-Type -AssemblyName PresentationCore
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
$p = New-Object Windows.Media.MediaPlayer
$p.add_MediaEnded({$frame.Continue = $false})
$p.add_MediaFailed({$script:failed = $true; $frame.Continue = $false})
while ($path = [Console]::ReadLine()) {
    $frame = New-Object Windows.Threading.DispatcherFrame
    $p.Open([uri]$path)
    $p.Play()
    [Windows.Threading.Dispatcher]::PushFrame($frame)
    $p.Close()
    if ($script:failed) {exit 1}
    [Console]::WriteLine('done')
}
"""
        with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=1) as pool:
            chunks = enumerate(self._pet_chunks(text))
            def ahead():
                entry = next(chunks, None)
                if entry is not None and not cancel.is_set():
                    index, chunk = entry
                    return pool.submit(fetch, chunk, index, folder)
                return None
            pending = ahead()
            with self._lock:
                if cancel.is_set():
                    return
                proc = subprocess.Popen([str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"), "-NoProfile", "-NonInteractive", "-STA",
                                         "-EncodedCommand", base64.b64encode(script.encode("utf-16le")).decode()],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, encoding="utf8",
                                        creationflags=subprocess.CREATE_NO_WINDOW)
                self._proc = proc
            try:
                while pending and not cancel.is_set():
                    path = pending.result()
                    if cancel.is_set() or path is None:
                        break
                    proc.stdin.write(str(path) + "\n")
                    proc.stdin.flush()
                    pending = ahead()
                    if proc.stdout.readline().strip() != "done" and not cancel.is_set():
                        raise OSError("Windows не удалось воспроизвести аудио ChatGPT.")
                    path.unlink(missing_ok=True)
                    if pending and cancel.wait(0.12):
                        break
            finally:
                with self._lock:
                    if self._proc is proc:
                        self._proc = None
                if proc.poll() is None:
                    proc.terminate()
                proc.wait()
                proc.stdin.close()
                proc.stdout.close()

    @staticmethod
    def _pet_chunks(text):
        for line in text.splitlines():
            yield from Speaker._line_chunks(line.strip())

    @staticmethod
    def _line_chunks(text):
        limit = 180
        while text:
            if len(text) <= limit:
                yield text
                return
            prefix = text[:limit]
            breaks = list(re.finditer(r"[.!?…](?=\s)", prefix))
            cut = breaks[-1].end() if breaks else prefix.rfind(" ")
            if cut <= 0:
                cut = limit
            yield text[:cut]
            text = text[cut:].lstrip()
            limit = 1100

    def _play_media_blocking(self, media_path: Path, cancel) -> None:
        mci = ctypes.windll.winmm.mciSendStringW
        alias = f"tts_{id(cancel)}"
        with self._lock:
            if cancel.is_set():
                return
            if mci(f'open "{media_path}" alias {alias}', None, 0, None):
                raise OSError("Windows не удалось воспроизвести полученную аудиозапись.")
        try:
            mci(f"play {alias} wait", None, 0, None)
        finally:
            mci(f"close {alias}", None, 0, None)

    def _speak_openai(self, text: str, voice: str, api_key: str, cancel) -> bool:
        payload = json.dumps({
            "model": self.settings.get("openai_tts_model", "gpt-4o-mini-tts"),
            "voice": voice,
            "input": text[:4096],
            "response_format": "mp3",
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.openai.com/v1/audio/speech",
            data=payload,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with tempfile.TemporaryDirectory() as folder:
                tmp_path = Path(folder) / "speech.mp3"
                with urllib.request.urlopen(req, timeout=20) as resp, tmp_path.open("wb") as audio:
                    while not cancel.is_set() and (chunk := resp.read(64 * 1024)):
                        audio.write(chunk)
                if not cancel.is_set():
                    self._play_media_blocking(tmp_path, cancel)
            return True
        except OSError:
            return False

    def _run_voice_process(self, cmd, text, cancel):
        with self._lock:
            if cancel.is_set():
                return False
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
            self._proc = proc
        try:
            proc.communicate(text.encode("utf-8"))
            return proc.returncode == 0
        finally:
            with self._lock:
                if self._proc is proc:
                    self._proc = None

    def _speak_custom(self, text: str, voice_name: str, cancel) -> bool:
        model = self.voices_dir / f"{voice_name}.onnx"
        piper = self.voices_dir / "piper" / "piper.exe"
        with tempfile.TemporaryDirectory() as folder:
            wav = Path(folder) / "speech.wav"
            if piper.is_file() and model.is_file():
                cmd = [str(piper), "-m", str(model), "-f", str(wav)]
            elif self.settings.get("custom_tts_cmd"):
                cmd = [part.format(voice=voice_name, out=str(wav)) for part in self.settings["custom_tts_cmd"]]
            else:
                return False
            if self._run_voice_process(cmd, text, cancel) and wav.is_file():
                self._play_media_blocking(wav, cancel)
                return True
        return False

    def _speak_windows_fallback(self, text: str, cancel) -> None:
        ps_script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$s.Speak([Console]::In.ReadToEnd())"
        )
        self._run_voice_process([str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"), "-NoProfile", "-NonInteractive",
                                 "-Command", ps_script], text, cancel)
