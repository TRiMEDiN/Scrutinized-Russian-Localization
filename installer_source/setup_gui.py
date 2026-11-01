"""Graphical frontend to the audited installer, also usable for isolated QA."""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
from pathlib import Path

import installer


def package_directory():
    return Path(sys.executable if getattr(sys, 'frozen', False) else __file__).resolve().parent


def discover_games():
    roots = set()
    try:
        import winreg
        for hive, key, value in (
            (winreg.HKEY_CURRENT_USER, r'Software\Valve\Steam', 'SteamPath'),
            (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Valve\Steam', 'InstallPath'),
        ):
            try:
                with winreg.OpenKey(hive, key) as handle:
                    roots.add(Path(winreg.QueryValueEx(handle, value)[0]))
            except OSError:
                pass
    except ImportError:
        pass
    for key in ('ProgramFiles(x86)', 'ProgramFiles'):
        if os.environ.get(key):
            roots.add(Path(os.environ[key]) / 'Steam')
    libraries = set(roots)
    for root in roots:
        try:
            contents = (root / 'steamapps' / 'libraryfolders.vdf').read_text(encoding='utf-8')
            for match in re.finditer(r'"path"\s+"((?:\\.|[^"\\])*)"', contents):
                libraries.add(Path(match.group(1).replace('\\\\', '\\')))
        except OSError:
            pass
    return sorted({p.resolve() for root in libraries
                   if (p := root / 'steamapps' / 'common' / 'Scrutinized').is_dir()
                   and (p / 'Scrutinized.exe').is_file()}, key=str)


def silent_game_running():
    if os.name != 'nt':
        return False
    result = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq Scrutinized.exe', '/NH'],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=subprocess.CREATE_NO_WINDOW, check=False)
    if result.returncode:
        raise installer.InstallError('Не удалось проверить, закрыта ли игра. Перезапустите установщик.')
    return b'Scrutinized.exe' in result.stdout


def perform(action, game, package):
    # Same protected install/uninstall engine; hide its read-only process probe.
    installer.game_running = silent_game_running
    manifest = installer.load_json(package / 'manifest.json')
    if action == 'uninstall':
        state = installer.load_json(package / 'install_state.json')
        game = Path(state['game']).resolve()
    if game is None:
        raise installer.InstallError('Выберите папку игры.')
    game = Path(game).resolve()
    if package == game or game in package.parents:
        raise installer.InstallError('Распакуйте русификатор в отдельную папку вне каталога игры.')
    if action == 'install':
        installer.install(package, game, manifest)
    else:
        installer.uninstall(package, game, manifest)


class QueueWriter:
    def __init__(self, events):
        self.events = events
    def write(self, text):
        if text:
            self.events.put(('log', text))
        return len(text)
    def flush(self):
        pass


def show_gui(package):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter.scrolledtext import ScrolledText

    root = tk.Tk()
    root.title('Scrutinized — русский перевод')
    root.geometry('760x570')
    root.minsize(700, 530)
    style = ttk.Style(root)
    if 'vista' in style.theme_names():
        style.theme_use('vista')
    style.configure('TLabel', font=('Segoe UI', 10))
    style.configure('TButton', font=('Segoe UI', 10), padding=(12, 8))
    frame = ttk.Frame(root, padding=22)
    frame.pack(fill='both', expand=True)
    ttk.Label(frame, text='Scrutinized', font=('Segoe UI', 23, 'bold')).pack(anchor='w')
    ttk.Label(frame, text='Русский перевод · выпуск 1.0 · удобная установка', foreground='#555555').pack(anchor='w', pady=(0, 16))
    ttk.Label(frame, text='Закройте игру. Выберите её папку и нажмите «Установить».').pack(anchor='w')
    ttk.Label(frame, text='Python и командная строка не нужны.').pack(anchor='w', pady=(2, 14))
    ttk.Label(frame, text='Папка игры:').pack(anchor='w')
    path_value = tk.StringVar()
    row = ttk.Frame(frame)
    row.pack(fill='x', pady=(4, 8))
    path_box = ttk.Combobox(row, textvariable=path_value, font=('Segoe UI', 10))
    path_box.pack(side='left', fill='x', expand=True)
    def browse():
        chosen = filedialog.askdirectory(title='Выберите папку с Scrutinized.exe', mustexist=True, parent=root)
        if chosen:
            path_value.set(chosen)
    browse_button = ttk.Button(row, text='Обзор…', command=browse)
    browse_button.pack(side='left', padx=(8, 0))
    status_value = tk.StringVar(value='Ищу установленную игру в библиотеках Steam…')
    ttk.Label(frame, textvariable=status_value, wraplength=700).pack(anchor='w', pady=(0, 8))
    actions = ttk.Frame(frame)
    actions.pack(fill='x', pady=(0, 8))
    progress = ttk.Progressbar(frame, mode='indeterminate')
    progress.pack(fill='x', pady=(0, 8))
    log = ScrolledText(frame, height=8, font=('Segoe UI', 9), wrap='word', state='disabled')
    log.pack(fill='both', expand=True)
    ttk.Label(frame, text='После установки сохраните эту папку на прежнем месте.\n'
              'В ней будет резервная копия и кнопка возврата оригинала.',
              foreground='#555555', wraplength=700).pack(anchor='w', pady=(12, 0))
    events = queue.Queue()
    busy = False
    def refresh():
        installed = (package / 'install_state.json').exists()
        install_button.configure(state='disabled' if busy or installed else 'normal')
        remove_button.configure(state='normal' if installed and not busy else 'disabled')
        path_box.configure(state='disabled' if busy or installed else 'normal')
        browse_button.configure(state='disabled' if busy or installed else 'normal')
        if installed:
            try:
                path_value.set(installer.load_json(package / 'install_state.json')['game'])
            except Exception as e:
                status_value.set(str(e))
    def start(action):
        nonlocal busy
        if busy:
            return
        game = Path(path_value.get().strip().strip('"'))
        if action == 'install' and not (game / 'Scrutinized.exe').is_file():
            messagebox.showerror('Папка игры не найдена', 'Нажмите «Обзор…» и выберите папку, содержащую Scrutinized.exe.', parent=root)
            return
        busy = True
        refresh()
        progress.start(12)
        status_value.set('Идёт установка и проверка файлов…' if action == 'install' else 'Восстанавливаю оригинальные файлы…')
        def work():
            try:
                with contextlib.redirect_stdout(QueueWriter(events)), contextlib.redirect_stderr(QueueWriter(events)):
                    perform(action, game, package)
                events.put(('done', action))
            except Exception as error:
                events.put(('error', str(error)))
        threading.Thread(target=work, daemon=False).start()
    install_button = ttk.Button(actions, text='Установить', command=lambda: start('install'))
    install_button.pack(side='left')
    remove_button = ttk.Button(actions, text='Удалить русификатор', command=lambda: start('uninstall'))
    remove_button.pack(side='left', padx=(8, 0))
    def tick():
        nonlocal busy
        try:
            while True:
                kind, value = events.get_nowait()
                if kind == 'log':
                    log.configure(state='normal')
                    log.insert('end', value)
                    log.see('end')
                    log.configure(state='disabled')
                elif kind in ('done', 'error'):
                    busy = False
                    progress.stop()
                    refresh()
                    if kind == 'error':
                        status_value.set('Операция не завершена. Подробности — в сообщении об ошибке.')
                        messagebox.showerror('Не удалось завершить', value, parent=root)
                    else:
                        message = ('Готово! Запускайте игру через Steam.\nСохраните папку русификатора для последующего удаления.'
                                   if value == 'install' else 'Русификатор удалён. Оригинальные файлы восстановлены.')
                        status_value.set(message.replace('\n', ' '))
                        messagebox.showinfo('Готово', message, parent=root)
        except queue.Empty:
            pass
        root.after(100, tick)
    def close():
        if busy:
            messagebox.showinfo('Дождитесь завершения', 'Сейчас изменяются файлы. Окно можно закрыть после завершения операции.', parent=root)
        else:
            root.destroy()
    root.protocol('WM_DELETE_WINDOW', close)
    candidates = discover_games()
    path_box.configure(values=[str(x) for x in candidates])
    if candidates:
        path_value.set(str(candidates[0]))
    installed = (package / 'install_state.json').exists()
    status_value.set('Русификатор установлен из этой папки.' if installed else
                     ('Игра найдена в Steam. Проверьте выбранную папку.' if candidates else 'Игра не найдена автоматически. Нажмите «Обзор…».'))
    refresh()
    tick()
    root.mainloop()


def main():
    package = package_directory()
    if '--action' in sys.argv:
        parser = argparse.ArgumentParser()
        parser.add_argument('--action', choices=('install', 'uninstall'), required=True)
        parser.add_argument('--game', type=Path)
        parser.add_argument('--result-json', type=Path, required=True)
        args = parser.parse_args()
        output = io.StringIO()
        result = {'ok': False}
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                perform(args.action, args.game, package)
            result['ok'] = True
        except Exception as error:
            result['error'] = str(error)
        result['output'] = output.getvalue()
        args.result_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        return 0 if result['ok'] else 1
    try:
        if os.name == 'nt':
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    show_gui(package)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
