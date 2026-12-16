import os
import sys
import subprocess
import threading
import queue
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

class BotLauncher:
    """Класс для управления процессом Telegram-бота в отдельном подпроцессе."""

    def __init__(self, log_queue: queue.Queue) -> None:
        self.log_queue = log_queue
        self.process: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def is_running(self) -> bool:
        """Проверить, запущен ли бот."""
        return self.process is not None and self.process.poll() is None

    def start(self) -> bool:
        """Запустить бота в подпроцессе."""
        if self.is_running():
            return False

        self._stop_event.clear()
        
        # Настройка переменных окружения для правильного кодирования вывода
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        try:
            if getattr(sys, "frozen", False):
                # Собранный exe — двойной режим: --bot запускает Telegram-бота,
                # а не вторую копию GUI. cwd — папка exe (там .env и data/).
                cmd = [sys.executable, "--bot"]
                cwd = str(Path(sys.executable).parent)
            else:
                # Запуск бота через тот же интерпретатор Python из корня проекта
                cmd = [sys.executable, "-m", "src.main"]
                cwd = str(Path(__file__).resolve().parent.parent.parent)
            self.process = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                env=env,
                bufsize=1, # Построчная буферизация
            )
        except Exception as e:
            logger.exception("Ошибка при запуске подпроцесса бота")
            self.log_queue.put(f"❌ Ошибка запуска: {e}\n")
            return False

        # Поток для чтения логов из stdout подпроцесса
        self._thread = threading.Thread(target=self._read_logs, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        """Остановить процесс бота."""
        if not self.is_running():
            return

        self._stop_event.set()
        proc = self.process
        try:
            # Отправляем сигнал мягкого завершения (SIGTERM на Linux/macOS, CTRL_BREAK/SIGTERM на Windows)
            # На Windows terminate() работает как TerminateProcess, но aiogram также корректно завершает работу.
            proc.terminate()
            try:
                # Ожидаем завершения процесса до 5 секунд
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                # Если не завершился сам, убиваем принудительно и дожидаемся
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
        except Exception as e:
            logger.exception("Ошибка при остановке процесса бота")
            self.log_queue.put(f"⚠️ Ошибка при остановке: {e}\n")
        finally:
            if self.process is proc:
                self.process = None

    def _read_logs(self) -> None:
        """Метод для чтения вывода процесса в фоновом режиме."""
        proc = self.process  # свой процесс захватываем один раз: гонка при рестарте
        if not proc or not proc.stdout:
            return

        while not self._stop_event.is_set():
            line = proc.stdout.readline()
            if not line:
                break
            # Передаем строчку лога в очередь GUI
            self.log_queue.put(line)

        # Ожидаем завершения именно своего процесса, если он еще жив
        try:
            proc.wait()
        except Exception:
            pass
        self.log_queue.put(f"ℹ️ Процесс бота завершился с кодом {proc.returncode}\n")
        if self.process is proc:
            self.process = None
